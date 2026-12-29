package retrieve_test

import (
	"encoding/json/v2"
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

func setupTestBrain(t *testing.T) (*fsx.Store, *config.Config) {
	t.Helper()
	ctx := t.Context()
	dir := filepath.Join(t.TempDir(), "brain")
	if _, err := records.InitBrain(ctx, dir, "testbrain", "Retrieve tests.", "41.0.0"); err != nil {
		t.Fatal(err)
	}
	bfYAML := `version: 27
name: testbrain
timezone: UTC
sources:
  issues:
    description: Tracker
  inbox:
    description: Excluded inbox
    search: exclude
views:
  public:
    notes: [concepts/pub.md]
    sources: [inbox]
  shared:
    notes: [concepts/pub.md, concepts/priv.md]
    sources: [inbox]
    export:
      exclude_attrs:
        scope: private
loops:
  sync:
    enabled: true
    run: ["true"]
    ingest:
      mode: upsert
`
	if err := os.WriteFile(filepath.Join(dir, "bf.yaml"), []byte(bfYAML), 0o600); err != nil {
		t.Fatal(err)
	}
	store, err := fsx.OpenStore(dir)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = store.Close() })

	pubMD := `---
type: concept
status: stable
updated: 2026-01-01
tags: [shared]
aliases: [pub-alias]
---

# Public Guide

Overview of shared architecture.

## Secret Section {: scope=private}

Private details must disappear on export.

## Decision {#sec-dec}

Approved architecture for [ticket](issues:1).

- [ ] Pay invoice {: due=2026-01-10}
`
	privMD := `---
type: concept
status: stable
scope: private
aliases: [hidden-alias]
---

# Private Note

Contains private-secret-token.
`
	if _, err := fsx.WriteAtomic(store.Root(), "concepts/pub.md", []byte(pubMD), 0o644, false); err != nil {
		t.Fatal(err)
	}
	if _, err := fsx.WriteAtomic(store.Root(), "concepts/priv.md", []byte(privMD), 0o644, false); err != nil {
		t.Fatal(err)
	}
	cfg, err := config.Load(store)
	if err != nil {
		t.Fatal(err)
	}
	sig := records.BuildSignature(store, cfg, "41.0.0")
	if _, err := records.Ingest(ctx, store, cfg, []byte(`{"id":"1","title":"Ticket Alpha","text":"Architecture evidence update","created":"2026-06-01T00:00:00Z"}`), records.IngestOptions{
		Source: "issues", Mode: "upsert", BuildSig: sig,
	}); err != nil {
		t.Fatal(err)
	}
	if _, err := records.Ingest(ctx, store, cfg, []byte(`{"id":"m1","title":"Inbox Mail","text":"Urgent alpha mail item","created":"2026-06-02T00:00:00Z"}`), records.IngestOptions{
		Source: "inbox", Mode: "upsert", BuildSig: sig,
	}); err != nil {
		t.Fatal(err)
	}
	bres, err := records.BuildNotes(ctx, store, cfg, "41.0.0", false, nil)
	if err != nil || !bres.OK || bres.IndexWarning != "" {
		t.Fatalf("BuildNotes: %+v err=%v", bres, err)
	}
	return store, cfg
}

func TestQueryLinksViewsAndScanFallback(t *testing.T) {
	t.Parallel()
	ctx := t.Context()
	store, cfg := setupTestBrain(t)

	// --links-to and --links-from parity.
	back, err := retrieve.Query(ctx, store, cfg, retrieve.QueryOptions{LinksTo: "issues:1"})
	if err != nil || back.Total != 1 || back.Items[0].Ref != "concepts/pub.md" {
		t.Fatalf("links-to: %+v err=%v", back, err)
	}
	fwd, err := retrieve.Query(ctx, store, cfg, retrieve.QueryOptions{LinksFrom: "concepts/pub.md"})
	if err != nil || fwd.Total != 1 || fwd.Items[0].Ref != "issues:1" {
		t.Fatalf("links-from: %+v err=%v", fwd, err)
	}

	// View with search: exclude source uses scan fallback and finds inbox:m1.
	pubView := cfg.Views["public"]
	vres, err := retrieve.Query(ctx, store, cfg, retrieve.QueryOptions{Query: "alpha", View: &pubView})
	if err != nil || vres.Engine != "scan" || vres.Total != 1 || vres.Items[0].Ref != "inbox:m1" {
		t.Fatalf("view scan query: %+v err=%v", vres, err)
	}

	// Out-of-view --scope must fail closed.
	if _, err := retrieve.Query(ctx, store, cfg, retrieve.QueryOptions{Query: "alpha", Scopes: []string{"issues"}, View: &pubView}); err == nil {
		t.Fatal("expected out-of-view scope rejection")
	}
	// Live query on exclude_attrs view must fail closed.
	sharedView := cfg.Views["shared"]
	if _, err := retrieve.Query(ctx, store, cfg, retrieve.QueryOptions{Query: "architecture", View: &sharedView}); err == nil {
		t.Fatal("expected exclude_attrs live view rejection")
	}

	// Punctuation-only query must return empty results (not all records).
	punctRes, err := retrieve.Query(ctx, store, cfg, retrieve.QueryOptions{Query: "!!!"})
	if err != nil || punctRes.Total != 0 || len(punctRes.Items) != 0 {
		t.Fatalf("punctuation-only query matched records: %+v err=%v", punctRes, err)
	}
	// --raw --max-bytes must truncate raw body cleanly.
	rawEnv, err := retrieve.ReadOne(ctx, store, cfg, retrieve.ReadOptions{Format: "raw", MaxBytes: 20}, "concepts/pub.md")
	if err != nil || !rawEnv.Truncated || len(rawEnv.Text) > 20 {
		t.Fatalf("--raw --max-bytes failed: len=%d trunc=%v err=%v", len(rawEnv.Text), rawEnv.Truncated, err)
	}
	// --links-from <hidden> must return 0 hits under view.
	lfHidden, err := retrieve.Query(ctx, store, cfg, retrieve.QueryOptions{LinksFrom: "concepts/priv.md", View: &pubView})
	if err != nil || lfHidden.Total != 0 {
		t.Fatalf("--links-from hidden leaked under view: %+v err=%v", lfHidden, err)
	}
	// --scope memories excludes notes.
	memOnly, err := retrieve.Query(ctx, store, cfg, retrieve.QueryOptions{Scopes: []string{"memories"}, AllSources: true})
	if err != nil || memOnly.Total != 2 {
		t.Fatalf("memories scope: %+v err=%v", memOnly, err)
	}
	for _, it := range memOnly.Items {
		if it.Kind != "memory" {
			t.Fatalf("expected only memory hits, got %+v", it)
		}
	}
}

func TestReadReviewCheckStatusAndLogs(t *testing.T) {
	t.Parallel()
	ctx := t.Context()
	store, cfg := setupTestBrain(t)
	pubView := cfg.Views["public"]

	// Alias resolution under view blocks out-of-view hidden-alias.
	if _, err := retrieve.ReadOne(ctx, store, cfg, retrieve.ReadOptions{View: &pubView}, "hidden-alias"); err == nil {
		t.Fatal("expected hidden-alias blocked under public view")
	}
	env, err := retrieve.ReadOne(ctx, store, cfg, retrieve.ReadOptions{View: &pubView, Projection: retrieve.ProjOutline}, "pub-alias")
	if err != nil || env.Kind != "outline" || len(env.Headings) < 2 {
		t.Fatalf("outline read: %+v err=%v", env, err)
	}

	// Review catches newer_evidence and --due task.
	rev, err := retrieve.Review(ctx, store, cfg, retrieve.ReviewOptions{
		DueWindow: "30d",
		Now:       time.Date(2026, 6, 10, 0, 0, 0, 0, time.UTC),
	})
	if err != nil || rev.StaleCount < 1 || len(rev.DueTasks) != 1 || !rev.DueTasks[0].Overdue {
		t.Fatalf("review: %+v err=%v", rev, err)
	}

	// Check passes clean brain.
	chk, err := health.Check(ctx, store, cfg, health.CheckOptions{})
	if err != nil || !chk.OK {
		t.Fatalf("check failed: %+v err=%v", chk, err)
	}

	// Logs exclude exit 10 and 75 from --errors.
	_ = state.AppendLoopRecord(store, "sync", state.LogEntry{Message: "loop.skipped", ExitCode: new(10), Severity: "INFO"}, nil)
	_ = state.AppendLoopRecord(store, "sync", state.LogEntry{Message: "loop.deferred", ExitCode: new(75), Severity: "WARN"}, nil)
	_ = state.AppendLoopRecord(store, "sync", state.LogEntry{Message: "loop.failed", ExitCode: new(1), Severity: "ERROR", Error: "boom"}, nil)
	lg, err := state.ReadLogs(store, cfg.Name, state.LogsOptions{Loop: "sync", ErrorsOnly: true})
	if err != nil || lg.Total == nil || *lg.Total != 1 || lg.Items[0].Error != "boom" {
		t.Fatalf("logs --errors: %+v err=%v", lg, err)
	}
	// Truncated logs omit total; untruncated empty logs keep "total":0.
	truncLg, err := state.ReadLogs(store, cfg.Name, state.LogsOptions{Loop: "sync", Limit: 2})
	if err != nil || !truncLg.Truncated || truncLg.Total != nil || truncLg.Count != 2 {
		t.Fatalf("truncated ReadLogs: %+v err=%v", truncLg, err)
	}
	truncLgRaw, err := json.Marshal(truncLg)
	if err != nil || strings.Contains(string(truncLgRaw), `"total"`) {
		t.Fatalf("truncated ReadLogs JSON must omit total: %s err=%v", truncLgRaw, err)
	}
	emptyLg, err := state.ReadLogs(store, cfg.Name, state.LogsOptions{Loop: "sync", RunID: "missing-run", Limit: 2})
	if err != nil || emptyLg.Truncated || emptyLg.Total == nil || *emptyLg.Total != 0 {
		t.Fatalf("empty ReadLogs: %+v err=%v", emptyLg, err)
	}
	emptyLgRaw, err := json.Marshal(emptyLg)
	if err != nil || !strings.Contains(string(emptyLgRaw), `"total":0`) {
		t.Fatalf("empty ReadLogs JSON must include total:0: %s err=%v", emptyLgRaw, err)
	}

	// Status reports corpus counts and loop row including ingest_mode.
	st, err := health.Status(ctx, store, cfg, health.StatusOptions{Loops: true})
	if err != nil || !st.OK || st.Records != 2 || len(st.Loops) != 1 {
		t.Fatalf("status: %+v err=%v", st, err)
	}
	if st.Loops[0].IngestMode != "upsert" {
		t.Fatalf("expected ingest_mode=upsert on sync loop, got %q", st.Loops[0].IngestMode)
	}
	cfg.Loops["plain"] = config.LoopSpec{Name: "plain", Mode: "cycle", Enabled: true, Run: []string{"/bin/true"}}
	st2, err := health.Status(ctx, store, cfg, health.StatusOptions{Loops: true})
	if err != nil {
		t.Fatalf("status with plain loop: %v", err)
	}
	modes := map[string]string{}
	for _, lp := range st2.Loops {
		modes[lp.Name] = lp.IngestMode
	}
	if modes["sync"] != "upsert" || modes["plain"] != "" {
		t.Fatalf("unexpected ingest_mode values: %+v", modes)
	}
}

func TestViewExportDryRunScrubAndReuse(t *testing.T) {
	t.Parallel()
	ctx := t.Context()
	store, cfg := setupTestBrain(t)
	dest := filepath.Join(t.TempDir(), "exported")

	// Dry-run must count only surviving non-excluded notes (concepts/pub.md, dropping concepts/priv.md).
	dry, err := records.ExportView(ctx, store, cfg, "41.0.0", records.ExportViewOptions{
		ViewName: "shared", Dest: dest, DryRun: true,
	})
	if err != nil || dry.Notes != 1 || dry.Sources != 1 || !dry.DryRun {
		t.Fatalf("export dry-run: %+v err=%v", dry, err)
	}

	// Full export scrubs private section & note, omits search: exclude in exported bf.yaml.
	exp, err := records.ExportView(ctx, store, cfg, "41.0.0", records.ExportViewOptions{
		ViewName: "shared", Dest: dest,
	})
	if err != nil || exp.Notes != 1 || exp.Reused {
		t.Fatalf("export: %+v err=%v", exp, err)
	}
	if _, err := os.Lstat(filepath.Join(dest, "concepts/priv.md")); !os.IsNotExist(err) {
		t.Fatal("private note leaked into exported view")
	}
	pubOut, err := os.ReadFile(filepath.Join(dest, "concepts/pub.md"))
	if err != nil || strings.Contains(string(pubOut), "Private details") {
		t.Fatalf("private section leaked: %s err=%v", pubOut, err)
	}
	expYAML, err := os.ReadFile(filepath.Join(dest, "bf.yaml"))
	if err != nil || strings.Contains(string(expYAML), "exclude") {
		t.Fatalf("exported bf.yaml kept search: exclude: %s err=%v", expYAML, err)
	}

	// Second export reuses cached fingerprint.
	exp2, err := records.ExportView(ctx, store, cfg, "41.0.0", records.ExportViewOptions{
		ViewName: "shared", Dest: dest,
	})
	if err != nil || !exp2.Reused {
		t.Fatalf("expected reused export: %+v err=%v", exp2, err)
	}

	// Exported brain searches inbox via FTS5 (no search: exclude contradiction!).
	expStore, err := fsx.OpenStore(dest)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = expStore.Close() }()
	expCfg, err := config.Load(expStore)
	if err != nil {
		t.Fatal(err)
	}
	qres, err := retrieve.Query(ctx, expStore, expCfg, retrieve.QueryOptions{Query: "Urgent"})
	if err != nil || qres.Engine != "fts5" || qres.Total != 1 || qres.Items[0].Ref != "inbox:m1" {
		t.Fatalf("exported brain query: %+v err=%v", qres, err)
	}
}

func TestViewScopingReviewStatusAndExportMemoryFiltering(t *testing.T) {
	t.Parallel()
	ctx := t.Context()
	store, cfg := setupTestBrain(t)
	pubView := cfg.Views["public"]

	// Status under --view zeroes EventsSeq and FirstSeq.
	bus := state.NewEventBus(store)
	if _, _, err := bus.EmitBatch("sync", []state.EventEntry{{Kind: "sync.done", Data: map[string]any{"id": "ev1"}}}, state.EmitOptions{}); err != nil {
		t.Fatal(err)
	}
	st, err := health.Status(ctx, store, cfg, health.StatusOptions{View: &pubView})
	if err != nil || st.EventsSeq != 0 || st.FirstSeq != 0 {
		t.Fatalf("status --view leaked event seq: %+v err=%v", st, err)
	}

	// Review under --view hides out-of-view note refs from stale[].newer.
	hiddenMD := "---\ntype: concept\nstatus: stable\nupdated: 2026-06-05\n---\n# Hidden\n\nUpdated evidence.\n"
	pubLinkMD := "---\ntype: concept\nstatus: stable\nupdated: 2026-01-01\nlinks:\n  - to: concepts/hidden.md\n    rel: cites\n---\n# Public Guide\n\nRefers to [hidden](hidden.md).\n"
	if _, err := fsx.WriteAtomic(store.Root(), "concepts/hidden.md", []byte(hiddenMD), 0o644, false); err != nil {
		t.Fatal(err)
	}
	if _, err := fsx.WriteAtomic(store.Root(), "concepts/pub.md", []byte(pubLinkMD), 0o644, false); err != nil {
		t.Fatal(err)
	}
	if _, err := records.BuildNotes(ctx, store, cfg, "41.0.0", false, nil); err != nil {
		t.Fatal(err)
	}
	rev, err := retrieve.Review(ctx, store, cfg, retrieve.ReviewOptions{View: &pubView, Now: time.Date(2026, 6, 10, 0, 0, 0, 0, time.UTC)})
	if err != nil {
		t.Fatalf("review --view: %v", err)
	}
	for _, s := range rev.Stale {
		for _, nr := range s.Newer {
			if nr == "concepts/hidden.md" {
				t.Fatalf("review --view leaked out-of-view ref in stale[].newer: %+v", rev.Stale)
			}
		}
	}

	// ExportView filters memories matching exclude_attrs (top-level and nested attributes).
	sig := records.BuildSignature(store, cfg, "41.0.0")
	memLines := strings.Join([]string{
		`{"id":"m-top","title":"Top Secret","text":"hidden","scope":"private","created":"2026-06-02T00:00:00Z"}`,
		`{"id":"m-attr","title":"Attr Secret","text":"hidden","attributes":{"scope":"private"},"created":"2026-06-02T00:00:00Z"}`,
		`{"id":"m-keep","title":"Public Mail","text":"visible","created":"2026-06-02T00:00:00Z"}`,
	}, "\n") + "\n"
	if _, err := records.Ingest(ctx, store, cfg, []byte(memLines), records.IngestOptions{Source: "inbox", Mode: "snapshot", AllowRemoval: true, BuildSig: sig}); err != nil {
		t.Fatal(err)
	}
	dest := filepath.Join(t.TempDir(), "exp-mem")
	if _, err := records.ExportView(ctx, store, cfg, "41.0.0", records.ExportViewOptions{ViewName: "shared", Dest: dest}); err != nil {
		t.Fatalf("export memory filter: %v", err)
	}
	outMem, err := os.ReadFile(filepath.Join(dest, "memories/inbox.jsonl"))
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(outMem), "m-top") || strings.Contains(string(outMem), "m-attr") || !strings.Contains(string(outMem), "m-keep") {
		t.Fatalf("unexpected exported inbox.jsonl:\n%s", outMem)
	}

	// ExportView fails closed on corrupt JSONL.
	if _, err := fsx.WriteAtomic(store.Root(), "memories/inbox.jsonl", []byte("{not-json\n"), fsx.FileModePrivate, true); err != nil {
		t.Fatal(err)
	}
	destBad := filepath.Join(t.TempDir(), "exp-bad")
	if _, err := records.ExportView(ctx, store, cfg, "41.0.0", records.ExportViewOptions{ViewName: "shared", Dest: destBad}); err == nil {
		t.Fatal("expected ExportView failure on corrupt JSONL")
	}
}

func TestQueryCenterSnippetPreservesLeadingTokenAtWindowBoundary(t *testing.T) {
	t.Parallel()
	ctx := t.Context()
	store, cfg := setupTestBrain(t)
	// Place target-token-alpha right at offset ~width/3 before needle "matchterm" (offset ~450).
	lead := strings.Repeat("fillerword ", 34) // 374 bytes
	gap := strings.Repeat("middle ", 8)       // 56 bytes (75 chars total from start of target-token-alpha to matchterm)
	tail := strings.Repeat("trailing ", 25)
	note := "---\ntype: concept\nstatus: stable\n---\n# Boundary\n\n## Details\n\n" + lead + "target-token-alpha " + gap + "matchterm " + tail + "\n"
	if _, err := fsx.WriteAtomic(store.Root(), "concepts/boundary.md", []byte(note), 0o644, false); err != nil {
		t.Fatal(err)
	}
	if _, err := records.BuildNotes(ctx, store, cfg, "41.0.0", false, nil); err != nil {
		t.Fatal(err)
	}
	res, err := retrieve.Query(ctx, store, cfg, retrieve.QueryOptions{Query: "matchterm"})
	if err != nil || len(res.Items) == 0 {
		t.Fatalf("boundary query failed: %+v err=%v", res, err)
	}
	if !strings.Contains(res.Items[0].Snippet, "target-token-alpha") {
		t.Fatalf("snippet skipped leading token at window boundary: %q", res.Items[0].Snippet)
	}
}

func TestScanFallbackORRelaxation(t *testing.T) {
	t.Parallel()
	ctx := t.Context()
	store, cfg := setupTestBrain(t)
	writeNote := func(rel, body string) {
		t.Helper()
		if _, err := fsx.WriteAtomic(store.Root(), rel, []byte(body), 0o644, false); err != nil {
			t.Fatal(err)
		}
	}
	writeNote("concepts/scan-one.md", "---\ntype: concept\nstatus: stable\nupdated: 2026-01-01\n---\n\n# One\n\n## Intro\n\nMonthly status.\n")
	writeNote("concepts/scan-two.md", "---\ntype: concept\nstatus: stable\nupdated: 2026-01-01\n---\n\n# Two\n\n## Intro\n\nOverview.\n\n## Budget {#sec-budget}\n\nMonthly cloud billing overview.\n")
	writeNote("concepts/scan-three.md", "---\ntype: concept\nstatus: stable\nupdated: 2026-01-01\n---\n\n# Three\n\n## Billing\n\nMonthly cloud billing alert.\n")
	if _, err := records.BuildNotes(ctx, store, cfg, "41.0.0", false, nil); err != nil {
		t.Fatal(err)
	}
	// Remove SQLite cache so retrieve.Query takes the streaming JSONL scan fallback path.
	if err := os.Remove(filepath.Join(store.RootPath(), ".bf/cache/index.sqlite3")); err != nil {
		t.Fatal(err)
	}

	// 1. Strict AND hit excludes partial-only notes.
	andRes, err := retrieve.Query(ctx, store, cfg, retrieve.QueryOptions{Query: "monthly cloud alert"})
	if err != nil || andRes.Engine != "scan" || andRes.Total != 1 || andRes.Items[0].Ref != "concepts/scan-three.md" {
		t.Fatalf("scan strict AND: %+v err=%v", andRes, err)
	}

	// 2. Partial multi-term query relaxes to OR ranked by distinct matching clauses,
	// attributes the matching section anchor, and honors scope filters.
	orRes, err := retrieve.Query(ctx, store, cfg, retrieve.QueryOptions{
		Query:  "monthly cloud missingtoken",
		Scopes: []string{"concepts"},
	})
	if err != nil || orRes.Engine != "scan" || orRes.Total != 3 {
		t.Fatalf("scan OR fallback: %+v err=%v", orRes, err)
	}
	if orRes.Items[2].Ref != "concepts/scan-one.md" {
		t.Fatalf("expected 1-clause match last, got %+v", orRes.Items)
	}
	if orRes.Items[0].Anchor != "sec-budget" && orRes.Items[1].Anchor != "sec-budget" {
		t.Fatalf("expected #sec-budget anchor on concepts/scan-two.md, got %+v", orRes.Items)
	}

	// 3. Single-clause miss returns zero hits.
	missRes, err := retrieve.Query(ctx, store, cfg, retrieve.QueryOptions{Query: "zznonexistent"})
	if err != nil || missRes.Engine != "scan" || missRes.Total != 0 || len(missRes.Items) != 0 {
		t.Fatalf("scan single-clause miss: %+v err=%v", missRes, err)
	}
}
