package index_test

import (
	"context"
	"database/sql"
	"os"
	"path/filepath"
	"testing"

	_ "modernc.org/sqlite"

	"github.com/fmind/brain-framework/v41/internal/config"
	"github.com/fmind/brain-framework/v41/internal/fsx"
	"github.com/fmind/brain-framework/v41/internal/index"
	"github.com/fmind/brain-framework/v41/internal/records"
)

func TestIndexHelpersDeltaFreshAndQueries(t *testing.T) {
	t.Parallel()
	ctx := context.Background()
	dir := filepath.Join(t.TempDir(), "brain")
	if _, err := records.InitBrain(ctx, dir, "idxex", "Index extra.", "41.0.0"); err != nil {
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
	if err := os.WriteFile(store.Abs("concepts/a.md"), []byte("---\naliases: [alias-a]\n---\n\n# Alpha\n\nBody text.\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	sig := records.BuildSignature(store, cfg, "41.0.0")
	if _, err := records.Ingest(ctx, store, cfg, []byte(`{"id":"1","title":"Item 1","text":"prefixmatch hello world"}`), records.IngestOptions{Source: "items", Mode: "upsert", BuildSig: sig}); err != nil {
		t.Fatal(err)
	}
	if _, err := records.BuildNotes(ctx, store, cfg, "41.0.0", false, nil); err != nil {
		t.Fatal(err)
	}

	rdr := index.OpenReader(ctx, store)
	defer func() { _ = rdr.Close() }()
	fresh, err := rdr.IsFresh(cfg.SearchExcl, nil)
	if err != nil || !fresh {
		t.Fatalf("expected fresh index: %v %v", fresh, err)
	}
	if fresh, _ := rdr.IsFresh(cfg.SearchExcl, []string{"items"}); !fresh {
		t.Fatal("expected scoped freshness")
	}
	if ref, _, ok, err := rdr.FindByAlias(ctx, []string{"alias-a"}); err != nil || !ok || ref != "concepts/a.md" {
		t.Fatalf("FindByAlias: %q %v %v", ref, ok, err)
	}
	if aliases, err := rdr.AliasesByRef(ctx, "concepts/a.md"); err != nil || len(aliases) == 0 {
		t.Fatalf("AliasesByRef: %v %v", aliases, err)
	}
	if exists, err := rdr.RefsExist(ctx, []string{"items:1", "items:missing"}); err != nil || !exists["items:1"] || exists["items:missing"] {
		t.Fatalf("RefsExist: %+v %v", exists, err)
	}
	if rec, _, ok, err := rdr.LookupRef(ctx, "items:1"); err != nil || !ok || rec.Title != "Item 1" {
		t.Fatalf("LookupRef: %+v %v %v", rec, ok, err)
	}
	clauses, err := index.ParseQueryClauses(`"hello world" prefix*`)
	if err != nil || len(clauses) != 2 {
		t.Fatalf("ParseQueryClauses: %+v %v", clauses, err)
	}
	hits, total, err := rdr.Search(ctx, index.SearchFilter{Clauses: clauses, Limit: 10})
	if err != nil || total != 1 || len(hits) != 1 {
		t.Fatalf("Search phrase+prefix: total=%d len=%d err=%v", total, len(hits), err)
	}
	if _, err := index.ParseQueryClauses(string(make([]byte, 1025))); err == nil {
		t.Fatal("expected oversized query rejection")
	}
}

func TestIndexUnclosedQuoteAndLikeWildcardEscaping(t *testing.T) {
	t.Parallel()
	ctx := context.Background()
	clauses, err := index.ParseQueryClauses(`"unterminated`)
	if err != nil {
		t.Fatalf("ParseQueryClauses unclosed quote: %v", err)
	}
	if len(clauses) == 0 {
		t.Fatalf("expected non-empty clause slice for unclosed quote")
	}

	dir := filepath.Join(t.TempDir(), "brain")
	if _, err := records.InitBrain(ctx, dir, "idxlike", "Like escaping.", "41.0.0"); err != nil {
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
	if err := os.WriteFile(store.Abs("concepts/a_b.md"), []byte("# Underscore\n\nneedleword\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(store.Abs("concepts/axb.md"), []byte("# Wildcard\n\nneedleword\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(store.Abs("concepts/p%q.md"), []byte("# Percent\n\nneedleword\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if _, err := records.BuildNotes(ctx, store, cfg, "41.0.0", false, nil); err != nil {
		t.Fatal(err)
	}
	rdr := index.OpenReader(ctx, store)
	defer func() { _ = rdr.Close() }()
	qClauses, err := index.ParseQueryClauses("needleword")
	if err != nil {
		t.Fatal(err)
	}
	hits, total, err := rdr.Search(ctx, index.SearchFilter{Clauses: qClauses, NotePrefixes: []string{"concepts/a_b.md"}, Limit: 10})
	if err != nil || total != 1 || len(hits) != 1 || hits[0].Record.Ref != "concepts/a_b.md" {
		t.Fatalf("underscore LIKE prefix leaked: total=%d hits=%+v err=%v", total, hits, err)
	}
	hitsPct, totalPct, err := rdr.Search(ctx, index.SearchFilter{Clauses: qClauses, NotePrefixes: []string{"concepts/p%q.md"}, Limit: 10})
	if err != nil || totalPct != 1 || len(hitsPct) != 1 || hitsPct[0].Record.Ref != "concepts/p%q.md" {
		t.Fatalf("percent LIKE prefix leaked: total=%d hits=%+v err=%v", totalPct, hitsPct, err)
	}
}

func TestIndexSyncAllRecoversLegacySchemaV5(t *testing.T) {
	t.Parallel()
	ctx := context.Background()
	dir := filepath.Join(t.TempDir(), "brain")
	if _, err := records.InitBrain(ctx, dir, "idxv5", "Legacy cache upgrade.", "41.0.0"); err != nil {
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

	// Replace cache with a valid v5 SQLite DB containing a legacy table (missing sections_fts).
	cacheAbs := store.Abs(index.CacheRel)
	if err := os.Remove(cacheAbs); err != nil {
		t.Fatal(err)
	}
	legacyDB, err := sql.Open("sqlite", "file:"+filepath.ToSlash(cacheAbs))
	if err != nil {
		t.Fatal(err)
	}
	if _, err := legacyDB.ExecContext(ctx, "CREATE TABLE legacy_meta (k TEXT PRIMARY KEY, v TEXT); PRAGMA user_version = 5;"); err != nil {
		_ = legacyDB.Close()
		t.Fatal(err)
	}
	if err := legacyDB.Close(); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(cacheAbs, 0o600); err != nil {
		t.Fatal(err)
	}

	sig := records.BuildSignature(store, cfg, "41.0.0")
	if err := index.SyncAll(ctx, store, cfg.Name, sig, cfg.SearchExcl, nil, false); err != nil {
		t.Fatalf("SyncAll failed to recreate legacy v5 cache: %v", err)
	}
	rdr := index.OpenReader(ctx, store)
	defer func() { _ = rdr.Close() }()
	if !rdr.Available() {
		t.Fatalf("expected recreated cache available, got warning=%q", rdr.Warning())
	}
	if fresh, ferr := rdr.IsFresh(cfg.SearchExcl, nil); ferr != nil || !fresh {
		t.Fatalf("expected recreated cache fresh: fresh=%v err=%v", fresh, ferr)
	}
}

func TestIndexCaseSensitiveViewScopeAndStrictShadowDDL(t *testing.T) {
	t.Parallel()
	ctx := context.Background()
	dir := filepath.Join(t.TempDir(), "brain")
	if _, err := records.InitBrain(ctx, dir, "idxsec", "Security checks.", "41.0.0"); err != nil {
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
	notesJSONL := `{"id":"concepts/team/pub.md","ref":"concepts/team/pub.md","source":"_notes","kind":"note","title":"Pub","text":"casechecktoken"}` + "\n" +
		`{"id":"concepts/Team/priv.md","ref":"concepts/Team/priv.md","source":"_notes","kind":"note","title":"Priv","text":"casechecktoken"}` + "\n"
	if _, err := fsx.WriteAtomic(store.Root(), "memories/_notes.jsonl", []byte(notesJSONL), fsx.FileModePrivate, true); err != nil {
		t.Fatal(err)
	}
	if err := index.SyncAll(ctx, store, cfg.Name, records.BuildSignature(store, cfg, "41.0.0"), cfg.SearchExcl, nil, false); err != nil {
		t.Fatal(err)
	}
	rdr := index.OpenReader(ctx, store)
	qClauses, err := index.ParseQueryClauses("casechecktoken")
	if err != nil {
		_ = rdr.Close()
		t.Fatal(err)
	}
	hits, total, err := rdr.Search(ctx, index.SearchFilter{Clauses: qClauses, NotePrefixes: []string{"concepts/team"}, Limit: 10})
	_ = rdr.Close()
	if err != nil || total != 1 || len(hits) != 1 || hits[0].Record.Ref != "concepts/team/pub.md" {
		t.Fatalf("case-sensitive scope leaked sibling dir: total=%d hits=%+v err=%v", total, hits, err)
	}

	// Tamper with an FTS5 shadow table DDL and verify OpenReadOnly rejects it.
	cacheAbs := store.Abs(index.CacheRel)
	db, err := sql.Open("sqlite", "file:"+filepath.ToSlash(cacheAbs))
	if err != nil {
		t.Fatal(err)
	}
	if _, err := db.ExecContext(ctx, "PRAGMA writable_schema = ON; UPDATE sqlite_master SET sql = 'CREATE TABLE fts_data(id INTEGER PRIMARY KEY, block BLOB, extra TEXT)' WHERE name = 'fts_data'; PRAGMA writable_schema = OFF;"); err != nil {
		_ = db.Close()
		t.Fatal(err)
	}
	_ = db.Close()
	if _, err := index.OpenReadOnly(ctx, store); err == nil {
		t.Fatal("expected OpenReadOnly to reject tampered FTS5 shadow table DDL")
	}
}
