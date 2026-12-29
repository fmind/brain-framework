package records_test

import (
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/fmind/brain-framework/v45/internal/config"
	"github.com/fmind/brain-framework/v45/internal/fsx"
	"github.com/fmind/brain-framework/v45/internal/model"
	"github.com/fmind/brain-framework/v45/internal/records"
)

func TestIngestForgottenSnapshotGuardAndIncomplete(t *testing.T) {
	t.Parallel()
	ctx := t.Context()
	dir := filepath.Join(t.TempDir(), "brain")
	if _, err := records.InitBrain(ctx, dir, "rec-test", "", "41.0.0"); err != nil {
		t.Fatal(err)
	}
	store, err := fsx.OpenStore(dir)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = store.Close() })
	cfg, err := config.Load(store)
	if err != nil {
		t.Fatal(err)
	}
	sig := records.BuildSignature(store, cfg, "41.0.0")

	lines := make([]string, 0, 12)
	for i := range 12 {
		lines = append(lines, fmt.Sprintf(`{"id":"%d","title":"Item %d","created":"2026-10-01T00:00:00Z"}`, i, i))
	}
	res, err := records.Ingest(ctx, store, cfg, []byte(strings.Join(lines, "\n")), records.IngestOptions{
		Source:   "items",
		Mode:     "upsert",
		BuildSig: sig,
	})
	if err != nil || res.Added != 12 {
		t.Fatalf("initial ingest: %+v err=%v", res, err)
	}

	// Snapshot dropping >50% of >=10 records must fail closed without --allow-removal.
	if _, err := records.Ingest(ctx, store, cfg, []byte(`{"id":"0","title":"Item 0"}`), records.IngestOptions{
		Source:   "items",
		Mode:     "snapshot",
		BuildSig: sig,
	}); err == nil {
		t.Fatal("expected removal_guard error")
	}
	// Incomplete trailer holds existing items even in snapshot mode.
	incRes, err := records.Ingest(ctx, store, cfg, []byte("{\"id\":\"0\",\"title\":\"Item 0\"}\n{\"incomplete\":{\"missed\":3}}\n"), records.IngestOptions{
		Source:   "items",
		Mode:     "snapshot",
		BuildSig: sig,
	})
	if err != nil || !incRes.Incomplete || incRes.Missed != 3 || incRes.Removed != 0 {
		t.Fatalf("incomplete snapshot: %+v err=%v", incRes, err)
	}
	// Explicit null incomplete must fail closed.
	if _, err := records.ParseBatch([]byte(`{"incomplete":null}`)); err == nil {
		t.Fatal("expected null incomplete rejection")
	}

	// Forgotten record must be pruned even on additive upsert (fixes v40 pure-append bug!).
	if _, err := fsx.WriteAtomic(store.Root(), "memories/items.forgotten", []byte("# comment\nitems:2\n"), fsx.FileModePrivate, true); err != nil {
		t.Fatal(err)
	}
	fRes, err := records.Ingest(ctx, store, cfg, []byte(`{"id":"99","title":"Item 99"}`), records.IngestOptions{
		Source:   "items",
		Mode:     "upsert",
		BuildSig: sig,
	})
	if err != nil || fRes.Added != 1 || fRes.Forgotten != 1 {
		t.Fatalf("forgotten upsert: %+v err=%v", fRes, err)
	}
	memData, err := fsx.ReadRegular(store.Root(), "memories/items.jsonl", 1<<20, true)
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(memData), `"id":"2"`) || !strings.Contains(string(memData), `"id":"99"`) {
		t.Fatalf("forgotten record not pruned:\n%s", memData)
	}
	// Reserved schemas/record.json must fail closed.
	if err := os.WriteFile(filepath.Join(dir, "schemas/record.json"), []byte(`{"type":"object"}`), 0o644); err != nil {
		t.Fatal(err)
	}
	if _, _, err := records.LoadOptionalSourceSchema(store, "record"); err == nil {
		t.Fatal("expected reserved record schema rejection")
	}
}

func TestBuildNotesPreservesBrokenNote(t *testing.T) {
	t.Parallel()
	ctx := t.Context()
	dir := filepath.Join(t.TempDir(), "brain")
	if _, err := records.InitBrain(ctx, dir, "bld", "", "41.0.0"); err != nil {
		t.Fatal(err)
	}
	store, err := fsx.OpenStore(dir)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = store.Close() })
	cfg, err := config.Load(store)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := fsx.WriteAtomic(store.Root(), "concepts/good.md", []byte("---\ntype: concept\nstatus: stable\n---\n# Good\n"), fsx.FileModeDefault, false); err != nil {
		t.Fatal(err)
	}
	res1, err := records.BuildNotes(ctx, store, cfg, "41.0.0", false, nil)
	if err != nil || !res1.OK || res1.Built != 1 {
		t.Fatalf("build1: %+v err=%v", res1, err)
	}
	// Break frontmatter; prior entry must be preserved while reporting ok=false.
	if _, err := fsx.WriteAtomic(store.Root(), "concepts/good.md", []byte("---\nkind: note\n---\n# Broken\n"), fsx.FileModeDefault, false); err != nil {
		t.Fatal(err)
	}
	res2, err := records.BuildNotes(ctx, store, cfg, "41.0.0", false, nil)
	if err != nil || res2.OK || res2.Total < 2 {
		t.Fatalf("build2: %+v err=%v", res2, err)
	}
	unbuilt, err := records.UnbuiltNoteRefs(store)
	if err != nil || len(unbuilt) != 1 || unbuilt[0] != "concepts/good.md" {
		t.Fatalf("UnbuiltNoteRefs = %v err=%v", unbuilt, err)
	}
}

func TestIngestMultilineInvalidEnvelopePreservesSemanticError(t *testing.T) {
	t.Parallel()
	ctx := t.Context()
	dir := filepath.Join(t.TempDir(), "brain")
	if _, err := records.InitBrain(ctx, dir, "env-err", "", "44.0.0"); err != nil {
		t.Fatal(err)
	}
	store, err := fsx.OpenStore(dir)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = store.Close() })
	cfg, err := config.Load(store)
	if err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct {
		name     string
		payload  string
		wantCode string
	}{
		{"bad-records", "{\n  \"records\": \"bad\"\n}\n", "invalid_batch"},
		{"null-incomplete", "{\n  \"incomplete\": null\n}\n", "invalid_incomplete"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			_, err := records.Ingest(ctx, store, cfg, []byte(tc.payload), records.IngestOptions{
				Source: "feed",
				Mode:   "upsert",
			})
			if err == nil {
				t.Fatalf("%s: expected error", tc.name)
			}
			if gotCode, _ := model.ErrorCodeOf(err); gotCode != tc.wantCode {
				t.Fatalf("%s: error_code = %q (err=%v), want %q", tc.name, gotCode, err, tc.wantCode)
			}
		})
	}
}
