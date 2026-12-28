package retrieve_test

import (
	"os"
	"path/filepath"
	"testing"

	"github.com/fmind/brain-framework/v44/internal/config"
	"github.com/fmind/brain-framework/v44/internal/fsx"
	"github.com/fmind/brain-framework/v44/internal/records"
	"github.com/fmind/brain-framework/v44/internal/retrieve"
	"github.com/fmind/brain-framework/v44/internal/state"
)

func TestDoctorAggregatesStatusCheckOrphansAndEval(t *testing.T) {
	t.Parallel()
	ctx := t.Context()
	dir := t.TempDir()
	for _, sub := range []string{"concepts", "projects", "actions", "evals", ".bf/state/loops"} {
		if err := os.MkdirAll(filepath.Join(dir, sub), 0o700); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.WriteFile(filepath.Join(dir, "job.sh"), []byte("#!/bin/sh\nexit 0\n"), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "bf.yaml"), []byte("version: 26\nname: docbrain\ntimezone: UTC\nloops:\n  job:\n    enabled: true\n    run: [\"./job.sh\"]\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "concepts/a.md"), []byte("---\ntype: concept\nstatus: stable\ncreated: 2026-12-01\nupdated: 2026-12-01\ndescription: Alpha note.\n---\n\n# Alpha\n\nSignal word.\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "evals/cases.yaml"), []byte("cases:\n  - name: hit-alpha\n    engine: query\n    query: signal\n    expect_refs: [concepts/a.md]\n"), 0o600); err != nil {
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
	if _, err := records.BuildNotes(ctx, store, cfg, "44.0.0", false, nil); err != nil {
		t.Fatal(err)
	}

	clean, err := retrieve.Doctor(ctx, store, cfg, retrieve.DoctorOptions{RunEval: true, Version: "44.0.0"})
	if err != nil || !clean.OK || clean.ErrorCount != 0 || clean.WarningCount != 0 || clean.Eval == nil {
		t.Fatalf("expected healthy doctor, got %+v err=%v", clean, err)
	}

	// Add failing loop state, orphan state file, and failing eval case.
	if err := state.SaveLoopState(store, &state.LoopState{Name: "job", Status: "failed", ConsecutiveFailures: 2, Error: "boom"}, nil, false); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, ".bf/state/loops/ghost.json"), []byte("{}\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "evals/cases.yaml"), []byte("cases:\n  - name: miss\n    engine: query\n    query: nonexistenttoken\n    expect_refs: [concepts/a.md]\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	res, err := retrieve.Doctor(ctx, store, cfg, retrieve.DoctorOptions{RunEval: true, Strict: true, Version: "44.0.0"})
	if err != nil || res.OK || res.ErrorCount < 2 || res.WarningCount < 1 {
		t.Fatalf("expected failing doctor with warnings, got %+v err=%v", res, err)
	}
}
