package records_test

import (
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/fmind/brain-framework/v41/internal/config"
	"github.com/fmind/brain-framework/v41/internal/fsx"
	"github.com/fmind/brain-framework/v41/internal/records"
	"github.com/fmind/brain-framework/v41/internal/state"
)

func TestExportViewUsesViewLockAndPrunesLegacyExportLocks(t *testing.T) {
	t.Parallel()
	ctx := t.Context()
	dir := filepath.Join(t.TempDir(), "brain")
	dest := filepath.Join(t.TempDir(), "exported")
	if _, err := records.InitBrain(ctx, dir, "lockbrain", "Lock test.", "41.0.0"); err != nil {
		t.Fatal(err)
	}
	bfYAML := "version: 24\nname: lockbrain\ntimezone: UTC\nviews:\n  pub:\n    notes:\n      - concepts/welcome.md\nloops: {}\n"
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
	if _, err := records.ExportView(ctx, store, cfg, "41.0.0", records.ExportViewOptions{ViewName: "pub", Dest: dest}); err != nil {
		t.Fatalf("ExportView: %v", err)
	}
	if _, err := store.Root().Lstat(".bf/locks/view-pub.lock"); err != nil {
		t.Fatalf("expected .bf/locks/view-pub.lock: %v", err)
	}
	knownViews := map[string]bool{"pub": true}
	if orph := state.ListOrphans(store, nil, nil, knownViews); orph.Total() != 0 {
		t.Fatalf("active view lock flagged as orphan: %+v", orph)
	}
	// Legacy unlocked export-<hex>.lock from v41.0.x should be detected and pruned.
	legacyLock := ".bf/locks/export-0123456789abcdef.lock"
	if _, err := fsx.WriteAtomic(store.Root(), legacyLock, nil, fsx.FileModePrivate, true); err != nil {
		t.Fatal(err)
	}
	pruned, err := state.PruneOrphans(store, nil, nil, nil, false)
	if err != nil {
		t.Fatalf("PruneOrphans: %v", err)
	}
	if len(pruned.Locks) != 2 {
		t.Fatalf("expected both view-pub.lock and legacy export-*.lock pruned, got %+v", pruned.Locks)
	}
}

func TestInitBrainGitignoreCoversSingleLevelActionIO(t *testing.T) {
	t.Parallel()
	dir := filepath.Join(t.TempDir(), "brain")
	if _, err := records.InitBrain(t.Context(), dir, "ignbrain", "Ignore test.", "41.0.0"); err != nil {
		t.Fatal(err)
	}
	raw, err := os.ReadFile(filepath.Join(dir, ".gitignore"))
	if err != nil {
		t.Fatal(err)
	}
	s := string(raw)
	if !strings.Contains(s, "actions/*/**/inputs/") || !strings.Contains(s, "actions/*/**/outputs/") {
		t.Fatalf(".gitignore missing recursive action I/O patterns:\n%s", s)
	}
}
