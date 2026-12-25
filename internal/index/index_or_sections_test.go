package index_test

import (
	"context"
	"path/filepath"
	"testing"

	"github.com/fmind/brain-framework/v41/internal/config"
	"github.com/fmind/brain-framework/v41/internal/fsx"
	"github.com/fmind/brain-framework/v41/internal/index"
	"github.com/fmind/brain-framework/v41/internal/records"
)

func TestSearchORSectionFallbackRanksMostMatchedClausesFirst(t *testing.T) {
	t.Parallel()
	ctx := context.Background()
	dir := filepath.Join(t.TempDir(), "brain")
	if _, err := records.InitBrain(ctx, dir, "orsec", "OR section ranking.", "41.0.0"); err != nil {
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
---

# Architecture

## Rare {#rare}

quartztoken

## Dense {#dense}

alphatoken betatoken gammatoken details about configuration and deployment
`
	if _, err := fsx.WriteAtomic(store.Root(), "concepts/or.md", []byte(noteMD), fsx.FileModeDefault, false); err != nil {
		t.Fatal(err)
	}
	if bres, err := records.BuildNotes(ctx, store, cfg, "41.0.0", false, nil); err != nil || !bres.OK {
		t.Fatalf("BuildNotes: %+v err=%v", bres, err)
	}
	rdr := index.OpenReader(ctx, store)
	defer func() { _ = rdr.Close() }()
	clauses, err := index.ParseQueryClauses("alphatoken betatoken gammatoken quartztoken")
	if err != nil {
		t.Fatal(err)
	}
	hits, total, err := rdr.Search(ctx, index.SearchFilter{
		Query:   "alphatoken betatoken gammatoken quartztoken",
		Clauses: clauses,
		Kind:    "note",
		Limit:   5,
	})
	if err != nil {
		t.Fatalf("Search failed: %v", err)
	}
	if total != 1 || len(hits) != 1 {
		t.Fatalf("expected 1 hit, got total=%d hits=%+v", total, hits)
	}
	if hits[0].Anchor != "dense" {
		t.Fatalf("expected primary anchor #dense (3/4 terms), got #%s (extra=%v)", hits[0].Anchor, hits[0].ExtraAnchors)
	}
}
