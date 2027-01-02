package bf_test

import (
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/fmind/go-claims"
)

var modRetrieval = claims.Module{
	Slug:        "retrieval",
	Title:       "Retrieval & Views",
	Description: "FTS5 BM25 search with diacritic folding and section anchors, strict --budget batch read, live view isolation, and scrubbed view export.",
}

func TestClaimRetrievalFTSViewsAndBudget(t *testing.T) {
	t.Parallel()
	modRetrieval.Test(t, claims.Spec{
		ID:          "RET-SEARCH-BUDGET",
		Title:       "bf query folds diacritics with section anchors and bf read --budget never overflows",
		Description: "FTS5 search folds Latin diacritics, attributes section anchors, isolates --view scopes, and caps batch text output strictly at --budget bytes.",
		Tags:        []string{"retrieval", "security"},
	}, func(c *claims.C) {
		dir := newClaimBrain(c)
		writeBrainFile(c, dir, "bf.yaml", `version: "0.45"
name: specbrain
timezone: UTC
sources:
  inbox:
    search: exclude
views:
  pub:
    notes: [concepts/pub.md]
    sources: [inbox]
  exportable:
    notes: [concepts/pub.md, concepts/priv.md]
    sources: [inbox]
    export:
      exclude_attrs:
        scope: private
`, 0o600)
		writeBrainFile(c, dir, "concepts/pub.md", "---\ntype: concept\nstatus: stable\ncreated: 2026-01-01\nupdated: 2026-01-01\ndescription: Public note.\nlinks:\n  - /concepts/priv.md\n  - inbox:m1\n---\n\n# Sécurité\n\n## Décision {#sec-dec}\n\nMédéric valide la décision. See [private](priv.md) and [ok](inbox:m1).\n\n## Privé {: scope=private}\n\nHidden detail.\n", 0o644)
		writeBrainFile(c, dir, "concepts/priv.md", "---\ntype: concept\nstatus: stable\ncreated: 2026-01-01\nupdated: 2026-01-01\nscope: private\n---\n\n# Secret\n\nDo not export.\n", 0o644)
		_ = runBF(c, "", `{"id":"m1","title":"Alpha Mail","text":"Urgent alpha mail"}`+"\n", nil, "ingest", "inbox", "--brain", dir)
		if b := runBF(c, "", "", nil, "build", "--brain", dir); b.code != 0 {
			c.Fatalf("build failed: %s %s", b.stdout, b.stderr)
		}

		c.Step("Diacritic-folded FTS5 search hits section anchor", func() {
			doc := mustJSON(c, runBF(c, "", "", nil, "query", "Mederic decision", "--brain", dir, "--json").stdout)
			items, _ := doc["items"].([]any)
			if doc["engine"] != "fts5" || len(items) == 0 {
				c.Fatalf("unexpected query result: %+v", doc)
			}
			top, _ := items[0].(map[string]any)
			if top["ref"] != "concepts/pub.md" || top["anchor"] != "sec-dec" {
				c.Fatalf("unexpected top hit: %+v", top)
			}
		})

		c.Step("View with search: exclude uses scan fallback and blocks live exclude_attrs", func() {
			doc := mustJSON(c, runBF(c, "", "", nil, "query", "alpha", "--brain", dir, "--view", "pub", "--json").stdout)
			if doc["engine"] != "scan" || doc["total"] != float64(1) {
				c.Fatalf("expected scan hit in view pub: %+v", doc)
			}
			bad := runBF(c, "", "", nil, "query", "alpha", "--brain", dir, "--view", "exportable")
			if bad.code != 2 {
				c.Fatalf("expected exit 2 on live exclude_attrs view: code=%d out=%q err=%q", bad.code, bad.stdout, bad.stderr)
			}
		})

		c.Step("Batch read --budget strictly caps total stdout bytes", func() {
			res := runBF(c, "", "", nil, "read", "concepts/pub.md", "concepts/welcome.md", "--brain", dir, "--budget", "256")
			if res.code != 0 || len(res.stdout) > 256 {
				c.Fatalf("budget overflowed: code=%d len=%d out=%q", res.code, len(res.stdout), res.stdout)
			}
		})

		c.Step("bf export scrubs private notes/sections and omits search: exclude", func() {
			dest := filepath.Join(c.TempDir(), "export")
			exp := runBF(c, "", "", nil, "export", "exportable", dest, "--brain", dir)
			if exp.code != 0 {
				c.Fatalf("bf export failed: %s %s", exp.stdout, exp.stderr)
			}
			if _, err := os.Lstat(filepath.Join(dest, "concepts/priv.md")); !os.IsNotExist(err) {
				c.Fatal("private note leaked into exported view")
			}
			pubRaw, _ := os.ReadFile(filepath.Join(dest, "concepts/pub.md"))
			if strings.Contains(string(pubRaw), "Hidden detail") || strings.Contains(string(pubRaw), "priv.md") {
				c.Fatalf("private section or out-of-view link leaked: %s", pubRaw)
			}
			chkExp := runBF(c, "", "", nil, "check", "--strict", "--brain", dest)
			if chkExp.code != 0 {
				c.Fatalf("bf check --strict failed on exported view: code=%d out=%q err=%q", chkExp.code, chkExp.stdout, chkExp.stderr)
			}
			yamlRaw, _ := os.ReadFile(filepath.Join(dest, "bf.yaml"))
			if strings.Contains(string(yamlRaw), "exclude") {
				c.Fatalf("exported bf.yaml retained search: exclude: %s", yamlRaw)
			}
			st := runBF(c, "", "", nil, "doctor", "--brain", dir, "--strict", "--json")
			if st.code != 0 {
				c.Fatalf("doctor --strict failed after view export: code=%d out=%q err=%q", st.code, st.stdout, st.stderr)
			}
		})

		c.Step("Native bf eval evaluates query, read, export_view, and MRR in-process", func() {
			writeBrainFile(c, dir, "evals/cases.yaml", `cases:
  - name: query-decision
    engine: query
    query: Mederic decision
    expect_refs: [concepts/pub.md]
    max_rank: 1
  - name: read-section
    engine: read
    target: concepts/pub.md#sec-dec
    expect_kind: section
    expect_anchor: sec-dec
    expect_refs: [concepts/pub.md]
  - name: export-view-blocks-hidden
    engine: query
    export_view: exportable
    query: Hidden detail
    max_count: 0
  - name: expect-error-live-view
    engine: query
    view: exportable
    query: alpha
    expect_error: views.exportable.export
`, 0o644)
			ev := runBF(c, "", "", nil, "eval", "--brain", dir, "--json")
			doc := mustJSON(c, ev.stdout)
			okFlag, _ := doc["ok"].(bool)
			if ev.code != 0 || !okFlag || doc["passed"] != float64(4) || doc["mrr"] != float64(1) {
				c.Fatalf("unexpected bf eval result: code=%d doc=%+v err=%q", ev.code, doc, ev.stderr)
			}
		})
	})
}
