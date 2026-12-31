package runtime_test

import (
	"context"
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/fmind/brain-framework/v45/internal/config"
	"github.com/fmind/brain-framework/v45/internal/fsx"
	"github.com/fmind/brain-framework/v45/internal/records"
	"github.com/fmind/brain-framework/v45/internal/runtime"
	"github.com/fmind/brain-framework/v45/internal/state"
)

func TestRuntimePendingStateDaemonDeferAndLegacyCleanup(t *testing.T) {
	t.Parallel()
	now := time.Date(2026, 5, 1, 10, 0, 0, 0, time.UTC)

	// PendingEventState cooldown, cursor flush amortization, and drain.
	var p runtime.PendingEventState
	ev := state.Event{Seq: 1, Kind: "a", Source: "s"}
	trig := config.EventTrigger{Kind: "a", Debounce: time.Second, Cooldown: 30 * time.Second}
	p.Enqueue(ev, trig, now)
	if p.Ready(now, time.Time{}, time.UTC) {
		t.Fatal("should wait for debounce")
	}
	if p.Ready(now.Add(2*time.Second), now, time.UTC) {
		t.Fatal("should wait for cooldown")
	}
	if !p.Ready(now.Add(31*time.Second), now, time.UTC) {
		t.Fatal("should be ready after debounce+cooldown")
	}
	if !p.ShouldFlushCursor(2000, 0) {
		t.Fatal("expected cursor flush at 2000 seqs")
	}
	p.ResetCursorCounters()
	if drained := p.Drain(); len(drained) != 1 || len(p.Events) != 0 {
		t.Fatalf("unexpected Drain: %+v", drained)
	}

	// Daemon exit 75 sets deferred state, stop cancels cleanly.
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	dir := filepath.Join(t.TempDir(), "brain")
	if _, err := records.InitBrain(ctx, dir, "ddefer", "Daemon defer.", "41.0.0"); err != nil {
		t.Fatal(err)
	}
	script := filepath.Join(dir, "defer.sh")
	if err := os.WriteFile(script, []byte("#!/bin/sh\nexit 75\n"), 0o700); err != nil {
		t.Fatal(err)
	}
	bfYAML := "version: 27\nname: ddefer\ntimezone: UTC\nloops:\n  df:\n    enabled: true\n    mode: daemon\n    run: [\"" + script + "\"]\n"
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
	deferredCh := make(chan struct{}, 1)
	sup := runtime.NewDaemonSupervisor(store, state.NewEventBus(store), func(name, status string) {
		if name == "df" && status == "deferred" {
			select {
			case deferredCh <- struct{}{}:
			default:
			}
		}
	})
	sup.Reconcile(ctx, cfg, time.Now().UTC())
	waitTimer := time.NewTimer(3 * time.Second)
	defer waitTimer.Stop()
	select {
	case <-deferredCh:
	case <-waitTimer.C:
		sup.StopAll()
		t.Fatal("timed out waiting for daemon deferred status")
	}
	sup.StopAll()
	if st, err := state.ReadLoopState(store, "df"); err != nil || st == nil || st.Status != "deferred" {
		t.Fatalf("expected daemon deferred state: %+v err=%v", st, err)
	}
	// ResolveExecutableArgv rewrites "bf" to current executable.
	if argv, err := runtime.ResolveExecutableArgv([]string{"bf", "status"}); err != nil || argv[0] == "bf" {
		t.Fatalf("ResolveExecutableArgv: %v err=%v", argv, err)
	}
}

func TestScheduleLastCanonicalKeyRecorded(t *testing.T) {
	t.Parallel()
	now := time.Date(2026, 12, 25, 7, 0, 0, 0, time.UTC)
	// Running a scheduled loop writes the canonical schedule key.
	ctx := t.Context()
	dir := filepath.Join(t.TempDir(), "brain")
	if _, err := records.InitBrain(ctx, dir, "migsched", "Schedule key test.", "45.0.0"); err != nil {
		t.Fatal(err)
	}
	script := filepath.Join(dir, "ok.sh")
	if err := os.WriteFile(script, []byte("#!/bin/sh\nexit 0\n"), 0o700); err != nil {
		t.Fatal(err)
	}
	bfYAML := "version: 27\nname: migsched\ntimezone: UTC\nloops:\n  job:\n    enabled: true\n    when: 1h\n    run: [\"" + script + "\"]\n"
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
	sc := cfg.Loops["job"].Schedules[0]
	res := runtime.ExecuteLoop(ctx, store, cfg, cfg.Loops["job"], runtime.ExecOptions{
		Trigger: "schedule", Schedule: &sc, Now: now, Version: "45.0.0",
	})
	if !res.OK {
		t.Fatalf("ExecuteLoop failed: %+v", res)
	}
	after, err := state.ReadLoopState(store, "job")
	if err != nil {
		t.Fatal(err)
	}
	if after.ScheduleLast["1h"] == "" {
		t.Fatalf("expected canonical schedule_last[1h] set: %+v", after.ScheduleLast)
	}
}
