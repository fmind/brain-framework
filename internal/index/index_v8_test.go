package index_test

import (
	"database/sql"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/fmind/brain-framework/v44/internal/fsx"
	"github.com/fmind/brain-framework/v44/internal/index"
	"github.com/fmind/brain-framework/v44/internal/model"
)

func TestIndexV8SchemaAndLegacyV7Rebuild(t *testing.T) {
	t.Parallel()
	ctx := t.Context()
	dir := t.TempDir()
	for _, sub := range []string{"memories", ".bf/cache", "concepts"} {
		if err := os.MkdirAll(filepath.Join(dir, sub), 0o700); err != nil {
			t.Fatal(err)
		}
	}
	// Seed a legacy v7 database to verify automatic rebuild to v8.
	dbPath := filepath.Join(dir, ".bf/cache/index.sqlite3")
	u := url.URL{Scheme: "file", Path: filepath.ToSlash(dbPath)}
	db, err := sql.Open("sqlite", u.String())
	if err != nil {
		t.Fatal(err)
	}
	if _, err := db.ExecContext(ctx, "CREATE TABLE old_tbl (k TEXT PRIMARY KEY); PRAGMA user_version = 7;"); err != nil {
		t.Fatal(err)
	}
	_ = db.Close()
	if err := os.Chmod(dbPath, 0o600); err != nil {
		t.Fatal(err)
	}

	noteLine := `{"id":"welcome","ref":"concepts/welcome.md","source":"concepts","kind":"note","title":"Welcome","status":"stable","created":"2026-12-01","updated":"2026-12-01","aliases":["intro:welcome"],"tags":["alpha"],"text":"Hello world","links":[{"to":"src:1","kind":"record"}]}` + "\n"
	if err := os.WriteFile(filepath.Join(dir, "memories/_notes.jsonl"), []byte(noteLine), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "concepts/welcome.md"), []byte("---\ntitle: Welcome\n---\n\n# Welcome\n\n## Intro {#intro}\n\nHello world.\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	store, err := fsx.OpenStore(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = store.Close() }()

	if err := index.SyncAll(ctx, store, "v8demo", "sig-v8", nil, nil, false); err != nil {
		t.Fatalf("SyncAll v8 rebuild from v7: %v", err)
	}
	ro, err := index.OpenReadOnly(ctx, store)
	if err != nil {
		t.Fatalf("OpenReadOnly v8: %v", err)
	}
	defer func() { _ = ro.Close() }()
	var uv int
	if err := ro.QueryRowContext(ctx, "PRAGMA user_version").Scan(&uv); err != nil || uv != 8 || model.IndexSchemaVersion != 8 {
		t.Fatalf("expected user_version=8, got %d err=%v", uv, err)
	}
	var tagsDDL, aliasesDDL, kindIdxDDL string
	if err := ro.QueryRowContext(ctx, "SELECT sql FROM sqlite_master WHERE type='table' AND name='tags'").Scan(&tagsDDL); err != nil {
		t.Fatal(err)
	}
	if err := ro.QueryRowContext(ctx, "SELECT sql FROM sqlite_master WHERE type='table' AND name='aliases'").Scan(&aliasesDDL); err != nil {
		t.Fatal(err)
	}
	if err := ro.QueryRowContext(ctx, "SELECT sql FROM sqlite_master WHERE type='index' AND name='idx_records_kind'").Scan(&kindIdxDDL); err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(tagsDDL, "WITHOUT ROWID") || !strings.Contains(aliasesDDL, "WITHOUT ROWID") || !strings.Contains(kindIdxDDL, "WHERE kind = 'note'") {
		t.Fatalf("unexpected v8 DDL: tags=%q aliases=%q kindIdx=%q", tagsDDL, aliasesDDL, kindIdxDDL)
	}

	rdr := index.OpenReader(ctx, store)
	defer func() { _ = rdr.Close() }()
	if ref, _, ok, err := rdr.FindByAlias(ctx, []string{"intro:welcome"}); err != nil || !ok || ref != "concepts/welcome.md" {
		t.Fatalf("FindByAlias got (%q, %v, %v)", ref, ok, err)
	}
	aliases, err := rdr.AliasesByRef(ctx, "concepts/welcome.md")
	if err != nil || len(aliases) != 1 || aliases[0] != "intro:welcome" {
		t.Fatalf("AliasesByRef got (%v, %v)", aliases, err)
	}

	// Unknown record kind in SQLite must fail closed under ViewScope.
	rw, err := sql.Open("sqlite", u.String())
	if err != nil {
		t.Fatal(err)
	}
	res, err := rw.ExecContext(ctx, "INSERT INTO records(ref, source, kind, file_offset, byte_len) VALUES ('concepts/evil.md', 'concepts', 'weird', 0, 0)")
	if err != nil {
		_ = rw.Close()
		t.Fatal(err)
	}
	evilID, err := res.LastInsertId()
	if err != nil {
		_ = rw.Close()
		t.Fatal(err)
	}
	if _, err := rw.ExecContext(ctx, "INSERT INTO links(src_id, to_ref, kind) VALUES (?, 'concepts/welcome.md', 'note')", evilID); err != nil {
		_ = rw.Close()
		t.Fatal(err)
	}
	_ = rw.Close()
	viewRdr := index.OpenReader(ctx, store)
	defer func() { _ = viewRdr.Close() }()
	rev, err := viewRdr.LoadReviewForNotes(ctx, []string{"concepts/welcome.md"}, &index.ViewScope{NotePrefixes: []string{"concepts"}}, nil)
	if err != nil {
		t.Fatalf("LoadReviewForNotes under view: %v", err)
	}
	for _, edge := range rev.IncomingByTo["concepts/welcome.md"] {
		if edge.SrcRef == "concepts/evil.md" {
			t.Fatalf("unknown kind record leaked through review view filter: %+v", edge)
		}
	}
}
