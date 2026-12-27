package retrieve_test

import (
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/fmind/brain-framework/v43/internal/config"
	"github.com/fmind/brain-framework/v43/internal/fsx"
	"github.com/fmind/brain-framework/v43/internal/records"
	"github.com/fmind/brain-framework/v43/internal/retrieve"
)

func setupEvalBrain(t *testing.T) (*fsx.Store, *config.Config) {
	t.Helper()
	dir := t.TempDir()
	write := func(rel, body string, mode os.FileMode) {
		p := filepath.Join(dir, filepath.FromSlash(rel))
		if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(p, []byte(body), mode); err != nil {
			t.Fatal(err)
		}
	}
	write("bf.yaml", `version: 26
name: evalbrain
timezone: UTC
sources:
  inbox:
    search: exclude
  absent:
    search: include
views:
  pub:
    notes: [concepts/pub.md]
    sources: [inbox]
    exclude_attrs:
      scope: private
`, 0o600)
	write("concepts/pub.md", "---\ntype: concept\nstatus: stable\ncreated: 2026-01-01\nupdated: 2026-01-01\n---\n\n# Security\n\n## Decision {#dec}\n\nAlpha launch policy confirmed.\n\n## Hidden {: scope=private}\n\nSecretOnlyToken.\n", 0o644)
	write("concepts/priv.md", "---\nscope: private\n---\n\n# Private Note\n\nDoNotExport.\n", 0o644)

	store, err := fsx.OpenStore(dir)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = store.Close() })
	cfg, err := config.Load(store)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := records.BuildNotes(t.Context(), store, cfg, "42.0.0", false, nil); err != nil {
		t.Fatal(err)
	}
	if _, err := records.Ingest(t.Context(), store, cfg, []byte(`{"id":"m1","title":"Inbox Alert","text":"Urgent alpha alert"}`+"\n"), records.IngestOptions{
		Source: "inbox",
		Mode:   "upsert",
	}); err != nil {
		t.Fatal(err)
	}
	return store, cfg
}

func TestEvalPassingCasesAndMRR(t *testing.T) {
	t.Parallel()
	store, cfg := setupEvalBrain(t)
	casesYAML := `cases:
  - name: query-top-hit
    engine: query
    query: Alpha launch policy
    expect_refs: [concepts/pub.md]
    expect_text: [Security]
    forbid_sources: [inbox]
    max_rank: 1
  - name: read-section
    engine: read
    query: concepts/pub.md#dec
    expect_kind: section
    expect_anchor: dec
    expect_refs: [concepts/pub.md]
    expect_text: [confirmed]
  - name: export-view-blocks-private
    engine: query
    export_view: pub
    query: SecretOnlyToken
    max_count: 0
  - name: export-view-includes-inbox
    engine: query
    export_view: pub
    query: Urgent alpha
    expect_refs: [inbox:m1]
    expect_sources: [inbox]
  - name: expect-error-live-exclude-attrs
    engine: query
    view: pub
    query: alpha
    expect_error: exclude_attrs
  - name: skip-absent-source
    engine: query
    scope: absent
    query: anything
    min_count: 1
  - name: skip-absent-read
    engine: read
    query: absent:x1
    expect_refs: [absent:x1]
  - name: zero-hit-query
    engine: query
    query: zznomatchtoken
    max_count: 0
`
	if _, err := fsx.WriteAtomic(store.Root(), "evals/cases.yaml", []byte(casesYAML), 0o644, false); err != nil {
		t.Fatal(err)
	}

	res, err := retrieve.Eval(t.Context(), store, cfg, retrieve.EvalOptions{
		AllowMissingMemories: true,
		Version:              "42.0.0",
	})
	if err != nil {
		t.Fatalf("Eval error: %v", err)
	}
	if !res.OK || res.Passed != 6 || res.Failed != 0 || res.Skipped != 2 || res.MRR != 1.0 {
		t.Fatalf("unexpected EvalResult: %+v", res)
	}
}

func TestEvalFailuresAndMRRCountsMissedLexical(t *testing.T) {
	t.Parallel()
	store, cfg := setupEvalBrain(t)
	casesYAML := `cases:
  - name: pass-hit
    engine: query
    query: Alpha launch policy
    expect_refs: [concepts/pub.md]
    max_rank: 1
  - name: miss-hit
    engine: query
    query: Alpha launch policy
    expect_refs: [concepts/priv.md]
    max_rank: 1
  - name: unexpected-success-when-error-expected
    engine: read
    query: concepts/pub.md
    expect_error: not found
`
	if _, err := fsx.WriteAtomic(store.Root(), "evals/cases.yaml", []byte(casesYAML), 0o644, false); err != nil {
		t.Fatal(err)
	}
	res, err := retrieve.Eval(t.Context(), store, cfg, retrieve.EvalOptions{Version: "42.0.0"})
	if err != nil {
		t.Fatalf("Eval error: %v", err)
	}
	if res.OK || res.Passed != 1 || res.Failed != 2 || res.MRR != 0.5 {
		t.Fatalf("unexpected failure EvalResult: %+v", res)
	}
}

func TestLoadEvalCasesValidationErrors(t *testing.T) {
	t.Parallel()
	store, _ := setupEvalBrain(t)
	bad := []struct {
		name string
		body string
	}{
		{"unknown_top_key", "cases: []\nextra: true\n"},
		{"empty_cases", "cases: []\n"},
		{"unknown_case_key", "cases:\n  - name: a\n    engine: query\n    bogus: 1\n"},
		{"duplicate_name", "cases:\n  - name: a\n    engine: query\n  - name: a\n    engine: query\n"},
		{"bad_engine", "cases:\n  - name: a\n    engine: grep\n"},
		{"read_empty_query", "cases:\n  - name: a\n    engine: read\n    query: \"\"\n"},
		{"both_view_and_export", "cases:\n  - name: a\n    engine: query\n    view: pub\n    export_view: pub\n"},
	}
	for _, tc := range bad {
		if _, err := fsx.WriteAtomic(store.Root(), "evals/bad.yaml", []byte(tc.body), 0o644, false); err != nil {
			t.Fatal(err)
		}
		if _, err := retrieve.LoadEvalCases(store, "evals/bad.yaml"); err == nil {
			t.Errorf("%s: expected validation error, got nil", tc.name)
		}
	}
	if _, err := retrieve.LoadEvalCases(store, "../outside.yaml"); err == nil || !strings.Contains(err.Error(), "invalid eval file path") {
		t.Errorf("expected path escape error, got %v", err)
	}
}

func TestEvalBaselineCreateRegressionRankDropAndCommonMRR(t *testing.T) {
	t.Parallel()
	store, cfg := setupEvalBrain(t)
	if _, err := retrieve.Eval(t.Context(), store, cfg, retrieve.EvalOptions{UpdateBaseline: true}); err == nil || !strings.Contains(err.Error(), "--baseline") {
		t.Fatalf("expected --update-baseline without --baseline error, got %v", err)
	}

	casesV1 := `cases:
  - name: hit-alpha
    engine: query
    query: Alpha launch policy
    expect_refs: [concepts/pub.md]
    max_rank: 2
  - name: read-sec
    engine: read
    query: concepts/pub.md#dec
    expect_refs: [concepts/pub.md]
`
	if _, err := fsx.WriteAtomic(store.Root(), "evals/cases.yaml", []byte(casesV1), 0o644, false); err != nil {
		t.Fatal(err)
	}
	baseRel := ".bf/state/eval-baseline.json"
	res1, err := retrieve.Eval(t.Context(), store, cfg, retrieve.EvalOptions{
		Version:        "42.0.0",
		BaselinePath:   baseRel,
		UpdateBaseline: true,
	})
	if err != nil || !res1.OK || res1.Baseline == nil || !res1.Baseline.Updated || res1.Baseline.Exists {
		t.Fatalf("initial baseline creation failed: %+v err=%v", res1, err)
	}

	// Regression: case fails -> flagged in Regressions, baseline not overwritten.
	casesFail := `cases:
  - name: hit-alpha
    engine: query
    query: Alpha launch policy
    expect_refs: [concepts/priv.md]
    max_rank: 2
`
	if _, err := fsx.WriteAtomic(store.Root(), "evals/cases.yaml", []byte(casesFail), 0o644, false); err != nil {
		t.Fatal(err)
	}
	resFail, err := retrieve.Eval(t.Context(), store, cfg, retrieve.EvalOptions{
		Version:        "42.0.0",
		BaselinePath:   baseRel,
		UpdateBaseline: true,
	})
	if err != nil || resFail.OK || resFail.Baseline == nil || !resFail.Baseline.Exists || resFail.Baseline.Updated {
		t.Fatalf("expected regression without update: %+v err=%v", resFail, err)
	}
	if len(resFail.Baseline.Regressions) != 1 || resFail.Baseline.Regressions[0] != "hit-alpha" || !resFail.Baseline.MRRDropped {
		t.Fatalf("unexpected regression diff: %+v", resFail.Baseline)
	}

	// Rank drop + common-case MRR drop when a new passing case is added.
	absBase := filepath.Join(t.TempDir(), "abs-baseline.json")
	if _, err := fsx.WriteAtomic(store.Root(), "evals/cases.yaml", []byte(`cases:
  - name: hit-alpha
    engine: query
    query: Alpha launch policy
    expect_refs: [concepts/pub.md]
    max_rank: 3
  - name: extra-pass
    engine: query
    query: Alpha launch policy
    expect_refs: [concepts/pub.md]
    max_rank: 1
`), 0o644, false); err != nil {
		t.Fatal(err)
	}
	fakeBase := `{"ok":true,"mrr":1.0,"cases":[{"name":"hit-alpha","engine":"query","ok":true,"scored":true,"rank":{"concepts/pub.md":1}}]}`
	if err := os.WriteFile(absBase, []byte(fakeBase), 0o600); err != nil {
		t.Fatal(err)
	}
	// Inject a higher-ranked note match for hit-alpha? Instead test fake baseline rank=0 vs cur rank=1,
	// or set fake baseline rank=1 and check equal clean update succeeds.
	resClean, err := retrieve.Eval(t.Context(), store, cfg, retrieve.EvalOptions{
		Version:        "42.0.0",
		BaselinePath:   absBase,
		UpdateBaseline: true,
	})
	if err != nil || !resClean.OK || resClean.Baseline == nil || !resClean.Baseline.Updated || resClean.Baseline.CommonCases != 1 {
		t.Fatalf("expected clean ratchet update on abs baseline: %+v err=%v", resClean, err)
	}

	// Test rank drop explicitly via baseline claiming rank=0? No, ranks are >=1: add a competing note to demote hit-alpha to rank #2.
	if err := os.WriteFile(absBase, []byte(`{"ok":true,"mrr":1.0,"cases":[{"name":"hit-alpha","engine":"query","ok":true,"scored":true,"rank":{"concepts/pub.md":1}},{"name":"removed-case","engine":"query","ok":true,"scored":true,"rank":{"concepts/pub.md":1}}]}`), 0o600); err != nil {
		t.Fatal(err)
	}
	competing := "---\ntype: concept\nstatus: stable\ncreated: 2026-01-01\nupdated: 2026-01-02\ntitle: Alpha launch policy\n---\n\n# Alpha launch policy\n\nAlpha launch policy Alpha launch policy Alpha launch policy.\n"
	if _, err := fsx.WriteAtomic(store.Root(), "concepts/aaa-alpha.md", []byte(competing), 0o644, false); err != nil {
		t.Fatal(err)
	}
	if _, err := records.BuildNotes(t.Context(), store, cfg, "42.0.0", false, nil); err != nil {
		t.Fatal(err)
	}
	resDrop, err := retrieve.Eval(t.Context(), store, cfg, retrieve.EvalOptions{
		Version:        "42.0.0",
		BaselinePath:   absBase,
		UpdateBaseline: true,
	})
	if err != nil || resDrop.Baseline == nil || resDrop.Baseline.Updated || len(resDrop.Baseline.RankDrops) != 1 || !resDrop.Baseline.MRRDropped {
		t.Fatalf("expected rank drop + common MRR drop without update: %+v err=%v", resDrop.Baseline, err)
	}

	// Reject symlink baseline path.
	symBase := filepath.Join(t.TempDir(), "sym-baseline.json")
	if err := os.Symlink(absBase, symBase); err != nil {
		t.Fatal(err)
	}
	if _, err := retrieve.Eval(t.Context(), store, cfg, retrieve.EvalOptions{BaselinePath: symBase}); err == nil {
		t.Fatal("expected symlink baseline rejection")
	}

	// Missing baseline with failing case populates NewFailures.
	missingBase := filepath.Join(t.TempDir(), "missing-baseline.json")
	if _, err := fsx.WriteAtomic(store.Root(), "evals/cases.yaml", []byte(`cases:
  - name: fail-without-baseline
    engine: query
    query: Alpha launch policy
    expect_refs: [concepts/priv.md]
    max_rank: 1
`), 0o644, false); err != nil {
		t.Fatal(err)
	}
	resMissing, err := retrieve.Eval(t.Context(), store, cfg, retrieve.EvalOptions{
		Version:      "42.0.0",
		BaselinePath: missingBase,
	})
	if err != nil || resMissing.OK || resMissing.Baseline == nil || resMissing.Baseline.Exists {
		t.Fatalf("expected missing baseline result: %+v err=%v", resMissing, err)
	}
	if len(resMissing.Baseline.NewFailures) != 1 || resMissing.Baseline.NewFailures[0] != "fail-without-baseline" || len(resMissing.Baseline.Regressions) != 0 {
		t.Fatalf("expected fail-without-baseline in NewFailures, got %+v", resMissing.Baseline)
	}
}
