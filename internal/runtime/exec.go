package runtime

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"os/exec"
	"slices"
	"sync"
	"syscall"
	"time"

	"github.com/fmind/brain-framework/v44/internal/config"
	"github.com/fmind/brain-framework/v44/internal/fsx"
	"github.com/fmind/brain-framework/v44/internal/model"
	"github.com/fmind/brain-framework/v44/internal/records"
	"github.com/fmind/brain-framework/v44/internal/schedule"
	"github.com/fmind/brain-framework/v44/internal/state"
)

const (
	// MaxStderrTailBytes keeps up to 64 KiB of redacted stderr in memory per run.
	MaxStderrTailBytes = 64 << 10
	// MaxStderrLineBytes bounds a single streamed stderr line buffer before flushing.
	MaxStderrLineBytes = 16 << 10
	// MaxChangedRefsEnv caps BF_CHANGED_REFS entries passed to child processes.
	MaxChangedRefsEnv = 256
	// MaxEventFailuresBeforeDL dead-letters events after 3 consecutive event failures.
	MaxEventFailuresBeforeDL = 3

	maxDeadLetterLogSeqs = 64
	killGraceDuration    = 2 * time.Second
	runLockWait          = 0
)

// ExecOptions configures a single isolated loop execution.
type ExecOptions struct {
	Trigger   string // "manual", "schedule", "event", "watch", "daemon"
	Schedule  *config.ScheduleTrigger
	Events    []state.Event
	ExtraArgs []string
	Version   string
	Now       time.Time
	DryRun    bool
	Bus       *state.EventBus
	OnStatus  func(loopName, status string)
}

// ExecResult reports the outcome of one loop run.
type ExecResult struct {
	OK         bool           `json:"ok"`
	Loop       string         `json:"loop"`
	RunID      string         `json:"run_id,omitempty"`
	Status     string         `json:"status"` // "ok", "skipped", "deferred", "failed", "busy", "stopped", "dry_run"
	ExitCode   int            `json:"exit_code"`
	DurationMs int            `json:"duration_ms"`
	Summary    map[string]any `json:"summary,omitempty"` //allow:dynamic-map handles opaque loop summary and event data maps
	Error      string         `json:"error,omitempty"`
	Skipped    bool           `json:"skipped,omitzero"`
	Deferred   bool           `json:"deferred,omitzero"`
	DeadLetter bool           `json:"dead_lettered,omitzero"`
}

func encodeEventsJSONL(events []state.Event) []byte {
	if len(events) == 0 {
		return nil
	}
	var b bytes.Buffer
	for _, ev := range events {
		if raw, err := model.EncodeJSONLine(ev); err == nil {
			b.Write(raw)
		}
	}
	return b.Bytes()
}

func hasLoopSucceededSubscriber(cfg *config.Config) bool {
	if cfg == nil {
		return false
	}
	for _, lp := range cfg.Loops {
		if !lp.Enabled {
			continue
		}
		for _, trig := range lp.Events {
			if trig.Kind == "loop.succeeded" {
				return true
			}
		}
	}
	return false
}

// ExecuteLoop runs a single cycle loop end-to-end under loop-<name>.lock.
func ExecuteLoop(ctx context.Context, store *fsx.Store, cfg *config.Config, loop config.LoopSpec, opts ExecOptions) ExecResult {
	now := opts.Now
	if now.IsZero() {
		now = time.Now().UTC()
	}
	if opts.DryRun {
		return ExecResult{OK: true, Loop: loop.Name, Status: "dry_run"}
	}
	lk, err := fsx.AcquireLock(store.Root(), state.LoopLockRel(loop.Name), runLockWait)
	if err != nil {
		if errors.Is(err, fsx.ErrBusy) {
			return ExecResult{
				OK:      false,
				Loop:    loop.Name,
				Status:  "busy",
				Skipped: false,
				Error:   fmt.Sprintf("loop %q is already running (another writer is active)", loop.Name),
			}
		}
		return ExecResult{OK: false, Loop: loop.Name, Status: "failed", Error: err.Error()}
	}
	defer func() { _ = lk.Release() }()

	argv, err := config.ResolveLoopArgv(store, loop)
	if err != nil {
		return recordExecFailure(store, cfg, loop, opts, "", 0, 1, err.Error(), nil)
	}
	argv, err = ResolveExecutableArgv(argv)
	if err != nil {
		return recordExecFailure(store, cfg, loop, opts, "", 0, 1, err.Error(), nil)
	}

	runID := newRunID(loop.Name)
	curSt, _ := state.LoadLoopState(store, loop.Name, 0, true)
	startISO, endISO := schedule.ComputeWindow(loop, opts.Schedule, curSt, now)
	argv = expandArgvPlaceholders(argv, store.RootPath(), loop.Name, store.Abs(state.LoopDirRel(loop.Name)), startISO, endISO)
	argv = append(argv, opts.ExtraArgs...)
	env, secrets, err := BuildLoopEnv(store, cfg, loop, runID, opts.Trigger, startISO, endISO, opts.Schedule, opts.Events)
	if err != nil {
		return recordExecFailure(store, cfg, loop, opts, runID, 0, 1, err.Error(), nil)
	}
	if curSt != nil && curSt.PendingEventsMissed > 0 {
		env = append(env, fmt.Sprintf("BF_EVENTS_MISSED=%d", curSt.PendingEventsMissed))
		slices.Sort(env)
	}

	markRunning(store, loop.Name, opts.OnStatus)
	started := time.Now()
	stdinBytes := encodeEventsJSONL(opts.Events)
	stdout, stderrTail, exitCode, runErr := runSubprocess(ctx, store.RootPath(), argv, env, stdinBytes, loop.Timeout, store, loop.Name, runID, secrets)
	durMs := int(time.Since(started).Milliseconds())

	if ctx.Err() != nil {
		return recordExecStopped(store, loop, opts, runID, durMs, exitCode, secrets)
	}
	if exitCode == model.ExitSkipped {
		return recordExecOutcome(store, cfg, loop, opts, runID, durMs, exitCode, "skipped", nil, "", secrets)
	}
	if exitCode == model.ExitDeferred {
		return recordExecOutcome(store, cfg, loop, opts, runID, durMs, exitCode, "deferred", nil, stderrTail, secrets)
	}
	if runErr != nil || exitCode != 0 {
		msg := stderrTail
		if msg == "" && runErr != nil {
			msg = runErr.Error()
		}
		if msg == "" {
			msg = fmt.Sprintf("exit code %d", exitCode)
		}
		return recordExecFailure(store, cfg, loop, opts, runID, durMs, exitCode, msg, secrets)
	}
	summary, procErr := processLoopStdout(ctx, store, cfg, loop, opts, stdout, secrets)
	if procErr != nil {
		return recordExecFailure(store, cfg, loop, opts, runID, durMs, 1, procErr.Error(), secrets)
	}
	return recordExecOutcome(store, cfg, loop, opts, runID, durMs, 0, "ok", summary, "", secrets)
}

func markRunning(store *fsx.Store, name string, onStatus func(string, string)) {
	_, _ = state.UpdateLoopState(store, name, nil, func(st *state.LoopState) {
		st.Status = "running"
		st.LastStart = model.NowUTC(time.Time{})
		st.Error = ""
	})
	if onStatus != nil {
		onStatus(name, "running")
	}
}

func recordExecStopped(store *fsx.Store, loop config.LoopSpec, opts ExecOptions, runID string, durMs, exitCode int, secrets []string) ExecResult {
	nowISO := model.NowUTC(time.Time{})
	_, _ = state.UpdateLoopState(store, loop.Name, secrets, func(st *state.LoopState) {
		st.Status = "stopped"
		st.LastEnd = nowISO
		st.DurationMs = durMs
	})
	_ = state.AppendLoopRecord(store, loop.Name, map[string]any{ //allow:dynamic-map handles opaque loop summary and event data maps
		"time":        nowISO,
		"severity":    "INFO",
		"message":     "loop.stopped",
		"run":         runID,
		"trigger":     opts.Trigger,
		"exit_code":   exitCode,
		"duration_ms": durMs,
	}, secrets)
	if opts.OnStatus != nil {
		opts.OnStatus(loop.Name, "stopped")
	}
	return ExecResult{
		OK:         false,
		Loop:       loop.Name,
		RunID:      runID,
		Status:     "stopped",
		ExitCode:   exitCode,
		DurationMs: durMs,
	}
}

func processLoopStdout(
	ctx context.Context,
	store *fsx.Store,
	cfg *config.Config,
	loop config.LoopSpec,
	opts ExecOptions,
	stdout []byte,
	secrets []string,
) (map[string]any, error) { //allow:dynamic-map handles opaque loop summary and event data maps
	trimmed := bytes.TrimSpace(stdout)
	if len(trimmed) == 0 && (loop.Ingest == nil || loop.Ingest.Mode != "snapshot") {
		return map[string]any{"ok": true}, nil //allow:dynamic-map handles opaque loop summary and event data maps
	}
	if loop.Ingest != nil {
		bus := opts.Bus
		if bus == nil {
			bus = state.NewEventBus(store)
		}
		res, err := records.Ingest(ctx, store, cfg, trimmed, records.IngestOptions{
			Source:     loop.Name,
			Mode:       loop.Ingest.Mode,
			SchemaName: loop.Ingest.Schema,
			BuildSig:   records.BuildSignature(store, cfg, opts.Version),
			EmitEvent: func(kind, source string, data map[string]any) error { //allow:dynamic-map handles opaque loop summary and event data maps
				_, _, eerr := bus.EmitBatch(source, []state.EventEntry{{Kind: kind, Data: data}}, state.EmitOptions{Dedupe: false, Secrets: secrets})
				return eerr
			},
		})
		if err != nil {
			return nil, err
		}
		sum := map[string]any{ //allow:dynamic-map handles opaque loop summary and event data maps
			"ok":        true,
			"mode":      loop.Ingest.Mode,
			"added":     res.Added,
			"updated":   res.Updated,
			"removed":   res.Removed,
			"unchanged": res.Unchanged,
			"records":   res.Total,
		}
		if res.Incomplete {
			sum["incomplete"] = true
			sum["incomplete_missed"] = res.Missed
		}
		return sum, nil
	}
	if loop.Emit != "" {
		bus := opts.Bus
		if bus == nil {
			bus = state.NewEventBus(store)
		}
		n, err := bus.EmitOutputEvents(loop.Name, loop.Emit, trimmed, secrets)
		if err != nil {
			return nil, err
		}
		return map[string]any{"ok": true, "emitted": n}, nil //allow:dynamic-map handles opaque loop summary and event data maps
	}
	if trimmed[0] == '{' && !bytes.Contains(trimmed, []byte{'\n'}) {
		if obj, err := model.DecodeJSONObjectStrict(trimmed, loop.Name, false); err == nil {
			return state.CompactSummary(obj, secrets), nil
		}
	}
	return map[string]any{"ok": true}, nil //allow:dynamic-map handles opaque loop summary and event data maps
}

func recordExecOutcome(
	store *fsx.Store,
	cfg *config.Config,
	loop config.LoopSpec,
	opts ExecOptions,
	runID string,
	durMs, exitCode int,
	status string,
	summary map[string]any, //allow:dynamic-map handles opaque loop summary and event data maps
	errMsg string,
	secrets []string,
) ExecResult {
	nowISO := model.NowUTC(time.Time{})
	_, _ = state.UpdateLoopState(store, loop.Name, secrets, func(st *state.LoopState) {
		st.Runs++
		st.LastEnd = nowISO
		st.DurationMs = durMs
		advanceTriggerState(st, opts, nowISO, status)
		switch status {
		case "skipped":
			st.Skips++
			st.Status = "idle"
			st.Error = ""
			st.FirstFailedAt = ""
			st.DeferredSince = ""
			st.DeferredCount = 0
			st.ConsecutiveFailures = 0
			st.PendingEventsMissed = 0
		case "deferred":
			st.Status = "deferred"
			st.DeferredCount++
			if st.DeferredSince == "" {
				st.DeferredSince = nowISO
			}
			st.ConsecutiveFailures = 0
			st.FirstFailedAt = ""
			st.Error = errMsg
		default:
			st.Status = "idle"
			st.Error = ""
			st.FirstFailedAt = ""
			st.DeferredSince = ""
			st.DeferredCount = 0
			st.ConsecutiveFailures = 0
			st.PendingEventsMissed = 0
			st.LastSuccess = nowISO
			if len(summary) > 0 {
				st.LastRun = summary
				if inc, _ := summary["incomplete"].(bool); inc {
					st.IncompleteRuns++
				}
				if hasCorpusChange(summary) {
					st.LastChange = nowISO
				}
			}
		}
	})
	logMsg := "loop.ok"
	sev := "INFO"
	switch status {
	case "skipped":
		logMsg = "loop.skipped"
	case "deferred":
		logMsg = "loop.deferred"
		sev = "WARN"
	}
	_ = state.AppendLoopRecord(store, loop.Name, map[string]any{ //allow:dynamic-map handles opaque loop summary and event data maps
		"time":        nowISO,
		"severity":    sev,
		"message":     logMsg,
		"run":         runID,
		"trigger":     opts.Trigger,
		"exit_code":   exitCode,
		"duration_ms": durMs,
		"summary":     summary,
	}, secrets)
	if opts.OnStatus != nil {
		opts.OnStatus(loop.Name, status)
	}
	if status == "ok" && hasLoopSucceededSubscriber(cfg) {
		bus := opts.Bus
		if bus == nil {
			bus = state.NewEventBus(store)
		}
		_, _, _ = bus.EmitBatch(loop.Name, []state.EventEntry{{
			Kind: "loop.succeeded",
			Data: map[string]any{"loop": loop.Name, "run": runID, "duration_ms": durMs}, //allow:dynamic-map handles opaque loop summary and event data maps
		}}, state.EmitOptions{Dedupe: false, Secrets: secrets})
	}
	return ExecResult{
		OK:         true,
		Loop:       loop.Name,
		RunID:      runID,
		Status:     status,
		ExitCode:   exitCode,
		DurationMs: durMs,
		Summary:    summary,
		Skipped:    status == "skipped",
		Deferred:   status == "deferred",
	}
}

func recordExecFailure(
	store *fsx.Store,
	_ *config.Config,
	loop config.LoopSpec,
	opts ExecOptions,
	runID string,
	durMs, exitCode int,
	errMsg string,
	secrets []string,
) ExecResult {
	nowISO := model.NowUTC(time.Time{})
	safeErr := model.NewRedactor(secrets).Redact(errMsg)
	deadLettered := false
	_, _ = state.UpdateLoopState(store, loop.Name, secrets, func(st *state.LoopState) {
		st.Runs++
		st.Failures++
		st.ConsecutiveFailures++
		st.LastEnd = nowISO
		st.DurationMs = durMs
		st.Status = "failed"
		st.Error = safeErr
		st.DeferredSince = ""
		st.DeferredCount = 0
		if st.FirstFailedAt == "" {
			st.FirstFailedAt = nowISO
		}
		if opts.Trigger == "schedule" || opts.Schedule != nil {
			st.ScheduleFailures++
			st.LastScheduleEnd = nowISO
		}
		if len(opts.Events) > 0 {
			deadLettered = recordEventFailure(st, opts.Events, nowISO)
		}
	})
	logEntry := map[string]any{ //allow:dynamic-map handles opaque loop summary and event data maps
		"time":        nowISO,
		"severity":    "ERROR",
		"message":     "loop.failed",
		"run":         runID,
		"trigger":     opts.Trigger,
		"exit_code":   exitCode,
		"duration_ms": durMs,
		"error":       safeErr,
	}
	if deadLettered {
		n := min(len(opts.Events), maxDeadLetterLogSeqs)
		seqs := make([]int, n)
		for i := range n {
			seqs[i] = opts.Events[i].Seq
		}
		logEntry["dead_lettered"] = true
		logEntry["dead_letter_count"] = len(opts.Events)
		logEntry["event_seqs"] = seqs
		if len(opts.Events) > maxDeadLetterLogSeqs {
			logEntry["event_seqs_truncated"] = true
		}
	}
	_ = state.AppendLoopRecord(store, loop.Name, logEntry, secrets)
	if opts.OnStatus != nil {
		opts.OnStatus(loop.Name, "failed")
	}
	bus := opts.Bus
	if bus == nil {
		bus = state.NewEventBus(store)
	}
	_, _, _ = bus.EmitBatch(loop.Name, []state.EventEntry{{ //nolint:dogsled // best-effort notification event
		Kind: "loop.failed",
		Data: map[string]any{"loop": loop.Name, "run": runID, "exit_code": exitCode, "error": safeErr}, //allow:dynamic-map handles opaque loop summary and event data maps
	}}, state.EmitOptions{Dedupe: false, Secrets: secrets})
	return ExecResult{
		OK:         false,
		Loop:       loop.Name,
		RunID:      runID,
		Status:     "failed",
		ExitCode:   exitCode,
		DurationMs: durMs,
		Error:      safeErr,
		DeadLetter: deadLettered,
	}
}

func recordEventFailure(st *state.LoopState, events []state.Event, nowISO string) bool {
	st.EventFailures++
	st.LastEventEnd = nowISO
	if st.EventFailures < MaxEventFailuresBeforeDL {
		return false
	}
	st.DeadLettered += len(events)
	for _, ev := range events {
		if ev.Seq > st.LastDeadLetterSeq {
			st.LastDeadLetterSeq = ev.Seq
		}
		if ev.Seq > st.EventSeq {
			st.EventSeq = ev.Seq
		}
	}
	st.EventFailures = 0
	return true
}

func advanceTriggerState(st *state.LoopState, opts ExecOptions, nowISO, status string) {
	if opts.Schedule != nil {
		recordScheduleOutcome(st, *opts.Schedule, nowISO, status)
	}
	if len(opts.Events) > 0 {
		st.LastEventEnd = nowISO
		if status == "ok" || status == "skipped" {
			st.EventFailures = 0
			st.LastEventOK = nowISO
			for _, ev := range opts.Events {
				if ev.Seq > st.EventSeq {
					st.EventSeq = ev.Seq
				}
			}
		}
	}
}

func recordScheduleOutcome(st *state.LoopState, sc config.ScheduleTrigger, nowISO, status string) {
	st.LastScheduleEnd = nowISO
	if status != "ok" && status != "skipped" {
		return
	}
	st.ScheduleFailures = 0
	if st.ScheduleLast == nil {
		st.ScheduleLast = map[string]string{}
	}
	key := schedule.ScheduleKey(sc)
	st.ScheduleLast[key] = nowISO
	if legacy := schedule.LegacyScheduleKey(sc); legacy != "" && legacy != key {
		delete(st.ScheduleLast, legacy)
	}
	st.LastScheduled = nowISO
}

func hasCorpusChange(summary map[string]any) bool { //allow:dynamic-map handles opaque loop summary and event data maps
	for _, k := range []string{"added", "updated", "removed", "emitted"} {
		switch v := summary[k].(type) {
		case int:
			if v > 0 {
				return true
			}
		case int64:
			if v > 0 {
				return true
			}
		case float64:
			if v > 0 {
				return true
			}
		}
	}
	return false
}

func runSubprocess(
	parentCtx context.Context,
	dir string,
	argv, env []string,
	stdinBytes []byte,
	timeout time.Duration,
	store *fsx.Store,
	loopName, runID string,
	secrets []string,
) (stdout []byte, stderrTail string, exitCode int, err error) {
	ctx := parentCtx
	var cancel context.CancelFunc
	if timeout > 0 {
		ctx, cancel = context.WithTimeout(parentCtx, timeout)
		defer cancel()
	}
	cmd := exec.Command(argv[0], argv[1:]...) //nolint:gosec,noctx // operator-configured argv; waitCmdAndPipes handles graceful SIGTERM->SIGKILL on process group
	cmd.Dir = dir
	cmd.Env = env
	if len(stdinBytes) > 0 {
		cmd.Stdin = bytes.NewReader(stdinBytes)
	}
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}

	stdoutPipe, err := cmd.StdoutPipe()
	if err != nil {
		return nil, "", 1, err
	}
	stderrPipe, err := cmd.StderrPipe()
	if err != nil {
		return nil, "", 1, err
	}
	if err := cmd.Start(); err != nil {
		return nil, "", 127, err
	}

	var wg sync.WaitGroup
	var outErr error
	wg.Go(func() {
		stdout, outErr = readBounded(stdoutPipe, model.MaxBatch)
	})
	var tailBuf string
	wg.Go(func() {
		tailBuf = drainStderr(stderrPipe, store, loopName, runID, secrets)
	})

	pipesDone := make(chan struct{})
	go func() {
		wg.Wait()
		close(pipesDone)
	}()
	waitErr, ctxErr := waitCmdAndPipes(ctx, cmd, pipesDone)
	if ctxErr != nil && waitErr == nil {
		waitErr = ctxErr
	}
	if outErr != nil {
		return nil, tailBuf, 1, outErr
	}
	if waitErr != nil {
		if ee, ok := errors.AsType[*exec.ExitError](waitErr); ok {
			return stdout, tailBuf, ee.ExitCode(), waitErr
		}
		return stdout, tailBuf, 1, waitErr
	}
	return stdout, tailBuf, 0, nil
}

// waitCmdAndPipes keeps SIGTERM->SIGKILL armed across both pipe draining and
// cmd.Wait(), guarding post-reap signals and ctxErr with mu so a clean exit is
// never overwritten as timed out. Strict OS-level signal-vs-reap exclusion
// requires pidfd/waitid(WNOWAIT).
func waitCmdAndPipes(ctx context.Context, cmd *exec.Cmd, pipesDone <-chan struct{}) (waitErr, ctxErr error) {
	done := make(chan struct{})
	var mu sync.Mutex
	reaped := false
	var killWG sync.WaitGroup
	killWG.Go(func() {
		select {
		case <-done:
			return
		case <-ctx.Done():
		}
		mu.Lock()
		if reaped {
			mu.Unlock()
			return
		}
		ctxErr = ctx.Err()
		var pgid int
		if cmd.Process != nil && cmd.Process.Pid > 0 {
			pgid = -cmd.Process.Pid
			_ = syscall.Kill(pgid, syscall.SIGTERM)
		}
		mu.Unlock()
		if pgid == 0 {
			return
		}
		timer := time.NewTimer(killGraceDuration)
		defer timer.Stop()
		select {
		case <-done:
			return
		case <-timer.C:
			mu.Lock()
			if !reaped {
				_ = syscall.Kill(pgid, syscall.SIGKILL)
			}
			mu.Unlock()
		}
	})
	<-pipesDone
	waitErr = cmd.Wait()
	mu.Lock()
	reaped = true
	mu.Unlock()
	close(done)
	killWG.Wait()
	return waitErr, ctxErr
}

func readBounded(r io.Reader, limit int64) ([]byte, error) {
	data, err := io.ReadAll(io.LimitReader(r, limit+1))
	if err != nil {
		return nil, err
	}
	if int64(len(data)) > limit {
		_, _ = io.Copy(io.Discard, r)
		return nil, fmt.Errorf("stdout exceeded %d byte limit", limit)
	}
	return data, nil
}
