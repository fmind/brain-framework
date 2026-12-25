package runtime_test

import (
	"context"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/fmind/brain-framework/v41/internal/config"
	"github.com/fmind/brain-framework/v41/internal/cronexpr"
	"github.com/fmind/brain-framework/v41/internal/fsx"
	"github.com/fmind/brain-framework/v41/internal/records"
	"github.com/fmind/brain-framework/v41/internal/runtime"
	"github.com/fmind/brain-framework/v41/internal/schedule"
	"github.com/fmind/brain-framework/v41/internal/state"
)

func TestCronDSTActiveHoursAndWindow(t *testing.T) {
	t.Parallel()
	ny, err := time.LoadLocation("America/New_York")
	if err != nil {
		t.Fatal(err)
	}
	expr, err := cronexpr.Parse("30 1 * * *")
	if err != nil {
		t.Fatal(err)
	}
	// DST fall-back on 2026-11-01: 01:30 occurs twice (EDT 05:30Z and EST 06:30Z).
	secondInstant := time.Date(2026, 11, 1, 6, 35, 0, 0, time.UTC)
	prev, ok := expr.PrevMatch(secondInstant, ny)
	if !ok || !prev.Equal(time.Date(2026, 11, 1, 6, 30, 0, 0, time.UTC)) {
		t.Fatalf("fall-back prev = %v ok=%v, want 06:30Z", prev, ok)
	}
	firstInstant := time.Date(2026, 11, 1, 5, 35, 0, 0, time.UTC)
	prev1, ok := expr.PrevMatch(firstInstant, ny)
	if !ok || !prev1.Equal(time.Date(2026, 11, 1, 5, 30, 0, 0, time.UTC)) {
		t.Fatalf("fall-back first prev = %v ok=%v, want 05:30Z", prev1, ok)
	}

	// Overnight active_hours wrap (22:00-06:00).
	if !schedule.InActiveHours("22:00-06:00", time.Date(2026, 1, 1, 23, 30, 0, 0, time.UTC), time.UTC) {
		t.Fatal("expected 23:30 inside 22:00-06:00")
	}
	if schedule.InActiveHours("22:00-06:00", time.Date(2026, 1, 1, 12, 0, 0, 0, time.UTC), time.UTC) {
		t.Fatal("expected 12:00 outside 22:00-06:00")
	}
	if !schedule.InActiveHours("22:00-06:00", time.Date(2026, 1, 2, 5, 59, 0, 0, time.UTC), time.UTC) {
		t.Fatal("expected 05:59 inside 22:00-06:00")
	}
}

func TestMatcherEchoGuardDebounceAndPredicates(t *testing.T) {
	t.Parallel()
	trig := config.EventTrigger{
		Kind: "item.added",
		Where: map[string]config.EventPredicate{
			"data.tag":  {Kind: "eq", Value: "urgent"},
			"data.path": {Kind: "prefix", Prefix: "concepts/"},
			"data.flag": {Kind: "exists", Exists: true},
			"data.env":  {Kind: "in", InVals: []any{"prod", "stage"}},
		},
		Debounce: 2 * time.Second,
	}
	ev := state.Event{
		Seq:    1,
		Kind:   "item.added",
		Source: "feed",
		Data:   map[string]any{"tag": "urgent", "path": "concepts/a.md", "flag": 1, "env": "prod"},
	}
	if !runtime.EventMatchesTrigger(ev, "worker", trig) {
		t.Fatal("expected event to match trigger")
	}
	// Self-loop echo guard must drop events emitted by the loop itself.
	if runtime.EventMatchesTrigger(ev, "feed", trig) {
		t.Fatal("expected echo guard to suppress self-emitted event")
	}

	// Trailing-edge debounce stretches up to 4x (8s).
	t0 := time.Date(2026, 1, 1, 0, 0, 0, 0, time.UTC)
	var p runtime.PendingEventState
	p.Enqueue(ev, trig, t0)
	p.Enqueue(ev, trig, t0.Add(7*time.Second))
	if !p.DueAt.Equal(t0.Add(8 * time.Second)) {
		t.Fatalf("debounce cap = %v, want %v", p.DueAt, t0.Add(8*time.Second))
	}
}

func TestExecuteRunAndWatchLifecycle(t *testing.T) {
	t.Parallel()
	ctx := t.Context()
	dir := filepath.Join(t.TempDir(), "brain")
	if _, err := records.InitBrain(ctx, dir, "rtbrain", "Runtime test.", "41.0.0"); err != nil {
		t.Fatal(err)
	}
	script := `#!/bin/sh
echo "stderr token=SECRET_VALUE_987654" >&2
if [ "$BF_LOOP" = "skipper" ]; then exit 10; fi
if [ "$BF_LOOP" = "deferrer" ]; then exit 75; fi
if [ "$BF_LOOP" = "failer" ]; then exit 1; fi
echo '{"id":"r1","title":"Loop item","text":"hello"}'
`
	if err := os.MkdirAll(filepath.Join(dir, "routines"), 0o700); err != nil {
		t.Fatal(err)
	}
	scriptPath := filepath.Join(dir, "routines/ing.sh")
	if err := os.WriteFile(scriptPath, []byte(script), 0o700); err != nil {
		t.Fatal(err)
	}
	bfYAML := `version: 24
name: rtbrain
timezone: UTC
loops:
  ing:
    enabled: true
    home: isolated
    run: ["` + scriptPath + `"]
    ingest:
      mode: upsert
  skipper:
    enabled: true
    run: ["` + scriptPath + `"]
  deferrer:
    enabled: true
    run: ["` + scriptPath + `"]
  failer:
    enabled: true
    run: ["` + scriptPath + `"]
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

	// Run ingest loop and verify secret redaction + isolated HOME + last_run mode.
	rres, err := runtime.RunLoops(ctx, store, cfg, runtime.RunOptions{Loops: []string{"ing"}, Version: "41.0.0"})
	if err != nil || !rres.OK || rres.Ran != 1 {
		t.Fatalf("ing run: %+v err=%v", rres, err)
	}
	if ingSt, err := state.ReadLoopState(store, "ing"); err != nil || ingSt == nil || ingSt.LastRun["mode"] != "upsert" {
		t.Fatalf("expected last_run.mode=upsert: %+v err=%v", ingSt, err)
	}
	logBytes, err := os.ReadFile(store.Abs(state.LogRel("ing")))
	if err != nil || strings.Contains(string(logBytes), "SECRET_VALUE_987654") {
		t.Fatalf("stderr log leaked secret: %s err=%v", logBytes, err)
	}

	// Exit 10 skipped and exit 75 deferred return OK=true.
	sk, err := runtime.RunLoops(ctx, store, cfg, runtime.RunOptions{Loops: []string{"skipper"}, Version: "41.0.0"})
	if err != nil || !sk.OK || sk.Skipped != 1 {
		t.Fatalf("skipper: %+v err=%v", sk, err)
	}
	df, err := runtime.RunLoops(ctx, store, cfg, runtime.RunOptions{Loops: []string{"deferrer"}, Version: "41.0.0"})
	if err != nil || !df.OK || !df.Results[0].Deferred {
		t.Fatalf("deferrer: %+v err=%v", df, err)
	}

	// Event dead-letter after 3 consecutive event failures.
	ev := state.Event{Seq: 5, Kind: "item.added", Source: "feed"}
	for range 3 {
		_ = runtime.ExecuteLoop(ctx, store, cfg, cfg.Loops["failer"], runtime.ExecOptions{
			Trigger: "event", Events: []state.Event{ev}, Version: "41.0.0",
		})
	}
	st, err := state.ReadLoopState(store, "failer")
	if err != nil || st.DeadLettered != 1 || st.LastDeadLetterSeq != 5 || st.EventSeq != 5 {
		t.Fatalf("expected dead-letter after 3 event failures: %+v err=%v", st, err)
	}

	// Watch starts cleanly, broadcasts snapshot, and drains on context cancel.
	wctx, cancel := context.WithCancel(ctx)
	gotSnap := false
	codeCh := make(chan int, 1)
	go func() {
		code, _ := runtime.Watch(wctx, store, cfg, runtime.WatchOptions{
			Version:   "41.0.0",
			NoSignals: true,
			OnSnapshot: func(s runtime.WatchSnapshot) {
				if !gotSnap && s.Brain == "rtbrain" {
					gotSnap = true
					cancel()
				}
			},
		})
		codeCh <- code
	}()
	select {
	case code := <-codeCh:
		if code != 0 {
			t.Fatalf("watch exit code = %d, want 0", code)
		}
	case <-time.After(5 * time.Second):
		cancel()
		t.Fatal("watch did not exit cleanly")
	}
}
