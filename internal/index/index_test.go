package index_test

import (
	"database/sql"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"

	_ "modernc.org/sqlite"

	"github.com/fmind/brain-framework/v43/internal/config"
	"github.com/fmind/brain-framework/v43/internal/fsx"
	"github.com/fmind/brain-framework/v43/internal/index"
	"github.com/fmind/brain-framework/v43/internal/records"
)

func TestSQLiteParitySecurityAndFeatures(t *testing.T) {
	t.Parallel()
	ctx := t.Context()
	dir := filepath.Join(t.TempDir(), "brain")
	if _, err := records.InitBrain(ctx, dir, "parity", "Parity test brain.", "41.0.0"); err != nil {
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

	noteMD := `---
type: concept
status: stable
tags: [securite, arch]
---

# Politique

Intro.

## Décision sécurité {#sec-decision}

Médéric approuve la décision sécurité pour [item](issues:1).

- [ ] Verify index {: due=2026-12-31}
`
	if _, err := fsx.WriteAtomic(store.Root(), "concepts/policy.md", []byte(noteMD), fsx.FileModeDefault, false); err != nil {
		t.Fatal(err)
	}
	memPayload := `{"id":"1","title":"Security note","text":"Mederic decision securite log entry.","tags":["ops"],"created":"2026-10-01T00:00:00Z"}`
	if _, err := records.Ingest(ctx, store, cfg, []byte(memPayload), records.IngestOptions{
		Source:   "issues",
		Mode:     "upsert",
		BuildSig: records.BuildSignature(store, cfg, "41.0.0"),
	}); err != nil {
		t.Fatal(err)
	}
	bres, err := records.BuildNotes(ctx, store, cfg, "41.0.0", false, nil)
	if err != nil {
		t.Fatal(err)
	}
	if !bres.OK || len(bres.Problems) > 0 || bres.IndexWarning != "" {
		t.Fatalf("BuildNotes not ok: %+v", bres)
	}

	dbBytes, err := os.ReadFile(store.Abs(index.CacheRel))
	if err != nil {
		t.Fatal(err)
	}
	if dbBytes[18] != 0x01 || dbBytes[19] != 0x01 {
		t.Fatalf("journal header = %02x%02x, want 0101", dbBytes[18], dbBytes[19])
	}
	for _, sfx := range []string{"-wal", "-shm", "-journal"} {
		if _, err := os.Lstat(store.Abs(index.CacheRel + sfx)); !errors.Is(err, os.ErrNotExist) {
			t.Fatalf("unexpected sidecar %s", sfx)
		}
	}

	rdr := index.OpenReader(ctx, store)
	defer func() { _ = rdr.Close() }()
	if !rdr.Available() {
		t.Fatalf("expected available reader, warning=%q", rdr.Warning())
	}
	// Verify SourceCounts, SourceCount, and LoadReviewForNotes (including note_tasks).
	counts, err := rdr.SourceCounts(ctx)
	if err != nil || counts["issues"] != 1 || counts["_notes"] < 1 {
		t.Fatalf("SourceCounts = %+v err=%v", counts, err)
	}
	if cnt, ok, err := rdr.SourceCount(ctx, "issues"); err != nil || !ok || cnt != 1 {
		t.Fatalf("SourceCount = %d %v %v", cnt, ok, err)
	}
	revData, err := rdr.LoadReviewForNotes(ctx, nil, nil, nil)
	if err != nil {
		t.Fatalf("LoadReviewForNotes: %v", err)
	}
	var pn *index.ReviewNode
	for _, n := range revData.Notes {
		if n.Ref == "concepts/policy.md" {
			pn = n
			break
		}
	}
	if pn == nil || len(pn.Tasks) != 1 || pn.Tasks[0].Due() != "2026-12-31" {
		t.Fatalf("unexpected review node: %+v", pn)
	}

	// French diacritic folding + note boost + section FTS5 anchor/start/bytes attribution.
	clauses, err := index.ParseQueryClauses("Mederic decision securite")
	if err != nil {
		t.Fatal(err)
	}
	hits, total, err := rdr.Search(ctx, index.SearchFilter{Clauses: clauses, Limit: 10})
	if err != nil || total < 2 || len(hits) < 2 {
		t.Fatalf("Search total=%d len=%d err=%v", total, len(hits), err)
	}
	if hits[0].Record.Ref != "concepts/policy.md" || hits[0].Anchor != "sec-decision" || hits[0].SectionBytes <= 0 {
		t.Fatalf("unexpected top hit: ref=%s anchor=%q secBytes=%d", hits[0].Record.Ref, hits[0].Anchor, hits[0].SectionBytes)
	}

	// Indexed --tag filter.
	tagHits, tagTotal, err := rdr.Search(ctx, index.SearchFilter{Tag: "securite", Limit: 10})
	if err != nil || tagTotal != 1 || tagHits[0].Record.Ref != "concepts/policy.md" {
		t.Fatalf("tag search total=%d hits=%v err=%v", tagTotal, tagHits, err)
	}

	// --links-to and --links-from (including ViewFilter blocking hidden src_ref).
	backHits, backTotal, err := rdr.Search(ctx, index.SearchFilter{LinksTo: []string{"issues:1"}, Limit: 10})
	if err != nil || backTotal != 1 || backHits[0].Record.Ref != "concepts/policy.md" {
		t.Fatalf("links-to total=%d err=%v", backTotal, err)
	}
	fwdHits, fwdTotal, err := rdr.Search(ctx, index.SearchFilter{LinksFrom: []string{"concepts/policy.md"}, Limit: 10})
	if err != nil || fwdTotal != 1 || fwdHits[0].Record.Ref != "issues:1" {
		t.Fatalf("links-from total=%d err=%v", fwdTotal, err)
	}
	_, hiddenTotal, err := rdr.Search(ctx, index.SearchFilter{
		LinksFrom:  []string{"concepts/policy.md"},
		ViewFilter: &index.ViewScope{Sources: []string{"issues"}, NotePrefixes: []string{"concepts/other.md"}},
		Limit:      10,
	})
	if err != nil || hiddenTotal != 0 {
		t.Fatalf("links-from ViewFilter leaked hidden note link: total=%d err=%v", hiddenTotal, err)
	}

	// Tampered sources.path must fail closed with ErrUnsafe.
	cacheAbs := store.Abs(index.CacheRel)
	rw, err := sql.Open("sqlite", "file:"+filepath.ToSlash(cacheAbs))
	if err != nil {
		t.Fatal(err)
	}
	if _, err := rw.ExecContext(ctx, "UPDATE sources SET path = '../etc/passwd' WHERE source = 'issues'"); err != nil {
		_ = rw.Close()
		t.Fatal(err)
	}
	_ = rw.Close()
	if _, err := index.OpenReadOnly(ctx, store); err != nil {
		t.Fatalf("expected OpenReadOnly OK before OpenReader path check: %v", err)
	}
	tamperRdr := index.OpenReader(ctx, store)
	if tamperRdr.Available() || !strings.Contains(tamperRdr.Warning(), "tampered") {
		t.Fatalf("tampered sources.path did not fail closed: avail=%v warn=%q", tamperRdr.Available(), tamperRdr.Warning())
	}

	// Restore valid cache via WAL header check & sidecar injection.
	if err := os.WriteFile(cacheAbs, dbBytes, 0o600); err != nil {
		t.Fatal(err)
	}
	sidecar := store.Abs(index.CacheRel + "-wal")
	if err := os.WriteFile(sidecar, []byte("x"), 0o600); err != nil {
		t.Fatal(err)
	}
	badRdr := index.OpenReader(ctx, store)
	if badRdr.Available() || !strings.Contains(badRdr.Warning(), "sidecar") {
		t.Fatalf("sidecar did not fail closed: avail=%v warn=%q", badRdr.Available(), badRdr.Warning())
	}
	_ = os.Remove(sidecar)

	walBytes := append([]byte(nil), dbBytes...)
	walBytes[18], walBytes[19] = 0x02, 0x02
	if err := os.WriteFile(cacheAbs, walBytes, 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := index.OpenReadOnly(ctx, store); !errors.Is(err, index.ErrUnsafe) {
		t.Fatalf("WAL header did not fail closed: err=%v", err)
	}
}
