package retrieve_test

import (
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/fmind/brain-framework/v45/internal/config"
	"github.com/fmind/brain-framework/v45/internal/fsx"
	"github.com/fmind/brain-framework/v45/internal/health"
	"github.com/fmind/brain-framework/v45/internal/state"
)

func TestStatusSnapshotHealthAndFailureGrace(t *testing.T) {
	t.Parallel()
	ctx := t.Context()
	dir := t.TempDir()
	bfYAML := `version: 27
name: healthbrain
timezone: UTC
loops:
  snap-empty:
    run: [/bin/true]
    ingest: snapshot
  snap-empty-ok:
    run: [/bin/true]
    ingest:
      mode: snapshot
      allow_empty: true
  snap-shrink:
    run: [/bin/true]
    ingest: snapshot
  snap-rolling:
    run: [/bin/true]
    ingest:
      mode: snapshot
      rolling: true
  snap-no-shrink:
    run: [/bin/true]
    ingest:
      mode: snapshot
      max_drop_ratio: 1
  flaky-cycle:
    run: [/bin/true]
  flaky-daemon:
    mode: daemon
    run: [/bin/true]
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

	now := time.Date(2026, 12, 27, 12, 0, 0, 0, time.UTC)
	recentOK := now.Add(-6 * time.Hour).Format(time.RFC3339)

	seed := func(name string, fn func(*state.LoopState)) {
		t.Helper()
		if _, err := state.UpdateLoopState(store, name, nil, fn); err != nil {
			t.Fatal(err)
		}
	}
	seed("snap-empty", func(st *state.LoopState) {
		st.Status = "ok"
		st.LastRun = state.RunSummary{Mode: "snapshot", Records: new(0), Added: new(0), Removed: new(0)}
	})
	seed("snap-empty-ok", func(st *state.LoopState) {
		st.Status = "ok"
		st.LastRun = state.RunSummary{Mode: "snapshot", Records: new(0), Added: new(0), Removed: new(0)}
	})
	seed("snap-shrink", func(st *state.LoopState) {
		st.Status = "ok"
		st.LastRun = state.RunSummary{Mode: "snapshot", Records: new(40), Added: new(0), Removed: new(10)}
	})
	seed("snap-rolling", func(st *state.LoopState) {
		st.Status = "ok"
		st.LastRun = state.RunSummary{Mode: "snapshot", Records: new(50), Added: new(10), Removed: new(10)}
	})
	seed("snap-no-shrink", func(st *state.LoopState) {
		st.Status = "ok"
		st.LastRun = state.RunSummary{Mode: "snapshot", Records: new(10), Added: new(0), Removed: new(40)}
	})
	seed("flaky-cycle", func(st *state.LoopState) {
		st.Status = "failed"
		st.ConsecutiveFailures = 1
		st.LastSuccess = recentOK
	})
	seed("flaky-daemon", func(st *state.LoopState) {
		st.Status = "failed"
		st.ConsecutiveFailures = 1
		st.LastSuccess = recentOK
	})

	// Strict default reports empty_snapshot, shrinking, flaky-cycle, and flaky-daemon.
	resStrict, err := health.Status(ctx, store, cfg, health.StatusOptions{Loops: true, Now: now})
	if err != nil {
		t.Fatal(err)
	}
	if len(resStrict.Attention) == 0 {
		t.Fatal("expected attention items under default status")
	}
	byName := map[string]health.LoopStatusRow{}
	for _, row := range resStrict.Loops {
		byName[row.Name] = row
	}
	if !slices.Contains(byName["snap-empty"].Reasons, "empty_snapshot") {
		t.Fatalf("expected empty_snapshot on snap-empty, got %v", byName["snap-empty"].Reasons)
	}
	if len(byName["snap-empty-ok"].Reasons) != 0 {
		t.Fatalf("expected snap-empty-ok clean, got %v", byName["snap-empty-ok"].Reasons)
	}
	if !slices.Contains(byName["snap-shrink"].Reasons, "shrinking") {
		t.Fatalf("expected shrinking on snap-shrink, got %v", byName["snap-shrink"].Reasons)
	}
	if len(byName["snap-rolling"].Reasons) != 0 {
		t.Fatalf("expected snap-rolling clean, got %v", byName["snap-rolling"].Reasons)
	}
	if len(byName["snap-no-shrink"].Reasons) != 0 {
		t.Fatalf("expected snap-no-shrink clean, got %v", byName["snap-no-shrink"].Reasons)
	}
	if !slices.Contains(byName["flaky-cycle"].Reasons, "failed") || !slices.Contains(byName["flaky-daemon"].Reasons, "failed") {
		t.Fatalf("expected both flaky loops failed under strict mode")
	}

	// Grace suppresses transient cycle failure, NEVER daemon failure.
	resGrace, err := health.Status(ctx, store, cfg, health.StatusOptions{
		Loops:        true,
		MinFailures:  2,
		FailureGrace: 48 * time.Hour,
		Now:          now,
	})
	if err != nil {
		t.Fatal(err)
	}
	byGrace := map[string]health.LoopStatusRow{}
	for _, row := range resGrace.Loops {
		byGrace[row.Name] = row
	}
	if slices.Contains(byGrace["flaky-cycle"].Reasons, "failed") {
		t.Fatalf("expected flaky-cycle suppressed by grace, got %v", byGrace["flaky-cycle"].Reasons)
	}
	if !slices.Contains(byGrace["flaky-daemon"].Reasons, "failed") {
		t.Fatalf("expected flaky-daemon NOT suppressed by grace, got %v", byGrace["flaky-daemon"].Reasons)
	}
}

func TestCheckLoopsDetectsLogAndEventsTailCorruption(t *testing.T) {
	t.Parallel()
	ctx := t.Context()
	dir := t.TempDir()
	if err := os.WriteFile(filepath.Join(dir, "bf.yaml"), []byte("version: 27\nname: logchk\ntimezone: UTC\nloops:\n  job:\n    run: [/bin/true]\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	for _, sub := range []string{"logs", ".bf/state"} {
		if err := os.MkdirAll(filepath.Join(dir, sub), 0o700); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.WriteFile(filepath.Join(dir, "logs/job.jsonl"), []byte("{\"ok\":true}\n\x00not-json"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, ".bf/state/events.jsonl"), []byte("{\"seq\":1}\n{bad"), 0o600); err != nil {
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
	res, err := health.Check(ctx, store, cfg, health.CheckOptions{Only: []string{"loops"}})
	if err != nil {
		t.Fatal(err)
	}
	var sawLog, sawEvents bool
	for _, w := range res.Warnings {
		if strings.Contains(w.Ref, "logs/job.jsonl") && strings.Contains(w.Message, "NUL bytes") {
			sawLog = true
		}
		if strings.Contains(w.Ref, "events.jsonl") && strings.Contains(w.Message, "malformed JSONL") {
			sawEvents = true
		}
	}
	if !sawLog || !sawEvents {
		t.Fatalf("expected log and events tail corruption warnings, got: %+v", res.Warnings)
	}

	// Default full check (config + loops) must emit log/event tail warnings ONCE, not twice.
	resFull, err := health.Check(ctx, store, cfg, health.CheckOptions{})
	if err != nil {
		t.Fatal(err)
	}
	logWarns, evWarns := 0, 0
	for _, w := range resFull.Warnings {
		if strings.Contains(w.Ref, "logs/job.jsonl") && strings.Contains(w.Message, "NUL bytes") {
			logWarns++
		}
		if strings.Contains(w.Ref, "events.jsonl") && strings.Contains(w.Message, "malformed JSONL") {
			evWarns++
		}
	}
	if logWarns != 1 || evWarns != 1 {
		t.Fatalf("expected exactly 1 warning each in full check, got log=%d events=%d warnings=%+v", logWarns, evWarns, resFull.Warnings)
	}

	// Symlinked events.jsonl must fail closed in bf check.
	evPath := filepath.Join(dir, ".bf/state/events.jsonl")
	_ = os.Remove(evPath)
	if err := os.Symlink(filepath.Join(dir, "bf.yaml"), evPath); err != nil {
		t.Fatal(err)
	}
	resSym, err := health.Check(ctx, store, cfg, health.CheckOptions{})
	if err != nil {
		t.Fatal(err)
	}
	sawSymErr := false
	for _, e := range resSym.Errors {
		if strings.Contains(e.Ref, "events.jsonl") {
			sawSymErr = true
		}
	}
	if !sawSymErr {
		t.Fatalf("expected error for symlinked events.jsonl, got errors=%+v", resSym.Errors)
	}
}
