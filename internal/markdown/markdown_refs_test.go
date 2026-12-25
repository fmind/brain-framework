package markdown_test

import (
	"strings"
	"testing"

	"github.com/fmind/brain-framework/v41/internal/markdown"
	"github.com/fmind/brain-framework/v41/internal/model"
)

func TestMarkdownRefsAliasesAndProvenance(t *testing.T) {
	t.Parallel()
	if markdown.NoteRole("concepts/a.md") != "flat" || markdown.NoteRole("actions/x/index.md") != "bundle" || markdown.NoteRole("logs/a.jsonl") != "" {
		t.Fatal("NoteRole mismatch")
	}
	if !markdown.IsAllowedNotePath("concepts/a.md") || markdown.IsAllowedNotePath("../x.md") {
		t.Fatal("IsAllowedNotePath mismatch")
	}
	if !markdown.IsCrossBrainNotePath("concepts/a.md") || markdown.IsCrossBrainNotePath("memories/_notes.jsonl") {
		t.Fatal("IsCrossBrainNotePath mismatch")
	}
	if !markdown.IsPrivateDotSegment(".bf") || markdown.IsPrivateDotSegment("concepts") {
		t.Fatal("IsPrivateDotSegment mismatch")
	}
	if !markdown.IsPrivateDotSegment(".git") || !markdown.IsPrivateDotSegment(".env") || markdown.IsPrivateDotSegment(".hidden") {
		t.Fatal("expected private dot segments matched")
	}
	if !markdown.IsActionIOPath("actions/a/inputs/x") || markdown.IsActionIOPath("actions/a/index.md") {
		t.Fatal("IsActionIOPath mismatch")
	}
	if got := markdown.AliasVariants("urn:example:1"); len(got) != 1 || got[0] != "urn:example:1" {
		t.Fatalf("AliasVariants mismatch: %v", got)
	}
	rec := model.Record{Entity: "urn:r:1", Aliases: []string{"a", "b"}}
	if len(rec.CombinedAliases()) != 3 {
		t.Fatal("CombinedAliases mismatch")
	}
	if prob := markdown.RecordLinkProblem(model.Link{To: "", Kind: "note"}); prob == "" {
		t.Fatal("expected RecordLinkProblem on empty to")
	}
	note := `---
type: concept
status: deprecated
superseded_by: concepts/new.md
created: 2026-01-01
updated: 2026-01-02
links:
  - to: /concepts/new.md#sec
    rel: superseded-by
---

See note[^1] and code:

    indented code line

[^1]: Footnote referencing [item](issues:1).
`
	cn, err := markdown.CompileNote("concepts/old.md", []byte(note), nil, true)
	if err != nil {
		t.Fatalf("CompileNote footnote failed: %v", err)
	}
	if cn.Record.SupersededBy != "concepts/new.md" {
		t.Fatalf("unexpected superseded_by: %+v", cn.Record)
	}

	rich := `---
type: concept
status: stable
---

# Title

Intro paragraph with ` + "`[code](https://ignored.example)`" + ` and <https://example.org/auto>.

- [ ] ` + strings.Repeat("longword ", 80) + `

## Sub {: owner="team a" flag=true}

` + "```go\n" + `// [code-fence](https://ignored-fence.example)` + "\n```\n" + `

Body under sub.
`
	cr, err := markdown.CompileNote("concepts/rich.md", []byte(rich), nil, true)
	if err != nil {
		t.Fatalf("CompileNote rich failed: %v", err)
	}
	shallow, skipped, err := markdown.ExtractSection(cr, "", true)
	if err != nil || !strings.Contains(shallow, "Intro paragraph") || strings.Contains(shallow, "Body under sub") || len(skipped) != 1 {
		t.Fatalf("ExtractSection shallow: %q skipped=%+v err=%v", shallow, skipped, err)
	}
	stripped := markdown.StripURLs(cr.RawBody)
	if !strings.Contains(stripped, "`[code](https://ignored.example)`") || strings.Contains(stripped, "<https://example.org/auto>") {
		t.Fatalf("StripURLs mismatch: %q", stripped)
	}
	special := `---
type: concept
status: stable
resource: https://example.org/one
review_after: 2026-09-01
entity: urn:test:special
aliases: [sp-1, sp-2]
tags: [alpha, beta]
---
# Special
`
	if _, err := markdown.CompileNote("concepts/special.md", []byte(special), nil, true); err != nil {
		t.Fatalf("CompileNote special failed: %v", err)
	}
}

func TestScrubMarkdownBypassesAndAttrs(t *testing.T) {
	t.Parallel()
	// 1. Typed bool/int/float in frontmatter match exclude_attrs.
	for _, fm := range []string{
		"---\nprivate: true\n---\n# Secret\n",
		"---\nlevel: 3\n---\n# Secret\n",
		"---\nscore: 1.5\n---\n# Secret\n",
		"---\nflags: [true]\n---\n# Secret\n",
	} {
		if _, drop, err := markdown.ScrubMarkdownByAttrs([]byte(fm), map[string][]string{
			"private": {"true"}, "level": {"3"}, "score": {"1.5"}, "flags": {"true"},
		}); err != nil || !drop {
			t.Fatalf("typed frontmatter bypass for %q: drop=%v err=%v", fm, drop, err)
		}
	}
	// 2. Soft/hard line break and table cell separation.
	tbl := "line1\nline2 {scope=private}\n\n| cell | {scope=private} |\n| --- | --- |\n| pub | ok |\n"
	out, drop, err := markdown.ScrubMarkdownByAttrs([]byte(tbl), map[string][]string{"scope": {"private"}})
	if err != nil || drop || strings.Contains(string(out), "line2") || strings.Contains(string(out), "cell") {
		t.Fatalf("table/linebreak bypass: drop=%v err=%v out=%q", drop, err, out)
	}
	// 3. Unclosed fence inside nested list must not disable scrubbing to EOF.
	nested := "- item\n  ```txt\n  unclosed\n\n## Secret {: scope=private}\n\nLeak body.\n"
	out, drop, err = markdown.ScrubMarkdownByAttrs([]byte(nested), map[string][]string{"scope": {"private"}})
	if err != nil || drop || strings.Contains(string(out), "Leak body.") {
		t.Fatalf("unclosed nested fence bypass: drop=%v err=%v out=%q", drop, err, out)
	}
	// 4. Blockquoted heading drops its full subtree.
	bq := "> ## Hidden {: scope=private}\n>\n> BQ secret body.\n>\n> ## Public\n>\n> Keep BQ.\n"
	out, drop, err = markdown.ScrubMarkdownByAttrs([]byte(bq), map[string][]string{"scope": {"private"}})
	if err != nil || drop || strings.Contains(string(out), "BQ secret body.") || !strings.Contains(string(out), "Keep BQ.") {
		t.Fatalf("blockquoted heading bypass: drop=%v err=%v out=%q", drop, err, out)
	}
	// 5. class= and .cls merge instead of overwriting.
	attrs, err := markdown.ParseAttrTokens("class=private .hl")
	if err != nil || !markdown.AttrsMatch(attrs.Meta, map[string][]string{"class": {"private"}}) || !strings.Contains(attrs.Meta["class"], "hl") {
		t.Fatalf("ParseAttrTokens merge failed: %+v err=%v", attrs, err)
	}
	// 6. Multi-paragraph footnote drops all paragraphs.
	fn := "Ref[^1].\n\n[^1]: First secret paragraph. {: scope=private}\n\n    Second secret paragraph.\n"
	out, drop, err = markdown.ScrubMarkdownByAttrs([]byte(fn), map[string][]string{"scope": {"private"}})
	if err != nil || drop || strings.Contains(string(out), "Second secret paragraph.") {
		t.Fatalf("multi-paragraph footnote bypass: drop=%v err=%v out=%q", drop, err, out)
	}
	// 7. Nested brackets and ref-style links in StripURLs / ReplaceWithLinkIDs.
	refMD := "See [a [b]](https://example.org/1) and [Ref Label][r1].\n\n[r1]: https://example.org/2\n"
	stripped := markdown.StripURLs(refMD)
	if strings.Contains(stripped, "example.org") || !strings.Contains(stripped, "a [b]") || !strings.Contains(stripped, "Ref Label") {
		t.Fatalf("StripURLs nested/ref mismatch: %q", stripped)
	}
	// 8. Empty fence and malformed attr.
	src := "## Secret {: scope=private}\n\nMust drop.\n\n## Empty Fence\n\n```\n```\n\n## Public\n\nKeep me.\n"
	out, drop, err = markdown.ScrubMarkdownByAttrs([]byte(src), map[string][]string{"scope": {"private"}})
	if err != nil || drop || strings.Contains(string(out), "Must drop.") || !strings.Contains(string(out), "Keep me.") {
		t.Fatalf("empty fence masked private section:\n%s", out)
	}
	if _, _, err := markdown.ScrubMarkdownByAttrs([]byte("## Bad {: scope=private badtok}\n\nText.\n"), map[string][]string{"scope": {"private"}}); err == nil {
		t.Fatal("expected malformed trailing attribute to fail closed")
	}
}
