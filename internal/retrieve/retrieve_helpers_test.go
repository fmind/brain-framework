package retrieve_test

import (
	"os"
	"path/filepath"
	"testing"

	"github.com/fmind/brain-framework/v45/internal/health"
	"github.com/fmind/brain-framework/v45/internal/index"
	"github.com/fmind/brain-framework/v45/internal/records"
	"github.com/fmind/brain-framework/v45/internal/retrieve"
)

func TestRetrieveCheckErrorsBrokenLinksAndExportGuards(t *testing.T) {
	t.Parallel()
	ctx := t.Context()
	store, cfg := setupTestBrain(t)

	if err := os.WriteFile(store.Abs("concepts/broken.md"), []byte("# Broken\n\n[Missing](nope.md) [BadAnc](pub.md#missing) [BadRec](issues:999)\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	_, _ = records.BuildNotes(ctx, store, cfg, "41.0.0", false, nil)
	if err := os.WriteFile(store.Abs("schemas/unused.json"), []byte(`{"type":"object"}`), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(store.Abs("memories/dup.jsonl"), []byte(`{"id":"1","ref":"dup:1","source":"dup","kind":"memory","title":"A"}`+"\n"+`{"id":"1","ref":"dup:1","source":"dup","kind":"memory","title":"B"}`+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(store.Abs("memories/issues.forgotten"), []byte("999\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	chk, err := health.Check(ctx, store, cfg, health.CheckOptions{Strict: true})
	if err != nil || chk.OK || chk.ErrorCount < 2 || chk.WarningCount < 1 {
		t.Fatalf("expected check errors+warnings: %+v err=%v", chk, err)
	}

	realDir := t.TempDir()
	symDest := filepath.Join(t.TempDir(), "link")
	if err := os.Symlink(realDir, symDest); err != nil {
		t.Fatal(err)
	}
	if _, err := records.ExportView(ctx, store, cfg, "41.0.0", records.ExportViewOptions{ViewName: "public", Dest: filepath.Join(symDest, "out")}); err == nil {
		t.Fatal("expected symlink destination refusal")
	}

	badOpts := retrieve.ReadOptions{Targets: []string{"a.md"}, Format: "text", Budget: 100}
	if err := retrieve.ValidateReadOptions(&badOpts); err == nil {
		t.Fatal("expected budget < 256 error")
	}
	batch, err := retrieve.ReadBatch(ctx, store, cfg, retrieve.ReadOptions{Targets: []string{"concepts/pub.md", "concepts/nonexistent.md"}})
	if err != nil || batch.OK || batch.Missing != 1 || batch.Found != 1 {
		t.Fatalf("ReadBatch partial: %+v err=%v", batch, err)
	}

	rdr := index.OpenReader(ctx, store)
	defer func() { _ = rdr.Close() }()
	if !rdr.HasNonFTSSource([]string{"inbox"}) {
		t.Fatal("expected inbox marked non-FTS")
	}
	sres, err := retrieve.Query(ctx, store, cfg, retrieve.QueryOptions{Query: "alpha", Scopes: []string{"inbox"}})
	if err != nil || sres.Engine != "scan" || sres.Total != 1 {
		t.Fatalf("scoped scan query: %+v err=%v", sres, err)
	}
}
