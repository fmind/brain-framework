package retrieve_test

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/fmind/brain-framework/v45/internal/config"
	"github.com/fmind/brain-framework/v45/internal/fsx"
	"github.com/fmind/brain-framework/v45/internal/health"
	"github.com/fmind/brain-framework/v45/internal/records"
	"github.com/fmind/brain-framework/v45/internal/retrieve"
	"github.com/fmind/brain-framework/v45/internal/state"
)

func TestViewScopesSnippetsSiblingLinksReviewAndStatus(t *testing.T) {
	t.Parallel()
	ctx := t.Context()

	base := t.TempDir()
	sibDir := filepath.Join(base, "sib")
	if _, err := records.InitBrain(ctx, sibDir, "sibbrain", "Sibling", "41.0.0"); err != nil {
		t.Fatal(err)
	}
	sibStore, err := fsx.OpenStore(sibDir)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = sibStore.Close() }()
	if _, err := fsx.WriteAtomic(sibStore.Root(), "concepts/peer.md", []byte("---\ntype: concept\nstatus: stable\n---\n# Peer\n"), 0o644, false); err != nil {
		t.Fatal(err)
	}

	dir := filepath.Join(base, "main")
	if _, err := records.InitBrain(ctx, dir, "mainbrain", "Main", "41.0.0"); err != nil {
		t.Fatal(err)
	}
	longBody := strings.Repeat("background context word ", 40) + "needlephrase " + strings.Repeat("trailing context word ", 20)
	bfYAML := `version: 27
name: mainbrain
timezone: UTC
brains:
  sib: ` + sibDir + `
sources:
  issues:
    description: Tracker
views:
  narrow:
    notes: [concepts/sub/a.md]
    sources: [issues]
  empty:
    notes: [concepts/none.md]
loops:
  evloop:
    enabled: true
    run: ["true"]
    when:
      - event:
          kind: note.updated
  multiloop:
    enabled: true
    run: ["true"]
    when:
      - every: 10m
      - cron: "0 9 * * *"
      - event:
          source: issues
      - event:
          kind: record.ingested
`
	if err := os.WriteFile(filepath.Join(dir, "bf.yaml"), []byte(bfYAML), 0o600); err != nil {
		t.Fatal(err)
	}
	store, err := fsx.OpenStore(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = store.Close() }()

	noteA := `---
type: concept
status: stable
updated: 2026-01-01
---

# Note A

` + longBody + `

Valid [peer](../../../sib/concepts/peer.md) and broken [miss](../../../sib/concepts/missing.md).

- [ ] Alpha task {: due=2026-02-01}
- [ ] Beta task {: due=2026-02-01}
`
	noteB := `---
type: concept
status: stable
updated: 2026-01-01
---

# Note B

Plain note referencing [t](issues:1) and [t2](issues:2).

- [ ] Earlier task {: due=2026-01-15}
`
	if _, err := fsx.WriteAtomic(store.Root(), "concepts/sub/a.md", []byte(noteA), 0o644, false); err != nil {
		t.Fatal(err)
	}
	if _, err := fsx.WriteAtomic(store.Root(), "concepts/b.md", []byte(noteB), 0o644, false); err != nil {
		t.Fatal(err)
	}
	cfg, err := config.Load(store)
	if err != nil {
		t.Fatal(err)
	}
	sig := records.BuildSignature(store, cfg, "41.0.0")
	payload := []byte(`[{"id":"1","title":"One","text":"` + strings.Repeat("alpha ", 60) + `","created":"2026-06-01T00:00:00Z"},{"id":"2","title":"Two","text":"beta","created":"2026-06-02T00:00:00Z"}]`)
	if _, err := records.Ingest(ctx, store, cfg, payload, records.IngestOptions{Source: "issues", Mode: "upsert", BuildSig: sig}); err != nil {
		t.Fatal(err)
	}
	if bres, err := records.BuildNotes(ctx, store, cfg, "41.0.0", false, nil); err != nil || !bres.OK {
		t.Fatalf("BuildNotes: %+v err=%v", bres, err)
	}

	// View-scoped note prefix query + snippet truncation (no matching clause -> truncateRunes fallback).
	narrow := cfg.Views["narrow"]
	qres, err := retrieve.Query(ctx, store, cfg, retrieve.QueryOptions{Query: "needlephrase", Scopes: []string{"concepts"}, View: &narrow})
	if err != nil || qres.Total != 1 || qres.Items[0].Ref != "concepts/sub/a.md" || qres.Items[0].Snippet == "" {
		t.Fatalf("narrow view query: %+v err=%v", qres, err)
	}
	emptyView := cfg.Views["empty"]
	eres, err := retrieve.Query(ctx, store, cfg, retrieve.QueryOptions{Query: "needlephrase", View: &emptyView})
	if err != nil || eres.Total != 0 {
		t.Fatalf("empty view query: %+v err=%v", eres, err)
	}

	// Sibling brain link check catches missing note while accepting existing peer.
	chk, err := health.Check(ctx, store, cfg, health.CheckOptions{Only: []string{"notes"}})
	if err != nil || chk.OK {
		t.Fatalf("expected check failure on broken sibling link: %+v err=%v", chk, err)
	}

	// Review exercises sortReviewResults tie-breaking and source mod times.
	rev, err := retrieve.Review(ctx, store, cfg, retrieve.ReviewOptions{
		DueWindow: "all",
		Now:       time.Date(2026, 6, 10, 0, 0, 0, 0, time.UTC),
	})
	if err != nil || len(rev.DueTasks) != 3 || rev.DueTasks[0].Due != "2026-01-15" {
		t.Fatalf("review sorting: %+v err=%v", rev, err)
	}

	// Deferred overdue status + stale consecutive_failures suppressed + multi-trigger loop labels.
	stLoop, err := state.LoadLoopState(store, "evloop", -1, true)
	if err != nil {
		t.Fatal(err)
	}
	stLoop.Status = "deferred"
	stLoop.ConsecutiveFailures = 1
	stLoop.DeferredSince = "2026-06-09T00:00:00Z"
	if err := state.SaveLoopState(store, stLoop, nil, false); err != nil {
		t.Fatal(err)
	}
	statusRes, err := health.Status(ctx, store, cfg, health.StatusOptions{
		Loops: true,
		Now:   time.Date(2026, 6, 10, 0, 0, 0, 0, time.UTC),
	})
	if err != nil || len(statusRes.Loops) != 2 {
		t.Fatalf("status loops: %+v err=%v", statusRes, err)
	}
	foundDeferred, foundMulti := false, false
	for _, lr := range statusRes.Loops {
		if lr.Name == "evloop" && lr.Status == "deferred" {
			for _, r := range lr.Reasons {
				if r == "failed" {
					t.Fatalf("deferred loop should not report failed reason: %+v", lr)
				}
			}
			foundDeferred = true
		}
		if lr.Name == "multiloop" && strings.Contains(lr.Trigger, "2 schedules") && strings.Contains(lr.Trigger, "2 events") {
			foundMulti = true
		}
	}
	if !foundDeferred || !foundMulti {
		t.Fatalf("unexpected loop rows: %+v", statusRes.Loops)
	}

	// Read sibling brain note + reject URL read + query snippet fallback without query term.
	if sibEnv, err := retrieve.ReadOne(ctx, store, cfg, retrieve.ReadOptions{}, "sib/concepts/peer.md"); err != nil || !strings.Contains(sibEnv.Text, "Peer") {
		t.Fatalf("sibling read: %+v err=%v", sibEnv, err)
	}
	if _, err := retrieve.ReadOne(ctx, store, cfg, retrieve.ReadOptions{}, "https://example.org/offline"); err == nil {
		t.Fatal("expected offline URL read error")
	}
	if res, err := retrieve.Query(ctx, store, cfg, retrieve.QueryOptions{Query: "needlephrase", Scopes: []string{"concepts"}, View: &narrow}); err != nil || res.Total != 1 {
		t.Fatalf("narrow query rerun: %+v err=%v", res, err)
	}
	if err := os.Symlink(filepath.Join(sibDir, "concepts/peer.md"), filepath.Join(dir, "concepts/sym.md")); err != nil {
		t.Fatal(err)
	}
	if chk2, err := health.Check(ctx, store, cfg, health.CheckOptions{Only: []string{"notes"}}); err != nil || chk2.OK {
		t.Fatalf("expected check failure on symlink note: %+v err=%v", chk2, err)
	}
}

func TestScopedAllSourcesUsesFTS5AndSectionSnippetParity(t *testing.T) {
	t.Parallel()
	ctx := t.Context()
	dir := filepath.Join(t.TempDir(), "brain")
	if _, err := records.InitBrain(ctx, dir, "parity", "Parity tests", "41.0.0"); err != nil {
		t.Fatal(err)
	}
	bfYAML := `version: 27
name: parity
timezone: UTC
sources:
  costs:
    description: Indexed costs
  noisy:
    description: Excluded bulk feed
    search: exclude
`
	if err := os.WriteFile(filepath.Join(dir, "bf.yaml"), []byte(bfYAML), 0o600); err != nil {
		t.Fatal(err)
	}
	store, err := fsx.OpenStore(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = store.Close() }()
	note := "---\ntype: concept\nstatus: stable\nupdated: 2026-06-01\n---\n\n# Guide\n\n## Intro\n\nMentions cloud briefly. " + strings.Repeat("filler words ", 40) + "\n\n## Calendar OAuth {#oauth}\n\nConfigure the Calendar OAuth client example-workspace-cli for automation.\n"
	if _, err := fsx.WriteAtomic(store.Root(), "concepts/guide.md", []byte(note), 0o644, false); err != nil {
		t.Fatal(err)
	}
	cfg, err := config.Load(store)
	if err != nil {
		t.Fatal(err)
	}
	sig := records.BuildSignature(store, cfg, "41.0.0")
	if _, err := records.Ingest(ctx, store, cfg, []byte(`{"id":"c1","title":"GCP costs","text":"GCP costs EUR gross net","created":"2026-06-01T00:00:00Z"}`), records.IngestOptions{Source: "costs", Mode: "upsert", BuildSig: sig}); err != nil {
		t.Fatal(err)
	}
	if _, err := records.Ingest(ctx, store, cfg, []byte(`{"id":"n1","title":"Noise","text":"GCP costs noise","created":"2026-06-01T00:00:00Z"}`), records.IngestOptions{Source: "noisy", Mode: "upsert", BuildSig: sig}); err != nil {
		t.Fatal(err)
	}
	if bres, err := records.BuildNotes(ctx, store, cfg, "41.0.0", false, nil); err != nil || !bres.OK {
		t.Fatalf("BuildNotes: %+v err=%v", bres, err)
	}
	// Scoped --all-sources on an FTS-indexed source must stay on engine=fts5.
	sres, err := retrieve.Query(ctx, store, cfg, retrieve.QueryOptions{Query: "GCP costs EUR gross net", Scopes: []string{"costs"}, AllSources: true})
	if err != nil || sres.Engine != "fts5" || sres.Total != 1 {
		t.Fatalf("scoped --all-sources: %+v err=%v", sres, err)
	}
	// Unscoped query picks the later ## section matching all terms and surfaces its snippet.
	nres, err := retrieve.Query(ctx, store, cfg, retrieve.QueryOptions{Query: "cloud Calendar OAuth client"})
	if err != nil || nres.Total != 1 {
		t.Fatalf("section query: %+v err=%v", nres, err)
	}
	it := nres.Items[0]
	if it.Anchor != "oauth" || !strings.Contains(it.Snippet, "Calendar") || !strings.Contains(it.Snippet, "example-workspace-cli") {
		t.Fatalf("expected #oauth snippet, got anchor=%q snippet=%q", it.Anchor, it.Snippet)
	}
}
