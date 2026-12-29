package retrieve_test

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/fmind/brain-framework/v45/internal/fsx"
	"github.com/fmind/brain-framework/v45/internal/health"
	"github.com/fmind/brain-framework/v45/internal/records"
	"github.com/fmind/brain-framework/v45/internal/retrieve"
	"github.com/fmind/brain-framework/v45/internal/state"
)

func TestRetrieveExtraFiltersProjectionsCheckAndStatus(t *testing.T) {
	t.Parallel()
	ctx := t.Context()
	store, cfg := setupTestBrain(t)

	// Structured query filters (--tag, --since, --until, --status, --kind).
	if res, err := retrieve.Query(ctx, store, cfg, retrieve.QueryOptions{Tag: "shared", Kind: "note"}); err != nil || res.Total != 1 {
		t.Fatalf("tag query: %+v err=%v", res, err)
	}
	if res, err := retrieve.Query(ctx, store, cfg, retrieve.QueryOptions{Since: "2026-05-01", Until: "2026-07-01", AllSources: true}); err != nil || res.Total < 1 {
		t.Fatalf("date query: %+v err=%v", res, err)
	}

	// Read projections: meta, full, section shallow, links, match, max-bytes.
	if env, err := retrieve.ReadOne(ctx, store, cfg, retrieve.ReadOptions{Projection: retrieve.ProjMeta}, "concepts/pub.md"); err != nil || env.Kind != "meta" {
		t.Fatalf("read meta: %+v err=%v", env, err)
	}
	if env, err := retrieve.ReadOne(ctx, store, cfg, retrieve.ReadOptions{Format: "json", Projection: retrieve.ProjFull}, "concepts/pub.md"); err != nil || env.Record == nil || len(env.Record.Headings) == 0 {
		t.Fatalf("read full: %+v err=%v", env, err)
	}
	if env, err := retrieve.ReadOne(ctx, store, cfg, retrieve.ReadOptions{Projection: retrieve.ProjLinks, LinksSpec: "all"}, "concepts/pub.md"); err != nil || env.Kind != "links" {
		t.Fatalf("read links: %+v err=%v", env, err)
	}
	if env, err := retrieve.ReadOne(ctx, store, cfg, retrieve.ReadOptions{Match: "Approved", Context: 1, NoURLs: true}, "concepts/pub.md#sec-dec"); err != nil || env.MatchCount == 0 {
		t.Fatalf("read match: %+v err=%v", env, err)
	}
	if env, err := retrieve.ReadOne(ctx, store, cfg, retrieve.ReadOptions{Format: "json", MaxBytes: 500}, "concepts/pub.md"); err != nil || !env.Truncated {
		t.Fatalf("read max-bytes: %+v err=%v", env, err)
	}
	if err := retrieve.ValidateReadOptions(&retrieve.ReadOptions{Targets: []string{"concepts/pub.md"}, Format: "raw", Projection: retrieve.ProjLinks, LinksSpec: "all"}); err == nil {
		t.Fatal("expected --links --raw to be rejected")
	}

	// Check strict + citations + section limits + invalid scope.
	if _, err := health.Check(ctx, store, cfg, health.CheckOptions{Only: []string{"bogus"}}); err == nil {
		t.Fatal("expected invalid --only scope error")
	}
	if res, err := health.Check(ctx, store, cfg, health.CheckOptions{Only: []string{"notes", "memories"}, Citations: true, MaxSectionLines: 2}); err != nil || res.WarningCount == 0 {
		t.Fatalf("check section limits: %+v err=%v", res, err)
	}
	// Citation allowlist: ignore unknown prefixes (python:312, status:ok), warn on known-source issues:999.
	citeNote := "# Citations\n\nUses python:312 and status:ok, references missing issues:999.\n"
	if _, err := fsx.WriteAtomic(store.Root(), "concepts/cite.md", []byte(citeNote), 0o644, false); err != nil {
		t.Fatal(err)
	}
	// Review parity: inline body note link to a newer note must NOT trigger newer_evidence on SQLite path.
	olderNote := "---\nstatus: stable\nupdated: 2026-01-01\n---\n\n# Older\n\n## Overview\n\nSee [Newer](newer.md).\n"
	newerNote := "---\nstatus: stable\nupdated: 2026-06-01\n---\n\n# Newer\n\nUpdated later.\n"
	if _, err := fsx.WriteAtomic(store.Root(), "concepts/older.md", []byte(olderNote), 0o644, false); err != nil {
		t.Fatal(err)
	}
	if _, err := fsx.WriteAtomic(store.Root(), "concepts/newer.md", []byte(newerNote), 0o644, false); err != nil {
		t.Fatal(err)
	}
	if bres, err := records.BuildNotes(ctx, store, cfg, "41.0.0", false, nil); err != nil || !bres.OK {
		t.Fatalf("BuildNotes cite: %+v err=%v", bres, err)
	}
	revInline, err := retrieve.Review(ctx, store, cfg, retrieve.ReviewOptions{Refs: []string{"concepts/older.md"}, Now: time.Date(2026, 6, 15, 0, 0, 0, 0, time.UTC)})
	if err != nil || revInline.StaleCount != 0 {
		t.Fatalf("inline body note link falsely flagged stale on SQLite path: %+v err=%v", revInline, err)
	}
	citeRes, err := health.Check(ctx, store, cfg, health.CheckOptions{Only: []string{"notes", "memories"}, Citations: true})
	if err != nil {
		t.Fatalf("check citations: %v", err)
	}
	var sawKnown, sawUnknown bool
	for _, w := range citeRes.Warnings {
		if w.Kind != "citation" {
			continue
		}
		if strings.Contains(w.Message, "issues:999") {
			sawKnown = true
		}
		if strings.Contains(w.Message, "python:312") || strings.Contains(w.Message, "status:ok") {
			sawUnknown = true
		}
	}
	if !sawKnown || sawUnknown {
		t.Fatalf("citation prefix filter mismatch (sawKnown=%v sawUnknown=%v): %+v", sawKnown, sawUnknown, citeRes.Warnings)
	}

	// Status failed attention + backoff + deferred overdue + orphan.
	_, _ = state.UpdateLoopState(store, "sync", nil, func(st *state.LoopState) {
		st.Status = "failed"
		st.ConsecutiveFailures = 2
		st.ScheduleFailures = 2
		st.LastEnd = time.Now().UTC().Format(time.RFC3339)
		st.FirstFailedAt = st.LastEnd
		st.Error = "boom"
	})
	_ = state.SaveLoopState(store, state.DefaultLoopState("orphan-loop", 0), nil, false)
	stRes, err := health.Status(ctx, store, cfg, health.StatusOptions{Loops: true, Now: time.Now().UTC()})
	if err != nil || !stRes.OK || len(stRes.Attention) == 0 || stRes.Orphans.Total() == 0 {
		t.Fatalf("status attention: %+v err=%v", stRes, err)
	}

	// Logs --since and merged all loops.
	if lg, err := state.ReadLogs(store, cfg.Name, state.LogsOptions{Since: "1h"}); err != nil || !lg.OK {
		t.Fatalf("logs since: %+v err=%v", lg, err)
	}
	// Export refuses non-empty directory without marker.
	nonEmpty := t.TempDir()
	_ = os.WriteFile(filepath.Join(nonEmpty, "keep.txt"), []byte("x"), 0o600)
	if _, err := records.ExportView(ctx, store, cfg, "41.0.0", records.ExportViewOptions{ViewName: "shared", Dest: nonEmpty}); err == nil {
		t.Fatal("expected export refusal on non-empty dir without marker")
	}
}
