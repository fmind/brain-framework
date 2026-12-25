package records_test

import (
	"encoding/json/v2"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/fmind/brain-framework/v41/internal/config"
	"github.com/fmind/brain-framework/v41/internal/fsx"
	"github.com/fmind/brain-framework/v41/internal/index"
	"github.com/fmind/brain-framework/v41/internal/records"
)

func TestRecordsPureAppendLinksAndSchemaList(t *testing.T) {
	t.Parallel()
	ctx := t.Context()
	dir := filepath.Join(t.TempDir(), "brain")
	if _, err := records.InitBrain(ctx, dir, "reca", "Records append.", "41.0.0"); err != nil {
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
	sig := records.BuildSignature(store, cfg, "41.0.0")
	emitted := 0
	emit := func(_, _ string, _ map[string]any) error { emitted++; return nil }

	// Seed with links and tags.
	first := `{"id":"1","title":"One","tags":["a"],"links":["concepts/welcome.md",{"to":"https://example.org","kind":"url"}],"created":"2026-01-01","updated":"2026-01-02"}` + "\n"
	res, err := records.Ingest(ctx, store, cfg, []byte(first), records.IngestOptions{Source: "items", Mode: "upsert", BuildSig: sig, EmitEvent: emit})
	if err != nil || res.Added != 1 || res.Total != 1 || emitted != 1 {
		t.Fatalf("first ingest: %+v emitted=%d err=%v", res, emitted, err)
	}
	// Pure append fast path with exact Total calculation (prev + len(keys)).
	second := `{"id":"2","title":"Two","created":"2026-01-03"}` + "\n"
	res2, err := records.Ingest(ctx, store, cfg, []byte(second), records.IngestOptions{Source: "items", Mode: "upsert", BuildSig: sig, EmitEvent: emit})
	if err != nil || res2.Added != 1 || res2.Total != 2 || emitted != 2 {
		t.Fatalf("pure append ingest: %+v emitted=%d err=%v", res2, emitted, err)
	}
	// Multiline pretty JSON single-object and envelope ingest.
	prettyObj := "{\n  \"id\": \"pretty-1\",\n  \"title\": \"Pretty One\",\n  \"links\": [{\"to\": \"concepts/welcome.md#conventions\", \"rel\": \"supports\"}]\n}"
	resPretty, err := records.Ingest(ctx, store, cfg, []byte(prettyObj), records.IngestOptions{Source: "items", Mode: "upsert", BuildSig: sig})
	if err != nil || resPretty.Added != 1 {
		t.Fatalf("pretty object ingest: %+v err=%v", resPretty, err)
	}
	// Verify auto-inferred kind and rel -> meta.rel persisted in JSONL.
	rawItems, err := fsx.ReadRegular(store.Root(), "memories/items.jsonl", 1<<20, true)
	if err != nil || !strings.Contains(string(rawItems), `"kind":"note"`) || !strings.Contains(string(rawItems), `"rel":"supports"`) {
		t.Fatalf("link normalization failed: %s err=%v", rawItems, err)
	}
	prettyEnv := "{\n  \"records\": [{\"id\": \"pretty-2\", \"title\": \"Pretty Two\"}],\n  \"incomplete\": true\n}"
	resEnv, err := records.Ingest(ctx, store, cfg, []byte(prettyEnv), records.IngestOptions{Source: "items", Mode: "upsert", BuildSig: sig})
	if err != nil || resEnv.Added != 1 || !resEnv.Incomplete {
		t.Fatalf("pretty envelope ingest: %+v err=%v", resEnv, err)
	}
	// Missing trailing newline on existing file with unchanged record in-batch must NOT corrupt JSONL.
	noNL := `{"id":"u1","title":"NoNL","kind":"memory","source":"nonl","ref":"nonl:u1"}`
	if _, err := fsx.WriteAtomic(store.Root(), "memories/nonl.jsonl", []byte(noNL), fsx.FileModePrivate, true); err != nil {
		t.Fatal(err)
	}
	resNoNL, err := records.Ingest(ctx, store, cfg, []byte(`{"id":"u1","title":"NoNL"}`+"\n"+`{"id":"u2","title":"Added"}`+"\n"), records.IngestOptions{Source: "nonl", Mode: "upsert", BuildSig: sig})
	if err != nil || resNoNL.Added != 1 {
		t.Fatalf("nonl ingest: %+v err=%v", resNoNL, err)
	}
	nonlData, err := fsx.ReadRegular(store.Root(), "memories/nonl.jsonl", 1<<20, true)
	if err != nil || strings.Count(string(nonlData), "\n") != 2 {
		t.Fatalf("nonl JSONL corrupted (missing newline between records): %q err=%v", nonlData, err)
	}
	// InitBrain refuses non-empty dir.
	if _, err := records.InitBrain(ctx, dir, "dup", "x", "41.0.0"); err == nil {
		t.Fatal("expected InitBrain refusal on non-empty dir")
	}
	// Corrupt note triggers failed mtime backdating.
	if err := os.WriteFile(store.Abs("concepts/bad.md"), []byte("---\nref: nope\n---\n# Bad\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if bres, err := records.BuildNotes(ctx, store, cfg, "41.0.0", false, emit); err != nil || bres.OK {
		t.Fatalf("expected failed BuildNotes: %+v err=%v", bres, err)
	}
}

func TestRecordsJSONLIncompleteAndLargeAppendFallback(t *testing.T) {
	t.Parallel()
	ctx := t.Context()
	dir := filepath.Join(t.TempDir(), "brain")
	if _, err := records.InitBrain(ctx, dir, "reclarge", "Large batch.", "41.0.0"); err != nil {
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
	sig := records.BuildSignature(store, cfg, "41.0.0")
	// Seed 1 record first so the next 520-record ingest hits tryPureAppend (> maxDeltaRecordsInMem).
	seed := `{"id":"0","title":"Seed","created":"2026-01-01T00:00:00Z"}` + "\n"
	if res, err := records.Ingest(ctx, store, cfg, []byte(seed), records.IngestOptions{Source: "bulk", Mode: "upsert", BuildSig: sig}); err != nil || res.Added != 1 {
		t.Fatalf("seed: %+v err=%v", res, err)
	}
	var b strings.Builder
	for i := 1; i <= 520; i++ {
		fmt.Fprintf(&b, `{"id":"%d","title":"Item %d","created":"2026-01-02T00:00:00Z"}`+"\n", i, i)
	}
	b.WriteString(`{"incomplete":{"missed":2}}` + "\n")
	res, err := records.Ingest(ctx, store, cfg, []byte(b.String()), records.IngestOptions{Source: "bulk", Mode: "upsert", BuildSig: sig})
	if err != nil || res.Added != 520 || res.Total != 521 || !res.Incomplete || res.Missed != 2 {
		t.Fatalf("large jsonl append: %+v err=%v", res, err)
	}
	// Update 520 records in place to exercise streamingRewrite recordDeltaUpsert cap fallback.
	var upd strings.Builder
	for i := 1; i <= 520; i++ {
		fmt.Fprintf(&upd, `{"id":"%d","title":"Updated %d","created":"2026-01-02T00:00:00Z"}`+"\n", i, i)
	}
	res2, err := records.Ingest(ctx, store, cfg, []byte(upd.String()), records.IngestOptions{Source: "bulk", Mode: "upsert", BuildSig: sig})
	if err != nil || res2.Updated != 520 || res2.Total != 521 {
		t.Fatalf("large jsonl rewrite: %+v err=%v", res2, err)
	}

	// Verify SQLite index stays fresh and searchable after both pure-append and large rewrite.
	rdr := index.OpenReader(ctx, store)
	defer func() { _ = rdr.Close() }()
	if fresh, ferr := rdr.IsFresh(cfg.SearchExcl, []string{"bulk"}); ferr != nil || !fresh {
		t.Fatalf("index stale after large rewrite: fresh=%v err=%v", fresh, ferr)
	}
	clauses, err := index.ParseQueryClauses("Updated 520")
	if err != nil {
		t.Fatal(err)
	}
	hits, total, err := rdr.Search(ctx, index.SearchFilter{Clauses: clauses, Sources: []string{"bulk"}, Limit: 5})
	if err != nil || total != 1 || len(hits) != 1 || hits[0].Record.Ref != "bulk:520" {
		t.Fatalf("expected bulk:520 searchable after large rewrite: total=%d hits=%+v err=%v", total, hits, err)
	}
}

func TestRecordsUnbuiltDeletedNoteAndUnsafeLink(t *testing.T) {
	t.Parallel()
	ctx := t.Context()
	dir := filepath.Join(t.TempDir(), "brain")
	if _, err := records.InitBrain(ctx, dir, "recdel", "Deleted note check.", "41.0.0"); err != nil {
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
	// Create & build a note, then delete the file without rebuilding.
	if err := os.WriteFile(store.Abs("concepts/temp.md"), []byte("# Temp\n\nTemporary.\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if _, err := records.BuildNotes(ctx, store, cfg, "41.0.0", false, nil); err != nil {
		t.Fatal(err)
	}
	if err := os.Remove(store.Abs("concepts/temp.md")); err != nil {
		t.Fatal(err)
	}
	unbuilt, err := records.UnbuiltNoteRefs(store)
	if err != nil {
		t.Fatal(err)
	}
	found := false
	for _, ref := range unbuilt {
		if ref == "concepts/temp.md" {
			found = true
		}
	}
	if !found {
		t.Fatalf("UnbuiltNoteRefs did not detect deleted note: %v", unbuilt)
	}

	// Reject javascript: URL in object link.
	badLink := `{"id":"bad1","title":"XSS","links":[{"to":"javascript:alert(1)","kind":"url"}],"created":"2026-01-01"}` + "\n"
	sig := records.BuildSignature(store, cfg, "41.0.0")
	if _, err := records.Ingest(ctx, store, cfg, []byte(badLink), records.IngestOptions{Source: "links", Mode: "upsert", BuildSig: sig}); err == nil {
		t.Fatal("expected javascript: object link rejection")
	}
}

func TestIngestDropsEmptyOptionalFieldsAndRejectsInvalidTypes(t *testing.T) {
	t.Parallel()
	ctx := t.Context()
	dir := filepath.Join(t.TempDir(), "brain")
	if _, err := records.InitBrain(ctx, dir, "emptyf", "Empty optional fields.", "41.0.1"); err != nil {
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
	sig := records.BuildSignature(store, cfg, "41.0.1")

	raw := `{"id":"e1","title":"Empty opt","url":"","created":"","updated":"","stale_after":null,"text":null,"links":null}` + "\n"
	res, err := records.Ingest(ctx, store, cfg, []byte(raw), records.IngestOptions{Source: "opt", Mode: "upsert", BuildSig: sig})
	if err != nil || res.Added != 1 {
		t.Fatalf("expected empty optional fields to ingest cleanly: res=%+v err=%v", res, err)
	}
	data, err := os.ReadFile(store.Abs("memories/opt.jsonl"))
	if err != nil {
		t.Fatal(err)
	}
	var stored map[string]any
	if err := json.Unmarshal([]byte(strings.TrimSpace(string(data))), &stored); err != nil {
		t.Fatal(err)
	}
	for _, omitted := range []string{"url", "created", "updated", "stale_after", "links"} {
		if _, exists := stored[omitted]; exists {
			t.Fatalf("expected %q to be omitted from stored JSONL, got %v", omitted, stored[omitted])
		}
	}
	if txt, ok := stored["text"].(string); !ok || txt != "" {
		t.Fatalf("expected text to be empty string, got %#v", stored["text"])
	}

	for _, bad := range []string{
		`{"id":"b1","title":"Bad url type","url":123}`,
		`{"id":"b2","title":"Bad url scheme","url":"javascript:alert(1)"}`,
		`{"id":"b3","title":"Bad created type","created":123}`,
	} {
		if _, err := records.Ingest(ctx, store, cfg, []byte(bad+"\n"), records.IngestOptions{Source: "bad", Mode: "upsert", BuildSig: sig}); err == nil {
			t.Fatalf("expected rejection for %s", bad)
		}
	}
}
