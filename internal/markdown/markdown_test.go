package markdown_test

import (
	"strings"
	"testing"

	"github.com/fmind/brain-framework/v41/internal/markdown"
)

func TestCompileNoteAndGuards(t *testing.T) {
	t.Parallel()
	raw := `---
type: project
status: active
created: 2026-11-12
updated: 2026-11-15
tags: [launch, web]
description: Launch page.
links:
  - { to: /concepts/policy.md#rules, rel: follows }
---

# Launch site

Inline code ` + "`{#bad?x=1}`" + ` must NOT fail.

## Décision {#decision owner=product}

Ship page ([brief](workspace:brief)) and [policy](../concepts/policy.md#rules). See https://example.com.

- [x] Done task.
- [ ] Open task. {: due=2026-12-31 scope=private}

> ## Ignored blockquote heading
`
	note, err := markdown.CompileNote("projects/launch.md", []byte(raw), nil, true)
	if err != nil {
		t.Fatalf("CompileNote: %v", err)
	}
	if note.Record.Title != "Launch site" {
		t.Fatalf("title = %v", note.Record.Title)
	}
	if !note.AnchorIDs["decision"] || len(note.Sections) != 2 {
		t.Fatalf("unexpected sections: %+v anchors=%v", note.Sections, note.AnchorIDs)
	}
	// 3-byte "---" must return an error, never panic.
	if _, _, _, err := markdown.SplitFrontmatter([]byte("---"), "short.md", true); err == nil {
		t.Fatal("expected frontmatter error for 3-byte ---")
	}
	// Empty ATX heading must not jump StartByte back to 0.
	emptyH, err := markdown.CompileNote("concepts/empty.md", []byte("# Top\n\nIntro.\n\n## \n\nTail.\n"), nil, false)
	if err != nil {
		t.Fatalf("empty heading CompileNote: %v", err)
	}
	if len(emptyH.Sections) == 2 && emptyH.Sections[1].StartByte == 0 {
		t.Fatalf("empty ATX heading StartByte jumped to 0: %+v", emptyH.Sections)
	}
	// Trailing code span on heading must NOT be parsed as anchor attr.
	codeHeading := "# Title `{#not-an-id}`\n"
	ch, err := markdown.CompileNote("concepts/code.md", []byte(codeHeading), nil, false)
	if err != nil {
		t.Fatalf("code heading failed: %v", err)
	}
	if ch.AnchorIDs["not-an-id"] {
		t.Fatal("trailing code span misparsed as anchor ID")
	}
	// Reserved frontmatter rejected.
	if _, err := markdown.CompileNote("concepts/bad.md", []byte("---\nkind: note\n---\n# Bad\n"), nil, false); err == nil {
		t.Fatal("expected reserved key rejection")
	}
	// Legacy prose schemes and leading slash rejected.
	for _, badLink := range []string{
		"[x](bf://concepts/a.md)",
		"[x](/concepts/a.md)",
		"[x](concepts/a.md)",
		"[x](../concepts/a.md?rel=cites)",
		"[x](../concepts/a.md){rel=cites}",
		"[x](../logs/a.jsonl)",
	} {
		if _, err := markdown.CompileNote("projects/bad.md", []byte("# Bad\n\n"+badLink+"\n"), nil, false); err == nil {
			t.Errorf("expected link rejection for %s", badLink)
		}
	}
	// Meta-only fast path.
	meta, err := markdown.CompileNoteMeta("projects/launch.md", []byte(raw), nil)
	if err != nil || meta.Title != "Launch site" {
		t.Fatalf("CompileNoteMeta = %+v err=%v", meta, err)
	}
}

func TestReadFiltersAndSectionExtraction(t *testing.T) {
	t.Parallel()
	raw := `# Guide

Intro paragraph.

## Alpha {#alpha}

See [Policy](../concepts/policy.md) and [Record](issues:1).

### Child

Child detail about sécurité.

## Beta {#beta}

Beta paragraph.
`
	note, err := markdown.CompileNote("projects/guide.md", []byte(raw), nil, false)
	if err != nil {
		t.Fatal(err)
	}
	sec, subs, err := markdown.ExtractSection(note, "alpha", true)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(sec, "See [Policy]") || strings.Contains(sec, "Child detail") {
		t.Fatalf("shallow extract wrong: %q", sec)
	}
	if len(subs) != 1 || subs[0].ID != "child" {
		t.Fatalf("subheadings = %+v", subs)
	}
	lmap := markdown.ExtractLinkMap(note.RawBody)
	if len(lmap) != 2 {
		t.Fatalf("ExtractLinkMap = %+v", lmap)
	}
	stripped := markdown.StripURLs(sec)
	if strings.Contains(stripped, "../concepts/policy.md") || !strings.Contains(stripped, "Policy") {
		t.Fatalf("StripURLs = %q", stripped)
	}
	idText := markdown.ReplaceWithLinkIDs(sec, lmap)
	if !strings.Contains(idText, "[Policy][1]") || !strings.Contains(idText, "[Record][2]") {
		t.Fatalf("ReplaceWithLinkIDs = %q", idText)
	}
	resolved, missing, err := markdown.ResolveLinks(note, "alpha", "1,99", "", nil)
	if err != nil || len(resolved) != 1 || resolved[0].Ref != "concepts/policy.md" || len(missing) != 1 || missing[0] != 99 {
		t.Fatalf("ResolveLinks = %+v missing=%v err=%v", resolved, missing, err)
	}
	filtered, count := markdown.FilterMatchingBlocks(note.RawBody, "securite", 0)
	if count != 1 || !strings.Contains(filtered, "### Child") || !strings.Contains(filtered, "# Guide") || strings.Contains(filtered, "Beta paragraph") {
		t.Fatalf("FilterMatchingBlocks count=%d:\n%s", count, filtered)
	}
}

func TestScrubMarkdownByAttrs(t *testing.T) {
	t.Parallel()
	exclude := map[string][]string{"scope": {"private"}, "category": {"sante"}}
	whole, drop, err := markdown.ScrubMarkdownByAttrs([]byte("---\nscope: private\n---\n# Secret\n"), exclude)
	if err != nil || !drop || whole != nil {
		t.Fatalf("expected whole note drop: drop=%v err=%v", drop, err)
	}
	doc := `---
type: concept
---

# Maison

## Public

Visible line.

- [ ] Buy milk.
- [ ] Doctor visit. {: scope=private category=sante}

## Private {#priv scope=private}

Secret details.
`
	out, drop, err := markdown.ScrubMarkdownByAttrs([]byte(doc), exclude)
	if err != nil || drop {
		t.Fatalf("unexpected drop=%v err=%v", drop, err)
	}
	s := string(out)
	if !strings.Contains(s, "Visible line.") || !strings.Contains(s, "Buy milk.") {
		t.Fatalf("public content removed:\n%s", s)
	}
	if strings.Contains(s, "Doctor visit") || strings.Contains(s, "Secret details") || strings.Contains(s, "## Private") {
		t.Fatalf("private content leaked:\n%s", s)
	}
}
