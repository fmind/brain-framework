package retrieve

import (
	"encoding/json/v2"
	"fmt"
	"os"
	"path/filepath"
	"reflect"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/fmind/brain-framework/v44/internal/config"
	"github.com/fmind/brain-framework/v44/internal/fsx"
	"github.com/fmind/brain-framework/v44/internal/index"
	"github.com/fmind/brain-framework/v44/internal/model"
)

func openScanLimitStore(t *testing.T) (*fsx.Store, *config.Config) {
	t.Helper()
	dir := t.TempDir()
	if err := os.MkdirAll(filepath.Join(dir, "memories"), 0o700); err != nil {
		t.Fatal(err)
	}
	store, err := fsx.OpenStore(dir)
	if err != nil {
		t.Fatal(err)
	}
	return store, &config.Config{SearchExcl: map[string]bool{}}
}

func writeScanBucket(t *testing.T, store *fsx.Store, name string, recs []model.Record) {
	t.Helper()
	var buf strings.Builder
	for _, rec := range recs {
		raw, err := json.Marshal(rec)
		if err != nil {
			t.Fatalf("marshal %s: %v", rec.Ref, err)
		}
		buf.Write(raw)
		buf.WriteByte('\n')
	}
	rel := "memories/" + name + ".jsonl"
	if err := os.WriteFile(store.Abs(rel), []byte(buf.String()), 0o600); err != nil {
		t.Fatalf("write %s: %v", rel, err)
	}
}

func mustParseScanClauses(t *testing.T, raw string) []index.QueryClause {
	t.Helper()
	clauses, err := index.ParseQueryClauses(raw)
	if err != nil {
		t.Fatalf("ParseQueryClauses(%q): %v", raw, err)
	}
	return clauses
}

func TestScanFallbackLimitAndPruning(t *testing.T) {
	t.Parallel()

	t.Run("multi_bucket_and_limit_vs_all", func(t *testing.T) {
		t.Parallel()
		store, cfg := openScanLimitStore(t)
		decoy := "alpha " + strings.Repeat("filler ", 50)
		cluster := "alpha bridge words beta " + strings.Repeat("tail ", 20)
		for b := range 4 {
			src := fmt.Sprintf("b%d", b)
			recs := make([]model.Record, 0, 50)
			for i := range 50 {
				title := fmt.Sprintf("Record %d-%d", b, i)
				if i == 49 {
					title = fmt.Sprintf("Top alpha beta %d", b)
				}
				recs = append(recs, model.Record{
					ID:      strconv.Itoa(i),
					Ref:     fmt.Sprintf("%s:%d", src, i),
					Source:  src,
					Kind:    "memory",
					Title:   title,
					Text:    decoy + cluster,
					Updated: fmt.Sprintf("2026-01-%02dT00:00:00Z", (i%28)+1),
				})
			}
			writeScanBucket(t, store, src, recs)
		}
		noteText := "## Intro {#sec-intro}\n\n" + decoy + "\n\n## Target Section {#sec-target}\n\n" + cluster
		writeScanBucket(t, store, "_notes", []model.Record{{
			ID:     "concepts/target.md",
			Ref:    "concepts/target.md",
			Source: "concepts",
			Kind:   "note",
			Title:  "Alpha beta note",
			Text:   noteText,
			Headings: []model.Heading{
				{ID: "sec-intro", Title: "Intro", Level: 2},
				{ID: "sec-target", Title: "Target Section", Level: 2},
			},
			Updated: "2026-02-01T00:00:00Z",
		}})

		clauses := mustParseScanClauses(t, "alpha beta")
		limited, limitedTotal, err := scanFallback(store, cfg, index.SearchFilter{Clauses: clauses, Limit: 5}, nil)
		if err != nil {
			t.Fatalf("scanFallback limited: %v", err)
		}
		all, allTotal, err := scanFallback(store, cfg, index.SearchFilter{Clauses: clauses, Limit: 0}, nil)
		if err != nil {
			t.Fatalf("scanFallback all: %v", err)
		}
		if limitedTotal != 201 || allTotal != 201 {
			t.Fatalf("expected exact total 201, got limited=%d all=%d", limitedTotal, allTotal)
		}
		if len(limited) != 5 || len(all) != 201 {
			t.Fatalf("expected counts 5/201, got %d/%d", len(limited), len(all))
		}
		if !reflect.DeepEqual(limited, all[:5]) {
			t.Fatalf("top 5 mismatch:\nlimited=%+v\nall[:5]=%+v", limited, all[:5])
		}
		if limited[0].Kind != "note" || limited[0].Anchor != "sec-target" {
			t.Fatalf("expected note winner at sec-target, got %+v", limited[0])
		}
		for i, item := range limited {
			if !strings.Contains(item.Snippet, "alpha") || !strings.Contains(item.Snippet, "beta") {
				t.Fatalf("winner %d snippet missing cluster terms: %q", i, item.Snippet)
			}
		}
	})

	t.Run("multi_bucket_or_fallback_limit_vs_all", func(t *testing.T) {
		t.Parallel()
		store, cfg := openScanLimitStore(t)
		decoy := "alpha " + strings.Repeat("filler ", 50)
		cluster := "alpha cluster beta " + strings.Repeat("tail ", 20)

		// Put 70 1-clause title-boosted hits before 5 2-clause body hits in b0 so OR pruning runs first.
		b0 := make([]model.Record, 0, 75)
		for i := range 70 {
			b0 = append(b0, model.Record{
				ID:      strconv.Itoa(i),
				Ref:     fmt.Sprintf("b0:%d", i),
				Source:  "b0",
				Kind:    "memory",
				Title:   "alpha boosted title",
				Text:    "single clause body",
				Updated: "2026-01-10T00:00:00Z",
			})
		}
		for i := 70; i < 75; i++ {
			b0 = append(b0, model.Record{
				ID:      strconv.Itoa(i),
				Ref:     fmt.Sprintf("b0:%d", i),
				Source:  "b0",
				Kind:    "memory",
				Title:   "ordinary note",
				Text:    decoy + cluster,
				Updated: fmt.Sprintf("2026-01-%02dT00:00:00Z", i-50),
			})
		}
		writeScanBucket(t, store, "b0", b0)

		for b := 1; b <= 3; b++ {
			src := fmt.Sprintf("b%d", b)
			recs := make([]model.Record, 0, 35)
			for i := range 30 {
				recs = append(recs, model.Record{
					ID:      strconv.Itoa(i),
					Ref:     fmt.Sprintf("%s:%d", src, i),
					Source:  src,
					Kind:    "memory",
					Title:   "alpha title",
					Text:    "single clause",
					Updated: "2026-01-05T00:00:00Z",
				})
			}
			for i := 30; i < 35; i++ {
				recs = append(recs, model.Record{
					ID:      strconv.Itoa(i),
					Ref:     fmt.Sprintf("%s:%d", src, i),
					Source:  src,
					Kind:    "memory",
					Title:   "ordinary item",
					Text:    decoy + cluster,
					Updated: fmt.Sprintf("2026-01-%02dT00:00:00Z", i-10),
				})
			}
			writeScanBucket(t, store, src, recs)
		}

		clauses := mustParseScanClauses(t, "alpha beta zeta")
		limited, limitedTotal, err := scanFallback(store, cfg, index.SearchFilter{Clauses: clauses, Limit: 5}, nil)
		if err != nil {
			t.Fatalf("scanFallback limited OR: %v", err)
		}
		all, allTotal, err := scanFallback(store, cfg, index.SearchFilter{Clauses: clauses, Limit: 0}, nil)
		if err != nil {
			t.Fatalf("scanFallback all OR: %v", err)
		}
		if limitedTotal != 180 || allTotal != 180 {
			t.Fatalf("expected exact OR total 180, got limited=%d all=%d", limitedTotal, allTotal)
		}
		if len(limited) != 5 || len(all) != 180 {
			t.Fatalf("expected counts 5/180, got %d/%d", len(limited), len(all))
		}
		if !reflect.DeepEqual(limited, all[:5]) {
			t.Fatalf("OR top 5 mismatch:\nlimited=%+v\nall[:5]=%+v", limited, all[:5])
		}
		for i, item := range limited {
			if !strings.Contains(item.Snippet, "alpha") || !strings.Contains(item.Snippet, "beta") {
				t.Fatalf("OR winner %d snippet missing 2-clause cluster: %q", i, item.Snippet)
			}
		}
	})

	t.Run("single_bucket_pruning_and_deferred_snippets", func(t *testing.T) {
		t.Parallel()
		store, cfg := openScanLimitStore(t)
		decoy := "alpha " + strings.Repeat("filler ", 50)
		cluster := "alpha dense beta " + strings.Repeat("tail ", 20)
		recs := make([]model.Record, 0, 150)
		for i := range 150 {
			title := fmt.Sprintf("Item %d", i)
			if i == 140 {
				title = "Highest alpha beta winner"
			}
			recs = append(recs, model.Record{
				ID:      strconv.Itoa(i),
				Ref:     fmt.Sprintf("single:%d", i),
				Source:  "single",
				Kind:    "memory",
				Title:   title,
				Text:    decoy + cluster,
				Updated: fmt.Sprintf("2026-01-%02dT00:00:00Z", (i%28)+1),
			})
		}
		writeScanBucket(t, store, "single", recs)
		buckets, err := index.DiscoverBuckets(store, cfg.SearchExcl)
		if err != nil || len(buckets) != 1 {
			t.Fatalf("DiscoverBuckets: %+v err=%v", buckets, err)
		}
		clauses := mustParseScanClauses(t, "alpha beta")
		compiled := compileScanClauses(clauses)
		spec := buildSnippetSpec(clauses)

		var hasExactLim atomic.Bool
		var scannedLim atomic.Int64
		var resLim bucketWorkerResult
		err = scanOneBucket(store, buckets[0], index.SearchFilter{Clauses: clauses, Limit: 5}, compiled, spec, nil, nil, &resLim, &hasExactLim, &scannedLim)
		if err != nil {
			t.Fatalf("scanOneBucket limited: %v", err)
		}
		if resLim.exactCount != 150 {
			t.Fatalf("expected exactCount 150, got %d", resLim.exactCount)
		}
		if len(resLim.exact) < 5 || len(resLim.exact) >= 64 {
			t.Fatalf("expected pruned candidate slice in [5, 64), got %d", len(resLim.exact))
		}
		for i, hit := range resLim.exact {
			if hit.item.Snippet != "" || hit.item.Anchor != "" || hit.rec == nil {
				t.Fatalf("candidate %d should defer snippet/anchor: snippet=%q anchor=%q recNil=%v", i, hit.item.Snippet, hit.item.Anchor, hit.rec == nil)
			}
		}

		var hasExactAll atomic.Bool
		var scannedAll atomic.Int64
		var resAll bucketWorkerResult
		err = scanOneBucket(store, buckets[0], index.SearchFilter{Clauses: clauses, Limit: 0}, compiled, spec, nil, nil, &resAll, &hasExactAll, &scannedAll)
		if err != nil {
			t.Fatalf("scanOneBucket all: %v", err)
		}
		if resAll.exactCount != 150 || len(resAll.exact) != 150 {
			t.Fatalf("expected 150 inline hits, got count=%d len=%d", resAll.exactCount, len(resAll.exact))
		}
		for i, hit := range resAll.exact {
			if hit.rec != nil || !strings.Contains(hit.item.Snippet, "alpha") || !strings.Contains(hit.item.Snippet, "beta") {
				t.Fatalf("inline hit %d invalid: recNil=%v snippet=%q", i, hit.rec == nil, hit.item.Snippet)
			}
		}

		limited, limitedTotal, err := scanFallback(store, cfg, index.SearchFilter{Clauses: clauses, Limit: 5}, nil)
		if err != nil {
			t.Fatalf("scanFallback limited single: %v", err)
		}
		all, allTotal, err := scanFallback(store, cfg, index.SearchFilter{Clauses: clauses, Limit: 0}, nil)
		if err != nil {
			t.Fatalf("scanFallback all single: %v", err)
		}
		if limitedTotal != 150 || allTotal != 150 || !reflect.DeepEqual(limited, all[:5]) {
			t.Fatalf("single bucket mismatch: limitedTotal=%d allTotal=%d", limitedTotal, allTotal)
		}
	})

	t.Run("empty_query_limit_vs_all", func(t *testing.T) {
		t.Parallel()
		store, cfg := openScanLimitStore(t)
		for b := range 2 {
			src := fmt.Sprintf("e%d", b)
			recs := make([]model.Record, 0, 50)
			for i := range 50 {
				recs = append(recs, model.Record{
					ID:      strconv.Itoa(i),
					Ref:     fmt.Sprintf("%s:%d", src, i),
					Source:  src,
					Kind:    "memory",
					Title:   fmt.Sprintf("Entry %d-%d", b, i),
					Text:    "plain body",
					Updated: fmt.Sprintf("2026-01-%02dT00:00:00Z", (i%28)+1),
				})
			}
			writeScanBucket(t, store, src, recs)
		}
		limited, limitedTotal, err := scanFallback(store, cfg, index.SearchFilter{Limit: 5}, nil)
		if err != nil {
			t.Fatalf("scanFallback empty limited: %v", err)
		}
		all, allTotal, err := scanFallback(store, cfg, index.SearchFilter{Limit: 0}, nil)
		if err != nil {
			t.Fatalf("scanFallback empty all: %v", err)
		}
		if limitedTotal != 100 || allTotal != 100 || !reflect.DeepEqual(limited, all[:5]) {
			t.Fatalf("empty query mismatch: limitedTotal=%d allTotal=%d", limitedTotal, allTotal)
		}
		for i, item := range limited {
			if item.Snippet != "" {
				t.Fatalf("empty query item %d unexpectedly had snippet %q", i, item.Snippet)
			}
		}
	})
}
