package retrieve_test

import (
	"context"
	"path/filepath"
	"strings"
	"testing"

	"github.com/fmind/brain-framework/v41/internal/config"
	"github.com/fmind/brain-framework/v41/internal/fsx"
	"github.com/fmind/brain-framework/v41/internal/records"
	"github.com/fmind/brain-framework/v41/internal/retrieve"
)

func TestQuerySnippetUsesPlainSectionTextWithoutRawMarkdownLinks(t *testing.T) {
	t.Parallel()
	ctx := context.Background()
	dir := filepath.Join(t.TempDir(), "brain")
	if _, err := records.InitBrain(ctx, dir, "snipbrain", "Snippet test.", "41.0.0"); err != nil {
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
	note := `---
type: concept
status: stable
---

# Operations

## Monthly report {#monthly-report}

Northwind Consulting request ([September request](mail-archive:0000000000000001)) stays tracked next to AcmeCorp billing rules.

## Later section {#later-section}

AcmeCorp billing summary.
`
	if _, err := fsx.WriteAtomic(store.Root(), "concepts/ops.md", []byte(note), fsx.FileModeDefault, false); err != nil {
		t.Fatal(err)
	}
	if bres, err := records.BuildNotes(ctx, store, cfg, "41.0.0", false, nil); err != nil || !bres.OK {
		t.Fatalf("BuildNotes: %+v err=%v", bres, err)
	}
	res, err := retrieve.Query(ctx, store, cfg, retrieve.QueryOptions{
		Query: "AcmeCorp billing",
		Limit: 5,
	})
	if err != nil {
		t.Fatalf("Query: %v", err)
	}
	if len(res.Items) == 0 {
		t.Fatalf("expected hit: %+v", res)
	}
	item := res.Items[0]
	if item.Anchor != "monthly-report" {
		t.Fatalf("expected earliest matching anchor #monthly-report, got #%s", item.Anchor)
	}
	if strings.Contains(item.Snippet, "mail-archive:") {
		t.Fatalf("snippet leaked raw markdown link target: %q", item.Snippet)
	}
	if !strings.Contains(item.Snippet, "AcmeCorp") {
		t.Fatalf("snippet missing expected plain text: %q", item.Snippet)
	}
}
