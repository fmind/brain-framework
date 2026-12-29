package runtime

import (
	"bufio"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"syscall"
	"time"

	"github.com/fmind/brain-framework/v45/internal/config"
	"github.com/fmind/brain-framework/v45/internal/fsx"
	"github.com/fmind/brain-framework/v45/internal/model"
	"github.com/fmind/brain-framework/v45/internal/schedule"
	"github.com/fmind/brain-framework/v45/internal/state"
)

const (
	daemonInitialBackoff = time.Second
	daemonMaxBackoff     = 5 * time.Minute
	daemonHealthAfter    = 30 * time.Second
)

type daemonEntry struct {
	specHash string
	cancel   context.CancelFunc
	wakeCh   chan struct{}
	done     chan struct{}
}

// DaemonSupervisor manages long-lived mode: daemon loops with backoff,
// line-by-line stdout emit streaming, exit 75 deferral, clean stopped state
// on shutdown, and hot-reconcile on config or in-brain script SHA-256 changes.
type DaemonSupervisor struct {
	store    *fsx.Store
	bus      *state.EventBus
	onStatus func(name, status string)

	mu      sync.Mutex
	running map[string]*daemonEntry
}

// NewDaemonSupervisor constructs a DaemonSupervisor bound to store and bus.
func NewDaemonSupervisor(store *fsx.Store, bus *state.EventBus, onStatus func(name, status string)) *DaemonSupervisor {
	return &DaemonSupervisor{
		store:    store,
		bus:      bus,
		onStatus: onStatus,
		running:  map[string]*daemonEntry{},
	}
}

// Reconcile starts newly enabled/changed daemons and stops removed or paused ones.
func (s *DaemonSupervisor) Reconcile(parentCtx context.Context, cfg *config.Config, now time.Time) {
	desired := map[string]config.LoopSpec{}
	hashes := map[string]string{}
	for name, lp := range cfg.Loops {
		if !lp.Enabled || lp.Mode != "daemon" {
			continue
		}
		st, _ := state.LoadLoopState(s.store, name, -1, true)
		if st.IsPaused(now) {
			continue
		}
		desired[name] = lp
		hashes[name] = daemonSpecHash(s.store, lp)
	}

	s.mu.Lock()
	var toStop []*daemonEntry
	for name, ent := range s.running {
		if _, keep := desired[name]; !keep || hashes[name] != ent.specHash {
			toStop = append(toStop, ent)
			delete(s.running, name)
		}
	}
	s.mu.Unlock()

	for _, ent := range toStop {
		ent.cancel()
		<-ent.done
	}

	for name, lp := range desired {
		s.mu.Lock()
		_, exists := s.running[name]
		if exists {
			s.mu.Unlock()
			continue
		}
		ctx, cancel := context.WithCancel(parentCtx)
		wakeCh := make(chan struct{}, 1)
		done := make(chan struct{})
		s.running[name] = &daemonEntry{specHash: hashes[name], cancel: cancel, wakeCh: wakeCh, done: done}
		s.mu.Unlock()
		go s.superviseOne(ctx, cfg, lp, wakeCh, done)
	}
}

// WakeBackoffs immediately wakes every running daemon currently sleeping in retry backoff.
func (s *DaemonSupervisor) WakeBackoffs() {
	s.mu.Lock()
	defer s.mu.Unlock()
	for _, ent := range s.running {
		select {
		case ent.wakeCh <- struct{}{}:
		default:
		}
	}
}

// StopAll gracefully cancels and waits for every running daemon goroutine.
func (s *DaemonSupervisor) StopAll() {
	s.mu.Lock()
	entries := make([]*daemonEntry, 0, len(s.running))
	for name, ent := range s.running {
		entries = append(entries, ent)
		delete(s.running, name)
	}
	s.mu.Unlock()
	for _, ent := range entries {
		ent.cancel()
		<-ent.done
	}
}

func (s *DaemonSupervisor) superviseOne(ctx context.Context, cfg *config.Config, lp config.LoopSpec, wakeCh <-chan struct{}, done chan struct{}) {
	defer close(done)
	backoff := daemonInitialBackoff
	for ctx.Err() == nil {
		healthy, exitCode, stderrTail, secrets, runErr := s.runOnce(ctx, cfg, lp)
		nowISO := model.NowUTC(time.Time{})
		if ctx.Err() != nil {
			_, _ = state.UpdateLoopState(s.store, lp.Name, secrets, func(st *state.LoopState) {
				st.Status = "stopped"
				st.LastEnd = nowISO
			})
			s.notify(lp.Name, "stopped")
			return
		}
		if healthy {
			backoff = daemonInitialBackoff
		}
		switch {
		case exitCode == 0 && runErr == nil:
			_, _ = state.UpdateLoopState(s.store, lp.Name, secrets, func(st *state.LoopState) {
				st.Status = "ok"
				st.Error = ""
				st.ConsecutiveFailures = 0
				st.FirstFailedAt = ""
				st.DeferredSince = ""
				st.DeferredCount = 0
				st.LastEnd = nowISO
			})
			s.notify(lp.Name, "ok")
		case exitCode == model.ExitDeferred:
			errMsg := model.NewRedactor(secrets).Redact(stderrTail)
			_, _ = state.UpdateLoopState(s.store, lp.Name, secrets, func(st *state.LoopState) {
				st.Status = "deferred"
				st.DeferredCount++
				if st.DeferredSince == "" {
					st.DeferredSince = nowISO
				}
				st.ConsecutiveFailures = 0
				st.FirstFailedAt = ""
				st.Error = errMsg
				st.LastEnd = nowISO
			})
			s.notify(lp.Name, "deferred")
		default:
			errMsg := stderrTail
			if errMsg == "" && runErr != nil {
				errMsg = runErr.Error()
			}
			if errMsg == "" {
				errMsg = "daemon exited"
			}
			errMsg = model.NewRedactor(secrets).Redact(errMsg)
			_, _ = state.UpdateLoopState(s.store, lp.Name, secrets, func(st *state.LoopState) {
				st.Failures++
				st.ConsecutiveFailures++
				st.Status = "failed"
				st.DeferredSince = ""
				st.DeferredCount = 0
				st.Error = errMsg
				st.LastEnd = nowISO
				if st.FirstFailedAt == "" {
					st.FirstFailedAt = nowISO
				}
			})
			s.notify(lp.Name, "failed")
		}
		select {
		case <-ctx.Done():
			return
		case <-wakeCh:
			backoff = daemonInitialBackoff
			continue
		case <-time.After(schedule.JitteredBackoff(backoff)):
		}
		backoff = min(daemonMaxBackoff, backoff*2)
	}
}

func (s *DaemonSupervisor) runOnce(ctx context.Context, cfg *config.Config, lp config.LoopSpec) (healthy bool, exitCode int, stderrTail string, secrets []string, err error) {
	lk, err := fsx.AcquireLock(s.store.Root(), state.LoopLockRel(lp.Name), 0)
	if err != nil {
		if errors.Is(err, fsx.ErrBusy) {
			return false, model.ExitDeferred, "", nil, err
		}
		return false, 1, "", nil, err
	}
	defer func() { _ = lk.Release() }()
	argv, err := config.ResolveLoopArgv(lp)
	if err != nil {
		return false, 1, "", nil, err
	}
	execPath, argv0, err := config.ResolveValidatedExecutable(s.store, argv[0])
	if err != nil {
		return false, 1, "", nil, err
	}
	argv[0] = argv0
	argv = expandArgvPlaceholders(argv, s.store.RootPath(), lp.Name, s.store.Abs(state.LoopDirRel(lp.Name)), "", "")
	runID := newRunID(lp.Name)
	env, secrets, err := BuildLoopEnv(s.store, cfg, lp, runID, "daemon", "", "", nil, nil)
	if err != nil {
		return false, 1, "", nil, err
	}
	cmd := exec.Command(execPath, argv[1:]...) //nolint:gosec,noctx // operator-configured argv; waitCmdAndPipes handles graceful SIGTERM->SIGKILL on process group
	if len(argv) > 0 && argv[0] != "" {
		cmd.Args[0] = argv[0]
	}
	cmd.Dir = s.store.RootPath()
	cmd.Env = env
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	stdoutPipe, err := cmd.StdoutPipe()
	if err != nil {
		return false, 1, "", secrets, err
	}
	stderrPipe, err := cmd.StderrPipe()
	if err != nil {
		return false, 1, "", secrets, err
	}
	if err := cmd.Start(); err != nil {
		return false, 127, "", secrets, err
	}
	markRunning(s.store, lp.Name, s.onStatus)
	started := time.Now()
	var wg sync.WaitGroup
	wg.Go(func() {
		drainDaemonStdout(stdoutPipe, s.store, s.bus, lp.Name, lp.Emit, runID, secrets)
	})
	wg.Go(func() {
		stderrTail = drainStderr(stderrPipe, s.store, lp.Name, runID, secrets)
	})
	pipesDone := make(chan struct{})
	go func() {
		wg.Wait()
		close(pipesDone)
	}()
	waitErr, _ := waitCmdAndPipes(ctx, cmd, pipesDone)
	healthy = time.Since(started) >= daemonHealthAfter
	if waitErr != nil {
		if ee, ok := errors.AsType[*exec.ExitError](waitErr); ok {
			return healthy, ee.ExitCode(), stderrTail, secrets, waitErr
		}
		return healthy, 1, stderrTail, secrets, waitErr
	}
	return healthy, 0, stderrTail, secrets, nil
}

func drainDaemonStdout(r io.Reader, store *fsx.Store, bus *state.EventBus, loopName, emitKind, runID string, secrets []string) {
	br := bufio.NewReaderSize(r, 4096)
	var line []byte
	dropping := false
	for {
		frag, err := br.ReadSlice('\n')
		if errors.Is(err, bufio.ErrBufferFull) {
			if !dropping && len(line)+len(frag) <= state.MaxEventLineBytes {
				line = append(line, frag...)
			} else {
				dropping = true
				line = line[:0]
			}
			continue
		}
		if len(frag) > 0 && !dropping && len(line)+len(frag) <= state.MaxEventLineBytes {
			line = append(line, frag...)
		} else if len(frag) > 0 {
			dropping = true
		}
		if dropping {
			_ = state.AppendLoopRecord(store, loopName, state.LogEntry{
				Time:     model.NowUTC(time.Time{}),
				Severity: "WARN",
				Message:  "emit.oversized",
				Run:      runID,
			}, secrets)
		} else if len(line) > 0 && emitKind != "" {
			if _, eerr := bus.EmitOutputEvents(loopName, emitKind, line, secrets); eerr != nil {
				_ = state.AppendLoopRecord(store, loopName, state.LogEntry{
					Time:     model.NowUTC(time.Time{}),
					Severity: "WARN",
					Message:  "emit.failed",
					Run:      runID,
					Error:    model.NewRedactor(secrets).Redact(eerr.Error()),
				}, secrets)
			}
		}
		line = line[:0]
		dropping = false
		if err != nil {
			return
		}
	}
}

func (s *DaemonSupervisor) notify(name, status string) {
	if s.onStatus != nil {
		s.onStatus(name, status)
	}
}

func daemonSpecHash(store *fsx.Store, lp config.LoopSpec) string {
	h := sha256.New()
	raw, _ := model.EncodeJSON(lp)
	_, _ = h.Write(raw)
	argv, err := config.ResolveLoopArgv(lp)
	if err != nil {
		return hex.EncodeToString(h.Sum(nil))
	}
	root := store.RootPath()
	for _, arg := range argv {
		if strings.Contains(arg, "{{") || strings.Contains(arg, "..") {
			continue
		}
		cand := arg
		if !filepath.IsAbs(cand) {
			cand = filepath.Join(root, cand)
		}
		rel, rerr := filepath.Rel(root, cand)
		if rerr != nil || rel == "." || strings.HasPrefix(rel, "..") {
			continue
		}
		relSlash := filepath.ToSlash(rel)
		if f, info, oerr := fsx.OpenRegularNoFollow(store.Root(), relSlash, false); oerr == nil {
			_, _ = fmt.Fprintf(h, "%s\x00%s\x00%d\x00", relSlash, info.ModTime().UTC().Format(time.RFC3339Nano), info.Size())
			if info.Size() <= 1<<20 {
				_, _ = io.Copy(h, io.LimitReader(f, 1<<20))
			}
			_ = f.Close()
		}
	}
	return hex.EncodeToString(h.Sum(nil))
}
