package state_test

import (
	"errors"
	"os"
	"path/filepath"
	"testing"

	"github.com/fmind/brain-framework/v41/internal/fsx"
	"github.com/fmind/brain-framework/v41/internal/records"
	"github.com/fmind/brain-framework/v41/internal/state"
)

func TestListEventsFailsClosedOnSymlink(t *testing.T) {
	t.Parallel()
	dir := filepath.Join(t.TempDir(), "brain")
	if _, err := records.InitBrain(t.Context(), dir, "evhard", "Event hardening.", "41.0.0"); err != nil {
		t.Fatal(err)
	}
	store, err := fsx.OpenStore(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = store.Close() }()
	if err := os.MkdirAll(filepath.Join(dir, ".bf", "state"), 0o700); err != nil {
		t.Fatal(err)
	}
	outside := filepath.Join(t.TempDir(), "events.jsonl")
	if err := os.WriteFile(outside, []byte("{}\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(outside, filepath.Join(dir, ".bf", "state", "events.jsonl")); err != nil {
		t.Fatal(err)
	}
	if _, err := state.ListEvents(store, "evhard", state.ListEventsOptions{Limit: 10}); !errors.Is(err, fsx.ErrSymlink) {
		t.Fatalf("expected ListEvents symlink error, got %v", err)
	}
	bus := state.NewEventBus(store)
	if _, _, err := bus.EmitBatch("demo", []state.EventEntry{{Kind: "demo.ping", Data: map[string]any{"id": "1"}}}, state.EmitOptions{DryRun: true}); !errors.Is(err, fsx.ErrSymlink) {
		t.Fatalf("expected dry-run EmitBatch symlink error, got %v", err)
	}
	bus.EnableDedupeCache()
	if _, _, err := bus.EmitBatch("demo", []state.EventEntry{{Kind: "demo.ping", Data: map[string]any{"id": "1"}}}, state.EmitOptions{DryRun: true, Dedupe: true}); !errors.Is(err, fsx.ErrSymlink) {
		t.Fatalf("expected cached dry-run EmitBatch symlink error, got %v", err)
	}
}
