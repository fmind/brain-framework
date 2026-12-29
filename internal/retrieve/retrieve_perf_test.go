package retrieve_test

import (
	"fmt"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
	"time"

	"github.com/fmind/brain-framework/v45/internal/config"
	"github.com/fmind/brain-framework/v45/internal/eval"
	"github.com/fmind/brain-framework/v45/internal/fsx"
	"github.com/fmind/brain-framework/v45/internal/index"
	"github.com/fmind/brain-framework/v45/internal/records"
	"github.com/fmind/brain-framework/v45/internal/retrieve"
	"github.com/fmind/brain-framework/v45/internal/state"
)

func TestReviewSQLiteMatchesJSONLFallback(t *testing.T) {
	t.Parallel()
	ctx := t.Context()
	dir := filepath.Join(t.TempDir(), "brain")
	if _, err := records.InitBrain(ctx, dir, "revpar", "Review parity", "42.0.0"); err != nil {
		t.Fatal(err)
	}
	bfYAML := `version: 27
name: revpar
timezone: UTC
sources:
  mail:
    search: include
  bulk:
    search: exclude
views:
  shared:
    notes: [concepts/a.md]
    sources: [mail]
`
	if err := os.WriteFile(filepath.Join(dir, "bf.yaml"), []byte(bfYAML), 0o600); err != nil {
		t.Fatal(err)
	}
	noteA := `---
type: concept
status: stable
created: 2026-01-01
updated: 2026-01-10
stale_after: 2026-02-01
aliases: ["topic:alpha"]
review_aliases: true
links:
  - to: bulk:b1
    rel: cites
---

# Note A

Links [mail](mail:m1).

- [ ] Task due {: due=2026-01-20}
`
	noteB := `---
type: concept
status: stable
created: 2026-01-01
updated: 2026-01-15
---

# Note B

Mentions [alpha](topic:alpha).
`
	if err := os.WriteFile(filepath.Join(dir, "concepts/a.md"), []byte(noteA), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "concepts/b.md"), []byte(noteB), 0o644); err != nil {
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
	if _, err := records.Ingest(ctx, store, cfg, []byte(`{"id":"m1","title":"New mail","text":"x","updated":"2026-01-18T00:00:00Z"}`+"\n"), records.IngestOptions{Source: "mail", Mode: "upsert"}); err != nil {
		t.Fatal(err)
	}
	if _, err := records.Ingest(ctx, store, cfg, []byte(`{"id":"b1","title":"Excluded bulk","text":"x","updated":"2026-01-19T00:00:00Z","links":[{"to":"concepts/a.md","rel":"evidence"}]}`+"\n"), records.IngestOptions{Source: "bulk", Mode: "upsert"}); err != nil {
		t.Fatal(err)
	}
	if _, err := records.BuildNotes(ctx, store, cfg, "42.0.0", false, nil); err != nil {
		t.Fatal(err)
	}

	now := time.Date(2026, 2, 10, 0, 0, 0, 0, time.UTC)
	sharedView := cfg.Views["shared"]
	cases := []struct {
		name string
		opts retrieve.ReviewOptions
	}{
		{"all", retrieve.ReviewOptions{DueWindow: "all", Now: now}},
		{"ref", retrieve.ReviewOptions{Refs: []string{"concepts/a.md"}, DueWindow: "all", Now: now}},
		{"view", retrieve.ReviewOptions{View: &sharedView, DueWindow: "all", Now: now}},
	}
	sqliteRes := make([]retrieve.ReviewResult, len(cases))
	for i, tc := range cases {
		res, err := retrieve.Review(ctx, store, cfg, tc.opts)
		if err != nil {
			t.Fatalf("%s sqlite Review: %v", tc.name, err)
		}
		sqliteRes[i] = res
	}
	// Remove SQLite cache to force JSONL fallback and verify exact parity.
	if err := os.Remove(store.Abs(index.CacheRel)); err != nil {
		t.Fatal(err)
	}
	for i, tc := range cases {
		jsonlRes, err := retrieve.Review(ctx, store, cfg, tc.opts)
		if err != nil {
			t.Fatalf("%s jsonl Review: %v", tc.name, err)
		}
		if !reflect.DeepEqual(sqliteRes[i], jsonlRes) {
			t.Fatalf("%s parity mismatch:\nsqlite=%+v\njsonl=%+v", tc.name, sqliteRes[i], jsonlRes)
		}
	}
}

func TestLogsMtimeEarlyStop(t *testing.T) {
	t.Parallel()
	ctx := t.Context()
	dir := filepath.Join(t.TempDir(), "brain")
	if _, err := records.InitBrain(ctx, dir, "logperf", "Log early stop", "42.0.0"); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "bf.yaml"), []byte("version: 27\nname: logperf\ntimezone: UTC\nloops:\n  old:\n    run: [\"/bin/true\"]\n  new:\n    run: [\"/bin/true\"]\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	logsDir := filepath.Join(dir, "logs")
	if err := os.MkdirAll(logsDir, 0o700); err != nil {
		t.Fatal(err)
	}
	oldPath := filepath.Join(logsDir, "old.jsonl")
	newPath := filepath.Join(logsDir, "new.jsonl")
	oldLine := `{"time":"2026-01-01T10:00:00Z","severity":"INFO","message":"old1"}` + "\n"
	newLines := `{"time":"2026-06-01T10:00:00Z","severity":"INFO","message":"new1"}` + "\n" +
		`{"time":"2026-06-01T10:01:00Z","severity":"INFO","message":"new2"}` + "\n" +
		`{"time":"2026-06-01T10:02:00Z","severity":"INFO","message":"new3"}` + "\n"
	if err := os.WriteFile(oldPath, []byte(oldLine), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(newPath, []byte(newLines), 0o600); err != nil {
		t.Fatal(err)
	}
	oldT := time.Date(2026, 1, 1, 10, 0, 5, 0, time.UTC)
	newT := time.Date(2026, 6, 1, 10, 2, 5, 0, time.UTC)
	_ = os.Chtimes(oldPath, oldT, oldT)
	_ = os.Chtimes(newPath, newT, newT)

	store, err := fsx.OpenStore(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = store.Close() }()
	cfg, err := config.Load(store)
	if err != nil {
		t.Fatal(err)
	}
	res, err := state.ReadLogs(store, cfg.Name, state.LogsOptions{Limit: 2})
	if err != nil {
		t.Fatalf("ReadLogs: %v", err)
	}
	if !res.Truncated || res.Total != nil || res.Count != 2 {
		t.Fatalf("expected truncated count=2 nil total, got %+v", res)
	}
	if res.Items[0].Message != "new2" || res.Items[1].Message != "new3" {
		t.Fatalf("unexpected items: %+v", res.Items)
	}
	// --since cutoff skips old.jsonl cleanly.
	resSince, err := state.ReadLogs(store, cfg.Name, state.LogsOptions{Since: "2026-05-01", Limit: 10})
	if err != nil || resSince.Count != 3 || resSince.Truncated || resSince.Total == nil || *resSince.Total != 3 {
		t.Fatalf("unexpected --since result: %+v err=%v", resSince, err)
	}
}

func TestScanFallbackParallelAndLazyScoring(t *testing.T) {
	t.Parallel()
	ctx := t.Context()
	dir := filepath.Join(t.TempDir(), "brain")
	if _, err := records.InitBrain(ctx, dir, "scanperf", "Scan parallel", "42.0.0"); err != nil {
		t.Fatal(err)
	}
	bfYAML := `version: 27
name: scanperf
timezone: UTC
sources:
  mail:
    search: include
  bulk1:
    search: exclude
  bulk2:
    search: exclude
  bulk3:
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
	cfg, err := config.Load(store)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := records.Ingest(ctx, store, cfg, []byte(`{"id":"m1","title":"Réseau Architecture","text":"Plan réseau global.","tags":["infra"],"updated":"2026-03-01T00:00:00Z"}`+"\n"), records.IngestOptions{Source: "mail", Mode: "upsert"}); err != nil {
		t.Fatal(err)
	}
	if _, err := records.Ingest(ctx, store, cfg, []byte(`{"id":"b1","title":"Unrelated Log","text":"No match here at all.","updated":"2026-03-02T00:00:00Z"}`+"\n"), records.IngestOptions{Source: "bulk1", Mode: "upsert"}); err != nil {
		t.Fatal(err)
	}
	if _, err := records.Ingest(ctx, store, cfg, []byte(`{"id":"b2","title":"System Review","text":"Exact phrase alpha beta here.","updated":"2026-03-03T00:00:00Z"}`+"\n"), records.IngestOptions{Source: "bulk2", Mode: "upsert"}); err != nil {
		t.Fatal(err)
	}
	if _, err := records.Ingest(ctx, store, cfg, []byte(`{"id":"b3","title":"Architecture Notes","text":"Deep arch design notes for beta alpha.","updated":"2026-03-04T00:00:00Z"}`+"\n"), records.IngestOptions{Source: "bulk3", Mode: "upsert"}); err != nil {
		t.Fatal(err)
	}
	if _, err := records.BuildNotes(ctx, store, cfg, "42.0.0", false, nil); err != nil {
		t.Fatal(err)
	}

	cases := []struct {
		name      string
		query     string
		wantRefs  []string
		wantScore float64
	}{
		{"single-diacritic-folded", "reseau", []string{"mail:m1"}, 11},
		{"phrase-exact", `"alpha beta"`, []string{"bulk2:b2"}, 1},
		{"prefix-multi-bucket", "arch*", []string{"bulk3:b3", "mail:m1"}, 11},
		{"multi-clause-or-fallback", "reseau alpha", []string{"mail:m1", "bulk3:b3", "bulk2:b2"}, 11},
		{"multi-clause-full-miss", "zzmissing1 zzmissing2", nil, 0},
		{"word-boundary-no-false-positive", "arc", nil, 0},
	}
	for _, tc := range cases {
		res, err := retrieve.Query(ctx, store, cfg, retrieve.QueryOptions{
			Query:      tc.query,
			AllSources: true,
			Limit:      10,
		})
		if err != nil {
			t.Fatalf("%s: Query error: %v", tc.name, err)
		}
		if res.Engine != "scan" {
			t.Fatalf("%s: expected engine=scan, got %q", tc.name, res.Engine)
		}
		gotRefs := make([]string, len(res.Items))
		for i, it := range res.Items {
			gotRefs[i] = it.Ref
		}
		if len(tc.wantRefs) == 0 {
			if len(gotRefs) != 0 {
				t.Fatalf("%s: expected no hits, got %v", tc.name, gotRefs)
			}
			continue
		}
		if !reflect.DeepEqual(gotRefs, tc.wantRefs) {
			t.Fatalf("%s: refs mismatch: got %v want %v", tc.name, gotRefs, tc.wantRefs)
		}
		if res.Items[0].Score != tc.wantScore {
			t.Fatalf("%s: top score mismatch: got %v want %v", tc.name, res.Items[0].Score, tc.wantScore)
		}
	}
}

func TestEvalWorkerPoolPrimaryAndExportView(t *testing.T) {
	t.Parallel()
	ctx := t.Context()
	dir := filepath.Join(t.TempDir(), "brain")
	if _, err := records.InitBrain(ctx, dir, "pooltest", "Eval pool", "42.0.0"); err != nil {
		t.Fatal(err)
	}
	bfYAML := `version: 27
name: pooltest
timezone: UTC
sources:
  mail:
    search: include
views:
  shared:
    notes: [concepts/pub.md]
    sources: [mail]
    export:
      exclude_attrs:
        scope: private
`
	if err := os.WriteFile(filepath.Join(dir, "bf.yaml"), []byte(bfYAML), 0o600); err != nil {
		t.Fatal(err)
	}
	note := "---\ntype: concept\nstatus: stable\ncreated: 2026-01-01\nupdated: 2026-01-02\n---\n\n# Shared\n\nPublicMarker.\n\n## Secret {: scope=private}\n\nHiddenMarker.\n"
	if err := os.WriteFile(filepath.Join(dir, "concepts/pub.md"), []byte(note), 0o644); err != nil {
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
	if _, err := records.Ingest(ctx, store, cfg, []byte(`{"id":"m1","title":"Pool Mail","text":"MailMarker body."}`+"\n"), records.IngestOptions{Source: "mail", Mode: "upsert"}); err != nil {
		t.Fatal(err)
	}
	if _, err := records.BuildNotes(ctx, store, cfg, "42.0.0", false, nil); err != nil {
		t.Fatal(err)
	}
	var b strings.Builder
	b.WriteString("cases:\n")
	for i := range 6 {
		fmt.Fprintf(&b, "  - name: pri-q-%d\n    engine: query\n    query: PublicMarker\n    expect_refs: [concepts/pub.md]\n    max_rank: 1\n", i)
		fmt.Fprintf(&b, "  - name: pri-r-%d\n    engine: read\n    target: mail:m1\n    expect_refs: [mail:m1]\n", i)
		fmt.Fprintf(&b, "  - name: view-q-%d\n    engine: query\n    export_view: shared\n    query: HiddenMarker\n    max_count: 0\n", i)
		fmt.Fprintf(&b, "  - name: view-r-%d\n    engine: read\n    export_view: shared\n    target: concepts/pub.md\n    expect_refs: [concepts/pub.md]\n", i)
	}
	if _, err := fsx.WriteAtomic(store.Root(), "evals/cases.yaml", []byte(b.String()), 0o644, false); err != nil {
		t.Fatal(err)
	}
	res, err := eval.Run(ctx, store, cfg, eval.Options{
		Workers: 4,
		Version: "45.0.0",
	})
	if err != nil {
		t.Fatalf("Eval error: %v", err)
	}
	if !res.OK || res.Passed != 24 || res.Failed != 0 {
		t.Fatalf("unexpected EvalResult: %+v", res)
	}
}
