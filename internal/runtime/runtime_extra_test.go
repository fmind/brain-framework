package runtime_test

import (
	"context"
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/fsnotify/fsnotify"

	"github.com/fmind/brain-framework/v45/internal/config"
	"github.com/fmind/brain-framework/v45/internal/cronexpr"
	"github.com/fmind/brain-framework/v45/internal/fsx"
	"github.com/fmind/brain-framework/v45/internal/records"
	"github.com/fmind/brain-framework/v45/internal/runtime"
	"github.com/fmind/brain-framework/v45/internal/schedule"
	"github.com/fmind/brain-framework/v45/internal/state"
)

func TestRuntimeCronBackoffDueAndDaemonSupervisor(t *testing.T) {
	t.Parallel()
	for _, expr := range []string{"@hourly", "@daily", "*/15 9-17 * jan-dec mon-fri", "0 0 1,15 * *"} {
		if _, err := cronexpr.Parse(expr); err != nil {
			t.Fatalf("cronexpr.Parse(%q): %v", expr, err)
		}
	}
	if _, err := cronexpr.Parse("bad cron"); err == nil {
		t.Fatal("expected bad cron error")
	}

	now := time.Date(2026, 1, 2, 12, 0, 0, 0, time.UTC)
	lp := config.LoopSpec{
		Name:    "sync",
		Enabled: true,
		Mode:    "cycle",
		Window:  config.WindowSpec{Backfill: 24 * time.Hour, Overlap: time.Hour},
		Schedules: []config.ScheduleTrigger{
			{Raw: "10m", Every: 10 * time.Minute},
		},
	}
	st := &state.LoopState{Name: "sync", LastSuccess: now.Add(-2 * time.Hour).Format(time.RFC3339), ScheduleLast: map[string]string{"10m": now.Add(-time.Hour).Format(time.RFC3339)}}
	if !schedule.IsScheduleOverdue(lp, st, now, time.UTC) {
		t.Fatal("expected schedule overdue")
	}
	if due := schedule.DueSchedules(lp, st, now, time.UTC); len(due) != 1 {
		t.Fatalf("expected 1 due schedule, got %+v", due)
	}
	if start, end := schedule.ComputeWindow(lp, &lp.Schedules[0], st, now); start == "" || end == "" {
		t.Fatalf("ComputeWindow: %q %q", start, end)
	}
	if schedule.BackoffRemaining(now.Add(-5*time.Second).Format(time.RFC3339), 2, schedule.BackoffCap(lp), now) <= 0 {
		t.Fatal("expected active backoff")
	}
	if schedule.JitteredBackoff(time.Second) <= 0 {
		t.Fatal("expected positive jittered backoff")
	}
	defLP := config.LoopSpec{Name: "ev", Mode: "cycle", Enabled: true}
	defSt := &state.LoopState{Status: "deferred", DeferredSince: now.Add(-25 * time.Hour).Format(time.RFC3339)}
	if !schedule.IsDeferredOverdue(defLP, defSt, now) {
		t.Fatal("expected deferred overdue")
	}

	// DaemonSupervisor starts, streams emitted event, and stops cleanly.
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	dir := filepath.Join(t.TempDir(), "brain")
	if _, err := records.InitBrain(ctx, dir, "dbrain", "Daemon test.", "41.0.0"); err != nil {
		t.Fatal(err)
	}
	script := filepath.Join(dir, "daemon.sh")
	if err := os.WriteFile(script, []byte("#!/bin/sh\necho '{\"id\":\"d1\"}'\nsleep 5\n"), 0o700); err != nil {
		t.Fatal(err)
	}
	bfYAML := "version: 27\nname: dbrain\ntimezone: UTC\nloops:\n  dem:\n    enabled: true\n    mode: daemon\n    emit: dem.tick\n    run: [\"" + script + "\"]\n"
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
	stateDir := store.Abs(".bf/state")
	if err := os.MkdirAll(stateDir, 0o700); err != nil {
		t.Fatal(err)
	}
	fsw, err := fsnotify.NewWatcher()
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = fsw.Close() }()
	if err := fsw.Add(stateDir); err != nil {
		t.Fatal(err)
	}
	sup := runtime.NewDaemonSupervisor(store, bus, nil)
	sup.Reconcile(ctx, cfg, time.Now().UTC())
	waitTimer := time.NewTimer(3 * time.Second)
	defer waitTimer.Stop()
waitEvent:
	for {
		if seq, err := state.LatestEventSeq(store); err == nil && seq > 0 {
			break
		}
		select {
		case <-fsw.Events:
		case err := <-fsw.Errors:
			t.Fatalf("fsnotify error: %v", err)
		case <-waitTimer.C:
			break waitEvent
		}
	}
	sup.StopAll()
	if seq, err := state.LatestEventSeq(store); err != nil || seq < 1 {
		t.Fatalf("expected daemon to emit at least 1 event: seq=%d err=%v", seq, err)
	}
}
