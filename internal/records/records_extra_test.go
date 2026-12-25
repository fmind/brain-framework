package records_test

import (
	"context"
	"os"
	"path/filepath"
	"testing"

	"github.com/fmind/brain-framework/v41/internal/config"
	"github.com/fmind/brain-framework/v41/internal/fsx"
	"github.com/fmind/brain-framework/v41/internal/records"
)

func TestRecordsParseBatchDryRunAndUnbuilt(t *testing.T) {
	t.Parallel()
	ctx := context.Background()
	dir := filepath.Join(t.TempDir(), "brain")
	if _, err := records.InitBrain(ctx, dir, "recex", "Records extra.", "41.0.0"); err != nil {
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

	// Array, envelope with incomplete, and empty payloads.
	if b, err := records.ParseBatch([]byte(`[{"id":"1","title":"A"}]`)); err != nil || len(b.Items) != 1 {
		t.Fatalf("array batch: %+v err=%v", b, err)
	}
	if b, err := records.ParseBatch([]byte(`{"records":[{"id":"1","title":"A"}],"incomplete":true}`)); err != nil || !b.Incomplete || len(b.Items) != 1 {
		t.Fatalf("envelope batch: %+v err=%v", b, err)
	}
	if b, err := records.ParseBatch([]byte("   ")); err != nil || len(b.Items) != 0 {
		t.Fatalf("empty batch: %+v err=%v", b, err)
	}

	// Build dry-run + UnbuiltNoteRefs detection.
	if err := os.WriteFile(store.Abs("concepts/new.md"), []byte("# New\n\nBody.\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	unbuilt, err := records.UnbuiltNoteRefs(store)
	if err != nil || len(unbuilt) != 1 || unbuilt[0] != "concepts/new.md" {
		t.Fatalf("UnbuiltNoteRefs: %v err=%v", unbuilt, err)
	}
	dry, err := records.BuildNotes(ctx, store, cfg, "41.0.0", true, nil)
	if err != nil || !dry.OK || !dry.DryRun || dry.Built != 1 {
		t.Fatalf("BuildNotes dry-run: %+v err=%v", dry, err)
	}
	// Reserved source name and bad mode rejected.
	if _, err := records.Ingest(ctx, store, cfg, []byte(`{"id":"1"}`), records.IngestOptions{Source: "notes", Mode: "upsert"}); err == nil {
		t.Fatal("expected reserved source error")
	}
	if _, err := records.Ingest(ctx, store, cfg, []byte(`{"id":"1"}`), records.IngestOptions{Source: "items", Mode: "bad"}); err == nil {
		t.Fatal("expected bad mode error")
	}
}
