package markdown_test

import (
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/fmind/brain-framework/v41/internal/fsx"
	"github.com/fmind/brain-framework/v41/internal/markdown"
)

func TestMarkdownReadFiltersScrubbingAndBundleDiscovery(t *testing.T) {
	t.Parallel()
	dir := filepath.Join(t.TempDir(), "brain")
	if err := os.MkdirAll(filepath.Join(dir, "actions/ship/inputs"), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(filepath.Join(dir, "concepts"), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "actions/ship/index.md"), []byte("# Ship\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "actions/ship/inputs/raw.md"), []byte("# Ignored\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	store, err := fsx.OpenStore(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = store.Close() }()
	notes, err := markdown.AuthoredNotes(store)
	if err != nil || len(notes) != 1 || notes[0] != "actions/ship/index.md" {
		t.Fatalf("AuthoredNotes: %v err=%v", notes, err)
	}

	raw := `---
type: concept
status: stable
aliases: [demo-alias]
---

# Guide

Intro with [Issue](issues:1) and <https://example.org/docs>.

## Public {#pub}

Shared paragraph with secret term.

- Keep bullet
- Drop bullet {: scope=private}

### Child {#child}

Nested text.

## Hidden {: scope=private}

Secret section text.
`
	meta, err := markdown.CompileNoteMeta("concepts/g.md", []byte(raw), nil)
	if err != nil || meta.Title != "Guide" {
		t.Fatalf("CompileNoteMeta: %+v err=%v", meta, err)
	}
	cn, err := markdown.CompileNote("concepts/g.md", []byte(raw), nil, true)
	if err != nil {
		t.Fatal(err)
	}
	shallow, subs, err := markdown.ExtractSection(cn, "pub", true)
	if err != nil || len(subs) != 1 || strings.Contains(shallow, "Nested text") {
		t.Fatalf("ExtractSection shallow: %q subs=%+v err=%v", shallow, subs, err)
	}
	linkMap := markdown.ExtractLinkMap(cn.RawBody)
	if len(linkMap) < 2 {
		t.Fatalf("ExtractLinkMap: %+v", linkMap)
	}
	resolved, missing, err := markdown.ResolveLinks(cn, "all", "1-2,9", "", nil)
	if err != nil || len(resolved) != 2 || len(missing) != 1 {
		t.Fatalf("ResolveLinks: resolved=%+v missing=%v err=%v", resolved, missing, err)
	}
	if got := markdown.StripURLs(cn.RawBody); strings.Contains(got, "(issues:1)") {
		t.Fatalf("StripURLs kept target: %q", got)
	}
	if got := markdown.ReplaceWithLinkIDs(cn.RawBody, linkMap); !strings.Contains(got, "[Issue][1]") {
		t.Fatalf("ReplaceWithLinkIDs: %q", got)
	}
	filtered, cnt := markdown.FilterMatchingBlocks(cn.RawBody, "secret", 1)
	if cnt == 0 || !strings.Contains(filtered, "## Public") {
		t.Fatalf("FilterMatchingBlocks: cnt=%d out=%q", cnt, filtered)
	}
	scrubbed, drop, err := markdown.ScrubMarkdownByAttrs([]byte(raw), map[string][]string{"scope": {"private"}})
	if err != nil || drop || strings.Contains(string(scrubbed), "Drop bullet") || strings.Contains(string(scrubbed), "Secret section") || !strings.Contains(string(scrubbed), "Keep bullet") {
		t.Fatalf("ScrubMarkdownByAttrs: drop=%v err=%v out=%s", drop, err, scrubbed)
	}
}
