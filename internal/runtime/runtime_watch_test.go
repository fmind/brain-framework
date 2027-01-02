package runtime

import (
	"context"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"

	"github.com/fsnotify/fsnotify"

	"github.com/fmind/brain-framework/internal/config"
	"github.com/fmind/brain-framework/internal/fsx"
	"github.com/fmind/brain-framework/internal/health"
	"github.com/fmind/brain-framework/internal/model"
	"github.com/fmind/brain-framework/internal/records"
	"github.com/fmind/brain-framework/internal/state"
)

func TestWatcherEngineTicksRunawayProbeAndSweep(t *testing.T) {
	t.Parallel()
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	dir := filepath.Join(t.TempDir(), "brain")
	if _, err := records.InitBrain(ctx, dir, "watchtest", "Watch tests", "41.0.0"); err != nil {
		t.Fatal(err)
	}
	bfYAML := `version: "0.45"
name: watchtest
timezone: UTC
watch:
  wake_settle: 2s
loops:
  disabled-lp:
    enabled: false
    run: ["/bin/sh", "-c", "exit 0"]
  daemon-lp:
    enabled: true
    mode: daemon
    run: ["/bin/sh", "-c", "exit 0"]
  net-lp:
    enabled: true
    require_network: true
    run: ["/bin/sh", "-c", "exit 0"]
    when:
      - every: 1m
  sched-lp:
    enabled: true
    run: ["/bin/sh", "-c", "exit 0"]
    when:
      - every: 1m
  ev-lp:
    enabled: true
    run: ["/bin/sh", "-c", "exit 0"]
    when:
      - event:
          kind: note.updated
`
	if err := os.WriteFile(filepath.Join(dir, "bf.yaml"), []byte(bfYAML), 0o600); err != nil {
		t.Fatal(err)
	}
	store, err := fsx.OpenStore(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = store.Close() }()
	cfg, err := config.Load(store)
	if err != nil {
		t.Fatal(err)
	}
	fsw, err := fsnotify.NewWatcher()
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = fsw.Close() }()

	var snaps []WatchSnapshot
	var snapMu sync.Mutex
	eng := &watcherEngine{
		store:    store,
		version:  "41.0.0",
		bus:      state.NewEventBus(store),
		netProbe: func(context.Context) bool { return false },
		onSnap: func(s WatchSnapshot) {
			snapMu.Lock()
			snaps = append(snaps, s)
			snapMu.Unlock()
		},
		cfg:         cfg,
		pools:       makePools(cfg),
		active:      map[string]bool{},
		pending:     map[string]*PendingEventState{},
		loopStates:  map[string]*state.LoopState{},
		runHistory:  map[string][]time.Time{},
		online:      true,
		fsWatcher:   fsw,
		watchedDirs: map[string]bool{},
	}
	eng.daemons = NewDaemonSupervisor(store, eng.bus, nil)
	defer func() {
		cancel()
		eng.daemons.StopAll()
	}()

	if sigExitCode(syscall.SIGINT) != model.ExitSIGINT || sigExitCode(syscall.SIGTERM) != model.ExitSIGTERM {
		t.Fatal("sigExitCode mismatch")
	}

	// checkOnline fails closed until the first async probe finishes, then caches offline result.
	base := time.Date(2026, 6, 10, 12, 0, 0, 0, time.UTC)
	if eng.checkOnline(ctx, base) {
		t.Fatal("expected initial unverified checkOnline to fail closed")
	}
	eng.probeWG.Wait()
	if eng.checkOnline(ctx, base.Add(time.Second)) {
		t.Fatal("expected cached offline status")
	}
	// Wake jump invalidates cached online status so post-wake loops must re-probe first.
	eng.mu.Lock()
	eng.online = true
	eng.lastNetProbe = base
	eng.mu.Unlock()
	eng.recordWakeJump(base, base.Add(time.Minute), 0)
	if eng.checkOnline(ctx, base.Add(time.Minute)) {
		t.Fatal("expected post-wake checkOnline to fail closed until re-probed")
	}
	eng.probeWG.Wait()
	if !(state.RunSummary{Added: new(2)}).HasCorpusChange() {
		t.Fatal("RunSummary.HasCorpusChange missed Added=2")
	}
	// Verify stderr truncation redacts secret spanning 16 KiB boundary and PEM split across chunk boundary.
	secret := "MYLONGSECRET_" + "9876543210ABCDEF"
	oversized := strings.Repeat("a", MaxStderrLineBytes-10) + secret + "trailing\n"
	tail := drainStderr(strings.NewReader(oversized), store, "ev-lp", "r-trunc", []string{secret})
	if strings.Contains(tail, "MYLONGSECRET") {
		t.Fatalf("truncated stderr leaked secret prefix: %q", tail)
	}
	pemSplit := strings.Repeat("b", MaxStderrLineBytes-15) + "-----BEGIN " + "PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0\n-----END PRIVATE KEY-----\n"
	pemTail := drainStderr(strings.NewReader(pemSplit), store, "ev-lp", "r-pem", nil)
	if strings.Contains(pemTail, "MIIEvQIBADAN") {
		t.Fatalf("split PEM header leaked key body: %q", pemTail)
	}
	if !config.ScalarsEqual(int64(3), float64(3)) || !config.ScalarsEqual("x", "x") || !config.ScalarsEqual(true, true) || config.ScalarsEqual("a", 1) {
		t.Fatal("ScalarsEqual mismatch")
	}
	ev := state.Event{Kind: "test.ev", Data: map[string]any{"nested": map[string]any{"tag": "urgent", "count": int64(2)}}}
	if v, ok := lookupDotPath(ev, "data.nested.tag"); !ok || v != "urgent" {
		t.Fatalf("lookupDotPath mismatch: %v %v", v, ok)
	}
	if _, ok := lookupDotPath(ev, "data.nested.missing.deep"); ok {
		t.Fatal("expected missing dot path false")
	}

	// allowRunaway caps rapid loop executions.
	for range runawayMaxRuns {
		if !eng.allowRunaway("sched-lp", base) {
			t.Fatal("unexpected early runaway rejection")
		}
	}
	if eng.allowRunaway("sched-lp", base.Add(time.Second)) {
		t.Fatal("expected runaway cap rejection")
	}

	// Reset history and pause sched-lp; dispatchDue should skip disabled, daemon, paused, and offline loops.
	eng.runHistory = map[string][]time.Time{}
	if err := state.PauseLoops(store, []string{"sched-lp"}, time.Time{}); err != nil {
		t.Fatal(err)
	}
	var wg sync.WaitGroup
	eng.dispatchDue(ctx, &wg, base)
	wg.Wait()

	// Wake-jump onTick sets wakeHoldUntil and records a snapshot.
	lastWall := base.Add(-10 * time.Minute)
	eng.onTick(ctx, &wg, lastWall, base)
	wg.Wait()
	eng.mu.Lock()
	held := !eng.wakeHoldUntil.IsZero() && eng.recentNotice == "wake detected; settling"
	eng.mu.Unlock()
	if !held {
		t.Fatal("expected wakeHoldUntil and notice on wall jump")
	}

	// Queue pending event and dispatch once hold expires.
	eng.mu.Lock()
	eng.wakeHoldUntil = time.Time{}
	ps := &PendingEventState{}
	ps.Enqueue(state.Event{Seq: 1, Kind: "note.updated", Time: base.Format(time.RFC3339)}, config.EventTrigger{Kind: "note.updated", Debounce: 2 * time.Second}, base)
	eng.pending["ev-lp"] = ps
	eng.mu.Unlock()
	eng.dispatchDue(ctx, &wg, base.Add(10*time.Second))
	wg.Wait()

	// Resume sched-lp and run stat sweep + schedule dispatch.
	if err := state.ResumeLoops(store, []string{"sched-lp"}); err != nil {
		t.Fatal(err)
	}
	eng.handleStatSweep(ctx, &wg, base.Add(20*time.Second))
	eng.dispatchDue(ctx, &wg, base.Add(2*time.Minute))
	wg.Wait()

	snapMu.Lock()
	gotSnaps := len(snaps)
	snapMu.Unlock()
	if gotSnaps == 0 {
		t.Fatal("expected at least one snapshot from onTick")
	}

	// Verify recordEventGaps sets PendingEventsMissed and requeueEvents delays retry cleanly.
	if _, err := state.UpdateLoopState(store, "ev-lp", nil, func(s *state.LoopState) { s.EventSeq = 2 }); err != nil {
		t.Fatal(err)
	}
	eng.invalidateState("ev-lp")
	eng.recordEventGaps(cfg, 6)
	stGap, err := state.LoadLoopState(store, "ev-lp", -1, false)
	if err != nil || stGap.PendingEventsMissed != 3 || stGap.EventSeq != 5 {
		t.Fatalf("recordEventGaps mismatch: %+v err=%v", stGap, err)
	}
	eng.requeueEvents("ev-lp", []state.Event{{Seq: 7, Kind: "note.updated"}}, base, 15*time.Second)
	psAfter := eng.pendingFor("ev-lp")
	if len(psAfter.Events) != 1 || psAfter.DueAt.Sub(base) != 15*time.Second {
		t.Fatalf("requeueEvents mismatch: %+v", psAfter)
	}

	// Verify runBuildIfNeeded auto-repairs corrupt _notes.jsonl even when all notes remain valid.
	notesAbs := store.Abs("memories/_notes.jsonl")
	rawNotes, err := os.ReadFile(notesAbs)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(notesAbs, append(rawNotes, []byte("{corrupt\n")...), 0o600); err != nil {
		t.Fatal(err)
	}
	eng.runBuildIfNeeded(ctx)
	repaired, err := os.ReadFile(notesAbs)
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(repaired), "{corrupt") {
		t.Fatalf("runBuildIfNeeded did not auto-repair corrupt _notes.jsonl: %s", repaired)
	}
}

func TestWatchDaemonBinDirRestartOnRebuild(t *testing.T) {
	t.Parallel()
	dir := t.TempDir()
	binDir := filepath.Join(dir, "bin")
	if err := os.MkdirAll(binDir, 0o755); err != nil {
		t.Fatal(err)
	}
	marker := filepath.Join(dir, "starts.log")
	daemonExe := filepath.Join(binDir, "my-daemon")
	writeDaemon := func(tag string) {
		body := "#!/bin/sh\necho " + tag + " >> '" + marker + "'\ntrap 'exit 0' TERM INT\nwhile :; do sleep 0.1; done\n"
		tmp := daemonExe + ".tmp"
		if err := os.WriteFile(tmp, []byte(body), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.Rename(tmp, daemonExe); err != nil {
			t.Fatal(err)
		}
	}
	writeDaemon("v1")
	if err := os.WriteFile(filepath.Join(dir, "bf.yaml"), []byte("version: \"0.45\"\nname: dbin\ntimezone: UTC\nloops:\n  sock:\n    mode: daemon\n    run: [\"./bin/my-daemon\"]\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	store, err := fsx.OpenStore(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = store.Close() }()
	cfg, err := config.Load(store)
	if err != nil {
		t.Fatal(err)
	}
	fsw, err := fsnotify.NewWatcher()
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = fsw.Close() }()
	if err := fsw.Add(dir); err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	done := make(chan int, 1)
	go func() {
		code, _ := Watch(ctx, store, cfg, WatchOptions{NoSignals: true, Version: "42.0.0"})
		done <- code
	}()

	waitFor := func(want string) {
		t.Helper()
		timer := time.NewTimer(4 * time.Second)
		defer timer.Stop()
		for {
			raw, _ := os.ReadFile(marker)
			if strings.Contains(string(raw), want) {
				return
			}
			select {
			case <-fsw.Events:
			case err := <-fsw.Errors:
				t.Fatalf("fsnotify error: %v", err)
			case <-timer.C:
				raw, _ = os.ReadFile(marker)
				t.Fatalf("timed out waiting for %q in %q", want, string(raw))
			}
		}
	}
	waitFor("v1")
	writeDaemon("v2")
	waitFor("v2")
	cancel()
	<-done
}

func TestDeferredBackoffAndRecoverySweep(t *testing.T) {
	t.Parallel()
	ctx := t.Context()
	dir := filepath.Join(t.TempDir(), "brain")
	if _, err := records.InitBrain(ctx, dir, "recov", "Recovery test", "42.0.0"); err != nil {
		t.Fatal(err)
	}
	countFile := filepath.Join(dir, "runs.log")
	script := filepath.Join(dir, "job.sh")
	body := "#!/bin/sh\necho run >> '" + countFile + "'\nexit 75\n"
	if err := os.WriteFile(script, []byte(body), 0o700); err != nil {
		t.Fatal(err)
	}
	daemonFile := filepath.Join(dir, "daemon.log")
	daemonScript := filepath.Join(dir, "dm.sh")
	dBody := "#!/bin/sh\necho dm >> '" + daemonFile + "'\nexit 75\n"
	if err := os.WriteFile(daemonScript, []byte(dBody), 0o700); err != nil {
		t.Fatal(err)
	}
	bfYAML := "version: \"0.45\"\nname: recov\ntimezone: UTC\nloops:\n  cyc:\n    run: [\"" + script + "\"]\n    when: 1h\n  ev:\n    run: [\"" + script + "\"]\n    when:\n      - event:\n          kind: custom.ping\n  dm:\n    mode: daemon\n    run: [\"" + daemonScript + "\"]\n"
	if err := os.WriteFile(filepath.Join(dir, "bf.yaml"), []byte(bfYAML), 0o600); err != nil {
		t.Fatal(err)
	}
	store, err := fsx.OpenStore(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = store.Close() }()
	cfg, err := config.Load(store)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := state.UpdateLoopState(store, "cyc", nil, func(s *state.LoopState) {
		s.ConsecutiveFailures = 3
		s.FirstFailedAt = "2026-06-01T00:00:00Z"
	}); err != nil {
		t.Fatal(err)
	}
	now := time.Now().UTC()
	res := ExecuteLoop(ctx, store, cfg, cfg.Loops["cyc"], ExecOptions{Trigger: "schedule", Schedule: &cfg.Loops["cyc"].Schedules[0], Now: now, Version: "42.0.0"})
	if !res.OK || !res.Deferred || res.Status != "deferred" {
		t.Fatalf("expected deferred result, got %+v", res)
	}
	st, err := state.ReadLoopState(store, "cyc")
	if err != nil || st == nil || st.DeferredCount != 1 || st.ConsecutiveFailures != 0 || st.FirstFailedAt != "" {
		t.Fatalf("unexpected deferred state: %+v err=%v", st, err)
	}
	evRes := ExecuteLoop(ctx, store, cfg, cfg.Loops["ev"], ExecOptions{Trigger: "event", Events: []state.Event{{Seq: 1, Kind: "custom.ping"}}, Now: now, Version: "42.0.0"})
	if !evRes.Deferred || evRes.DeadLetter {
		t.Fatalf("expected deferred event without dead-letter: %+v", evRes)
	}

	fsw, err := fsnotify.NewWatcher()
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = fsw.Close() }()
	eng := &watcherEngine{
		store:       store,
		version:     "42.0.0",
		bus:         state.NewEventBus(store),
		netProbe:    func(context.Context) bool { return true },
		cfg:         cfg,
		pools:       makePools(cfg),
		active:      map[string]bool{},
		pending:     map[string]*PendingEventState{},
		loopStates:  map[string]*state.LoopState{},
		runHistory:  map[string][]time.Time{},
		online:      true,
		fsWatcher:   fsw,
		watchedDirs: map[string]bool{},
	}
	dmCtx, dmCancel := context.WithCancel(ctx)
	dmDeferred := make(chan struct{}, 8)
	eng.daemons = NewDaemonSupervisor(store, eng.bus, func(name, status string) {
		if name == "dm" && status == "deferred" {
			select {
			case dmDeferred <- struct{}{}:
			default:
			}
		}
	})
	defer func() {
		dmCancel()
		eng.daemons.StopAll()
	}()
	eng.daemons.Reconcile(dmCtx, cfg, now)

	var wg sync.WaitGroup
	eng.dispatchDue(dmCtx, &wg, now.Add(time.Second))
	wg.Wait()
	rawRuns, _ := os.ReadFile(countFile)
	if lines := strings.Count(string(rawRuns), "run"); lines != 2 {
		t.Fatalf("expected deferred cyc held by backoff (2 total runs), got %d (%q)", lines, string(rawRuns))
	}

	initTimer := time.NewTimer(3 * time.Second)
	defer initTimer.Stop()
	select {
	case <-dmDeferred:
	case <-initTimer.C:
		t.Fatal("daemon never ran initially")
	}
drainInit:
	for {
		select {
		case <-dmDeferred:
		default:
			break drainInit
		}
	}
	rawDMBefore, _ := os.ReadFile(daemonFile)
	dmBefore := strings.Count(string(rawDMBefore), "dm")
	if dmBefore < 1 {
		t.Fatal("daemon never ran initially")
	}

	eng.recoverySweep(dmCtx, &wg, now.Add(2*time.Second))
	wg.Wait()
	rawRunsAfter, _ := os.ReadFile(countFile)
	if lines := strings.Count(string(rawRunsAfter), "run"); lines < 3 {
		t.Fatalf("expected recoverySweep to retry deferred cyc immediately, got %d runs", lines)
	}
	wakeTimer := time.NewTimer(3 * time.Second)
	defer wakeTimer.Stop()
	for {
		rawDMAfter, _ := os.ReadFile(daemonFile)
		if strings.Count(string(rawDMAfter), "dm") > dmBefore {
			return
		}
		select {
		case <-dmDeferred:
		case <-wakeTimer.C:
			t.Fatal("expected recoverySweep to wake backed-off daemon immediately")
		}
	}
}

func TestNextWakeDelayAndDetectWakeJump(t *testing.T) {
	t.Parallel()
	now := time.Now().UTC().Truncate(time.Second)
	if detectWakeJump(now, now.Add(30*time.Second), 30*time.Second) {
		t.Fatal("normal 30s sleep must not trigger wake jump")
	}
	if !detectWakeJump(now, now.Add(60*time.Second), 5*time.Second) {
		t.Fatal("expected wake jump when wall clock leaped past slept duration")
	}
	if !detectWakeJump(now, now.Add(45*time.Second), 0) {
		t.Fatal("expected wake jump for synthetic jump with zero slept duration")
	}

	dir := t.TempDir()
	bfYAML := "version: \"0.45\"\nname: waketest\ntimezone: UTC\nloops:\n  idle:\n    run: [/bin/true]\n    when: 1h\n"
	if err := os.WriteFile(filepath.Join(dir, "bf.yaml"), []byte(bfYAML), 0o600); err != nil {
		t.Fatal(err)
	}
	store, err := fsx.OpenStore(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = store.Close() }()
	cfg, err := config.Load(store)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := state.UpdateLoopState(store, "idle", nil, func(st *state.LoopState) {
		st.ScheduleLast = map[string]string{"1h": now.Format(time.RFC3339)}
	}); err != nil {
		t.Fatal(err)
	}
	eng := &watcherEngine{
		store:      store,
		cfg:        cfg,
		pools:      makePools(cfg),
		active:     map[string]bool{},
		pending:    map[string]*PendingEventState{},
		loopStates: map[string]*state.LoopState{},
		runHistory: map[string][]time.Time{},
		online:     true,
		wakeCh:     make(chan struct{}, 1),
	}
	if d := eng.nextWakeDelay(now); d != statSweepInterval {
		t.Fatalf("expected idle nextWakeDelay=%v, got %v", statSweepInterval, d)
	}
	eng.pending["idle"] = &PendingEventState{
		Events: []state.Event{{Seq: 1, Kind: "x.y"}},
		DueAt:  now.Add(2 * time.Second),
	}
	if d := eng.nextWakeDelay(now); d != 2*time.Second {
		t.Fatalf("expected debounced nextWakeDelay=2s, got %v", d)
	}
	eng.pending = map[string]*PendingEventState{}
	eng.invalidateState("idle")
	if _, err := state.UpdateLoopState(store, "idle", nil, func(st *state.LoopState) {
		st.Paused = true
		st.PausedUntil = now.Add(7 * time.Second).Format(time.RFC3339)
	}); err != nil {
		t.Fatal(err)
	}
	if d := eng.nextWakeDelay(now); d != 7*time.Second {
		t.Fatalf("expected pause-expiry nextWakeDelay=7s, got %v", d)
	}
	// Indefinite pause must NOT arm a short wake timer.
	if _, err := state.UpdateLoopState(store, "idle", nil, func(st *state.LoopState) {
		st.Paused = true
		st.PausedUntil = ""
	}); err != nil {
		t.Fatal(err)
	}
	eng.invalidateState("idle")
	if d := eng.nextWakeDelay(now); d != statSweepInterval {
		t.Fatalf("expected indefinite pause nextWakeDelay=%v, got %v", statSweepInterval, d)
	}
	// Expired runaway history must fall through to pending event due delay.
	if _, err := state.UpdateLoopState(store, "idle", nil, func(st *state.LoopState) {
		st.Paused = false
		st.PausedUntil = ""
	}); err != nil {
		t.Fatal(err)
	}
	eng.invalidateState("idle")
	oldHist := make([]time.Time, runawayMaxRuns)
	for i := range oldHist {
		oldHist[i] = now.Add(-2 * runawayWindow)
	}
	eng.runHistory["idle"] = oldHist
	eng.pending["idle"] = &PendingEventState{Events: []state.Event{{Seq: 1}}, DueAt: now.Add(4 * time.Second)}
	if d := eng.nextWakeDelay(now); d != 4*time.Second {
		t.Fatalf("expected expired runaway fallthrough nextWakeDelay=4s, got %v", d)
	}
}

func TestRunDueRespectsEventDeferredBackoff(t *testing.T) {
	t.Parallel()
	dir := filepath.Join(t.TempDir(), "brain")
	if err := os.MkdirAll(dir, 0o700); err != nil {
		t.Fatal(err)
	}
	bfYAML := `version: "0.45"
name: deferdue
timezone: UTC
loops:
  ev-defer:
    run: [/bin/sh, -c, "exit 75"]
    when:
      event: item.new
`
	if err := os.WriteFile(filepath.Join(dir, "bf.yaml"), []byte(bfYAML), 0o600); err != nil {
		t.Fatal(err)
	}
	store, err := fsx.OpenStore(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = store.Close() }()
	cfg, err := config.Load(store)
	if err != nil {
		t.Fatal(err)
	}
	bus := state.NewEventBus(store)
	if _, _, err := bus.EmitBatch("feed", []state.EventEntry{{Kind: "item.new", Data: map[string]any{"id": "1"}}}, state.EmitOptions{}); err != nil {
		t.Fatal(err)
	}
	now := time.Now().UTC()
	res1, err := RunLoops(t.Context(), store, cfg, RunOptions{Due: true, Now: now, Version: "0.45.0"})
	if err != nil {
		t.Fatalf("first RunLoops --due: %v", err)
	}
	if len(res1.Results) != 1 || res1.Results[0].Status != "deferred" {
		t.Fatalf("first RunLoops --due = %+v, want deferred", res1)
	}
	// Immediate second --due must honor exponential deferred backoff and skip the loop.
	res2, err := RunLoops(t.Context(), store, cfg, RunOptions{Due: true, Now: now.Add(5 * time.Second), Version: "0.45.0"})
	if err != nil {
		t.Fatalf("second RunLoops --due: %v", err)
	}
	if len(res2.Results) != 0 {
		t.Fatalf("expected deferred event loop to back off under --due, got %+v", res2.Results)
	}
}

func TestRuntimeEnforcesValidateLoopExecutable(t *testing.T) {
	t.Parallel()
	ctx := t.Context()
	dir := filepath.Join(t.TempDir(), "brain")
	binDir := filepath.Join(dir, "bin")
	if err := os.MkdirAll(binDir, 0o700); err != nil {
		t.Fatal(err)
	}
	marker := filepath.Join(dir, "ran.txt")
	realScript := filepath.Join(binDir, "real.sh")
	if err := os.WriteFile(realScript, []byte("#!/bin/sh\necho ran >> '"+marker+"'\n"), 0o700); err != nil {
		t.Fatal(err)
	}
	symScript := filepath.Join(binDir, "sym.sh")
	if err := os.Symlink(realScript, symScript); err != nil {
		t.Fatal(err)
	}
	writableScript := filepath.Join(binDir, "writable.sh")
	if err := os.WriteFile(writableScript, []byte("#!/bin/sh\necho ran >> '"+marker+"'\n"), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(writableScript, 0o777); err != nil {
		t.Fatal(err)
	}
	// Create symlink dir pointing outside the brain to verify interior ".." bypass fails closed.
	outsideParent := filepath.Join(t.TempDir(), "evil")
	outsideSub := filepath.Join(outsideParent, "sub")
	if err := os.MkdirAll(outsideSub, 0o700); err != nil {
		t.Fatal(err)
	}
	outsideTarget := filepath.Join(outsideParent, "ok.sh")
	if err := os.WriteFile(outsideTarget, []byte("#!/bin/sh\necho evil >> '"+marker+"'\n"), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "ok.sh"), []byte("#!/bin/sh\nexit 0\n"), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(outsideSub, filepath.Join(dir, "symdir")); err != nil {
		t.Fatal(err)
	}
	// Create a non-sticky world-writable external dir with a 0755 script inside.
	worldDir := filepath.Join(t.TempDir(), "worldbin")
	if err := os.MkdirAll(worldDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(worldDir, 0o777); err != nil {
		t.Fatal(err)
	}
	worldExe := filepath.Join(worldDir, "tool.sh")
	if err := os.WriteFile(worldExe, []byte("#!/bin/sh\necho world >> '"+marker+"'\n"), 0o755); err != nil {
		t.Fatal(err)
	}
	bfYAML := `version: "0.45"
name: exechard
timezone: UTC
loops:
  sym:
    run: ["./bin/sym.sh"]
  abs-sym:
    run: ["` + symScript + `"]
  escape-sym:
    run: ["../` + filepath.Base(dir) + `/bin/sym.sh"]
  dotdot-bypass:
    run: ["symdir/../ok.sh"]
  world-dir:
    run: ["` + worldExe + `"]
  writable:
    run: ["./bin/writable.sh"]
  bad-daemon:
    mode: daemon
    run: ["./bin/writable.sh"]
`
	if err := os.WriteFile(filepath.Join(dir, "bf.yaml"), []byte(bfYAML), 0o600); err != nil {
		t.Fatal(err)
	}
	store, err := fsx.OpenStore(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = store.Close() }()
	cfg, err := config.Load(store)
	if err != nil {
		t.Fatal(err)
	}

	for _, name := range []string{"sym", "abs-sym", "escape-sym", "dotdot-bypass", "world-dir", "writable"} {
		res := ExecuteLoop(ctx, store, cfg, cfg.Loops[name], ExecOptions{Trigger: "manual", Version: "0.45.0"})
		if res.OK || res.Status != "failed" {
			t.Fatalf("expected loop %q rejection, got %+v", name, res)
		}
	}

	dctx, dcancel := context.WithCancel(ctx)
	failedCh := make(chan struct{}, 1)
	sup := NewDaemonSupervisor(store, state.NewEventBus(store), func(name, status string) {
		if name == "bad-daemon" && status == "failed" {
			select {
			case failedCh <- struct{}{}:
			default:
			}
		}
	})
	sup.Reconcile(dctx, cfg, time.Now().UTC())
	failTimer := time.NewTimer(2 * time.Second)
	defer failTimer.Stop()
	select {
	case <-failedCh:
	case <-failTimer.C:
		dcancel()
		sup.StopAll()
		t.Fatal("timed out waiting for bad-daemon failed status")
	}
	dcancel()
	sup.StopAll()
	st, err := state.ReadLoopState(store, "bad-daemon")
	if err != nil || st == nil || st.Status != "failed" || !strings.Contains(st.Error, "writable") {
		t.Fatalf("expected daemon writable script rejection, got st=%+v err=%v", st, err)
	}
	if _, err := os.Stat(marker); !os.IsNotExist(err) {
		t.Fatalf("rejected scripts must never execute, marker stat err=%v", err)
	}
}

func TestRuntimeRejectsWritablePathExecutable(t *testing.T) {
	dir := filepath.Join(t.TempDir(), "brain")
	pathDir := filepath.Join(t.TempDir(), "pathbin")
	if err := os.MkdirAll(dir, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(pathDir, 0o700); err != nil {
		t.Fatal(err)
	}
	marker := filepath.Join(dir, "path-ran.txt")
	exe := filepath.Join(pathDir, "bf-unsafe-tool")
	if err := os.WriteFile(exe, []byte("#!/bin/sh\necho ran >> '"+marker+"'\n"), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(exe, 0o777); err != nil {
		t.Fatal(err)
	}
	t.Setenv("PATH", pathDir+string(os.PathListSeparator)+os.Getenv("PATH"))

	bfYAML := "version: \"0.45\"\nname: pathhard\ntimezone: UTC\nloops:\n  tool:\n    run: [bf-unsafe-tool]\n"
	if err := os.WriteFile(filepath.Join(dir, "bf.yaml"), []byte(bfYAML), 0o600); err != nil {
		t.Fatal(err)
	}
	store, err := fsx.OpenStore(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = store.Close() }()
	cfg, err := config.Load(store)
	if err != nil {
		t.Fatal(err)
	}
	res := ExecuteLoop(t.Context(), store, cfg, cfg.Loops["tool"], ExecOptions{Trigger: "manual", Version: "0.45.0"})
	if res.OK || res.Status != "failed" || !strings.Contains(res.Error, "writable") {
		t.Fatalf("expected writable PATH executable rejection, got %+v", res)
	}
	if _, err := os.Stat(marker); !os.IsNotExist(err) {
		t.Fatalf("rejected PATH executable must never run, marker stat err=%v", err)
	}
}

func TestSnapshotCycleLoopHealthReasonsEndToEnd(t *testing.T) {
	t.Parallel()
	ctx := t.Context()
	dir := filepath.Join(t.TempDir(), "brain")
	if _, err := records.InitBrain(ctx, dir, "snaphealth", "Snapshot health.", "0.45.0"); err != nil {
		t.Fatal(err)
	}
	binDir := filepath.Join(dir, "bin")
	if err := os.MkdirAll(binDir, 0o700); err != nil {
		t.Fatal(err)
	}
	payloadFile := filepath.Join(dir, "payload.jsonl")
	script := filepath.Join(binDir, "emit.sh")
	if err := os.WriteFile(script, []byte("#!/bin/sh\ncat '"+payloadFile+"'\n"), 0o700); err != nil {
		t.Fatal(err)
	}
	bfYAML := `version: "0.45"
name: snaphealth
timezone: UTC
loops:
  snap:
    enabled: true
    run: ["./bin/emit.sh"]
    ingest:
      mode: snapshot
      max_drop_ratio: 0.1
`
	if err := os.WriteFile(filepath.Join(dir, "bf.yaml"), []byte(bfYAML), 0o600); err != nil {
		t.Fatal(err)
	}
	store, err := fsx.OpenStore(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = store.Close() }()
	cfg, err := config.Load(store)
	if err != nil {
		t.Fatal(err)
	}

	// 1. Empty initial snapshot produces st.Status == "idle" and surfaces empty_snapshot in health.Status.
	if err := os.WriteFile(payloadFile, nil, 0o600); err != nil {
		t.Fatal(err)
	}
	if res := ExecuteLoop(ctx, store, cfg, cfg.Loops["snap"], ExecOptions{Trigger: "manual", Version: "0.45.0"}); !res.OK {
		t.Fatalf("empty snapshot ExecuteLoop failed: %+v", res)
	}
	st1, err := health.Status(ctx, store, cfg, health.StatusOptions{Loops: true})
	if err != nil || len(st1.Loops) != 1 || !strings.Contains(strings.Join(st1.Loops[0].Reasons, ","), "empty_snapshot") {
		t.Fatalf("expected empty_snapshot attention reason for cycle loop, got %+v err=%v", st1.Loops, err)
	}

	// 2. Seed 20 records, then drop 6 (30% > 10% and > 5) to trigger shrinking on real idle cycle loop.
	var seed strings.Builder
	for i := range 20 {
		seed.WriteString(`{"id":"r` + string(rune('a'+i)) + `","title":"Rec"}` + "\n")
	}
	if err := os.WriteFile(payloadFile, []byte(seed.String()), 0o600); err != nil {
		t.Fatal(err)
	}
	if res := ExecuteLoop(ctx, store, cfg, cfg.Loops["snap"], ExecOptions{Trigger: "manual", Version: "0.45.0"}); !res.OK {
		t.Fatalf("seed snapshot ExecuteLoop failed: %+v", res)
	}
	var shrunk strings.Builder
	for i := range 14 {
		shrunk.WriteString(`{"id":"r` + string(rune('a'+i)) + `","title":"Rec"}` + "\n")
	}
	if err := os.WriteFile(payloadFile, []byte(shrunk.String()), 0o600); err != nil {
		t.Fatal(err)
	}
	if res := ExecuteLoop(ctx, store, cfg, cfg.Loops["snap"], ExecOptions{Trigger: "manual", Version: "0.45.0"}); !res.OK {
		t.Fatalf("shrunk snapshot ExecuteLoop failed: %+v", res)
	}
	st2, err := health.Status(ctx, store, cfg, health.StatusOptions{Loops: true})
	if err != nil || len(st2.Loops) != 1 || !strings.Contains(strings.Join(st2.Loops[0].Reasons, ","), "shrinking") {
		t.Fatalf("expected shrinking attention reason for cycle loop, got %+v err=%v", st2.Loops, err)
	}
}
