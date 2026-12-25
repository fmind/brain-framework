package markdown_test

import (
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/fmind/brain-framework/v41/internal/fsx"
	"github.com/fmind/brain-framework/v41/internal/markdown"
)

func TestScrubRelLinkBeforePrivateSectionAndTableAndInlineCode(t *testing.T) {
	t.Parallel()
	raw := []byte(`---
type: concept
status: stable
---

# Workspace

See [other](../projects/other.md).

Inline code ` + "`{scope=private}`" + ` must stay visible.

### Private decisions {#private-items} {: scope=private}

| Topic | Detail |
| --- | --- |
| Secret | Project Alpha 99999 |

### Public table

| ColA | ColB | {: scope=private} |
| --- | --- | --- |
| kept | row | ok |
| dropcell {: scope=private} | hiddenrow | ok |

- Multi para item

  Secret second paragraph {: scope=private}

## After

Public end.
`)
	scrubbed, drop, err := markdown.ScrubMarkdownByAttrs(raw, map[string][]string{"scope": {"private"}})
	if err != nil {
		t.Fatalf("ScrubMarkdownByAttrs failed: %v", err)
	}
	if drop {
		t.Fatal("note should not be dropped completely")
	}
	out := string(scrubbed)
	for _, leak := range []string{"Private decisions", "Project Alpha", "99999", "dropcell", "hiddenrow", "Secret second paragraph", "Multi para item"} {
		if strings.Contains(out, leak) {
			t.Errorf("scrub leaked %q in:\n%s", leak, out)
		}
	}
	for _, keep := range []string{"Inline code `{scope=private}`", "kept", "Public end."} {
		if !strings.Contains(out, keep) {
			t.Errorf("scrub dropped %q in:\n%s", keep, out)
		}
	}
}

func TestScrubFrontmatterNestedAttributes(t *testing.T) {
	t.Parallel()
	raw := []byte("---\ntype: concept\nattributes:\n  scope: private\n---\n\n# Hidden\n")
	_, drop, err := markdown.ScrubMarkdownByAttrs(raw, map[string][]string{"scope": {"private"}})
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if !drop {
		t.Fatal("expected note with frontmatter attributes.scope=private to be dropped")
	}
}

func TestCompileTableWhitespaceAndCitations(t *testing.T) {
	t.Parallel()
	raw := []byte(`---
type: concept
---

# AI Ultra

| Plan | Benefit |
| --- | --- |
| Google Developer Program | Codelabs |
| Genie 3 | À explorer |

- First bullet.
- Second bullet.

Drive ref drive:1abc_def_ghi and code ` + "`mise run drive:diff`" + ` and exact ` + "`drive:1xyz_999`" + `.
`)
	cn, err := markdown.CompileNote("concepts/ultra.md", raw, nil, true)
	if err != nil {
		t.Fatalf("CompileNote: %v", err)
	}
	if strings.Contains(cn.Record.Text, "ProgramCodelabs") || strings.Contains(cn.Record.Text, "3À") {
		t.Fatalf("table cells glued without whitespace: %q", cn.Record.Text)
	}
	if strings.Contains(cn.Record.Text, "bullet.Second") {
		t.Fatalf("tight list bullets concatenated without whitespace: %q", cn.Record.Text)
	}
	if !strings.Contains(cn.Record.Text, "Program") || !strings.Contains(cn.Record.Text, "Codelabs") {
		t.Fatalf("missing table text: %q", cn.Record.Text)
	}
	got := make([]string, 0, len(cn.Citations))
	for _, c := range cn.Citations {
		got = append(got, c[0]+":"+c[1])
	}
	joined := strings.Join(got, ",")
	if !strings.Contains(joined, "drive:1abc_def_ghi") {
		t.Errorf("citation truncated at underscore: got %v", got)
	}
	if !strings.Contains(joined, "drive:1xyz_999") {
		t.Errorf("exact code citation missing: got %v", got)
	}
	if strings.Contains(joined, "drive:diff") {
		t.Errorf("multi-word code span emitted false citation: got %v", got)
	}
}

func TestAuthoredNotesIncludesTopLevelIndex(t *testing.T) {
	t.Parallel()
	dir := t.TempDir()
	if err := os.MkdirAll(filepath.Join(dir, "concepts"), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "concepts/index.md"), []byte("# Concepts\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	store, err := fsx.OpenStore(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = store.Close() }()
	notes, err := markdown.AuthoredNotes(store)
	if err != nil {
		t.Fatal(err)
	}
	found := false
	for _, n := range notes {
		if n == "concepts/index.md" {
			found = true
		}
	}
	if !found {
		t.Fatalf("AuthoredNotes dropped concepts/index.md: got %v", notes)
	}
}

func TestFrontmatterRejectsMistypedKeys(t *testing.T) {
	t.Parallel()
	cases := []string{
		"---\nlinks: not-a-list\n---\n# A\n",
		"---\naliases: 123\n---\n# A\n",
		"---\nstatus: [open]\n---\n# A\n",
		"---\nattributes: wrong\n---\n# A\n",
	}
	for _, raw := range cases {
		if _, err := markdown.CompileNote("concepts/a.md", []byte(raw), nil, false); err == nil {
			t.Errorf("expected error for mistyped frontmatter:\n%s", raw)
		}
	}
}

func TestFilterBlocksKeepsFullLooseList(t *testing.T) {
	t.Parallel()
	raw := "- First item matchword\n\n  Second paragraph of first item\n\n- Second item\n"
	out, _ := markdown.FilterMatchingBlocks(raw, "matchword", 0)
	if !strings.Contains(out, "Second paragraph of first item") {
		t.Fatalf("loose list truncated at blank line: %q", out)
	}
}

func TestScrubCodeBlockStartContainersAndMalformedColonAttrs(t *testing.T) {
	t.Parallel()
	excl := map[string][]string{"scope": {"private"}}

	bq := []byte("---\ntype: concept\n---\n\n# Doc\n\n> ```txt\n> lead code\n> ```\n>\n> ## Private {: scope=private}\n>\n> secret-bq-body\n\nPublic tail.\n")
	out, drop, err := markdown.ScrubMarkdownByAttrs(bq, excl)
	if err != nil || drop {
		t.Fatalf("blockquote scrub err=%v drop=%v", err, drop)
	}
	if strings.Contains(string(out), "secret-bq-body") || !strings.Contains(string(out), "Public tail.") {
		t.Fatalf("blockquote scrub leaked or over-dropped:\n%s", out)
	}

	list := []byte("---\ntype: concept\n---\n\n# Doc\n\n- ```txt\n  secret-list-code\n  ```\n\n  tagged tail {: scope=private}\n\nPublic tail.\n")
	out, drop, err = markdown.ScrubMarkdownByAttrs(list, excl)
	if err != nil || drop {
		t.Fatalf("list scrub err=%v drop=%v", err, drop)
	}
	if strings.Contains(string(out), "secret-list-code") || strings.Contains(string(out), "tagged tail") || !strings.Contains(string(out), "Public tail.") {
		t.Fatalf("list scrub leaked or over-dropped:\n%s", out)
	}

	fn := []byte("---\ntype: concept\n---\n\n# Doc\n\nSee[^1].\n\nPublic tail.\n\n[^1]: ```txt\n    secret-fn-code\n    ```\n\n    secret-fn-tail {: scope=private}\n")
	out, drop, err = markdown.ScrubMarkdownByAttrs(fn, excl)
	if err != nil || drop {
		t.Fatalf("footnote scrub err=%v drop=%v", err, drop)
	}
	if strings.Contains(string(out), "secret-fn-code") || strings.Contains(string(out), "secret-fn-tail") || !strings.Contains(string(out), "Public tail.") {
		t.Fatalf("footnote scrub leaked or over-dropped:\n%s", out)
	}

	for _, bad := range []string{
		"## Sec {: scope = private}",
		"## Sec {: private}",
		"## Sec {: badtok scope=private}",
		"## Sec {: }",
		"Line {: scope=private} {: draft}",
		`## Secret {: scope="private}`,
		`## Secret {: scope='private}`,
		"## Secret{: scope=private}",
		"Line {: scope=private}{: draft}",
	} {
		if _, _, _, err := markdown.SplitTrailingAttrs(bad); err == nil {
			t.Errorf("expected invalid_attr error for %q, got nil", bad)
		}
		doc := []byte("---\ntype: concept\n---\n\n# Doc\n\n" + bad + "\n")
		if _, _, err := markdown.ScrubMarkdownByAttrs(doc, excl); err == nil {
			t.Errorf("expected ScrubMarkdownByAttrs to fail closed on %q", bad)
		}
	}

	// Valid edge-case quotes/apostrophes/braces must still parse and scrub cleanly.
	for _, secret := range []string{
		"## Secret {: scope=private note=don't}\n\nbody-dont\n",
		"## Secret {: scope=private note=a\\\"b}\n\nbody-esc\n",
		"## Don't leak {: scope=private}\n\nbody-title\n",
		"## Quoted {: label=\"a } b\" scope=private}\n\nbody-brace\n",
		"## Escaped {: label=\"a\\\\\" scope=private}\n\nbody-bs\n",
	} {
		doc := []byte("---\ntype: concept\n---\n\n# Doc\n\n" + secret + "\n## Public\n\nkept-tail\n")
		got, drop, err := markdown.ScrubMarkdownByAttrs(doc, excl)
		if err != nil || drop {
			t.Fatalf("valid secret case %q failed: drop=%v err=%v", secret, drop, err)
		}
		if strings.Contains(string(got), "body-") || !strings.Contains(string(got), "kept-tail") {
			t.Fatalf("valid secret case %q leaked or over-dropped:\n%s", secret, got)
		}
	}

	// Nested list item carrying excluded attr must not drop its public parent or sibling.
	nested := []byte("---\ntype: concept\n---\n\n# Doc\n\n- Public parent\n  - Secret child {: scope=private}\n  - Public sibling\n\n- Secret parent {: scope=private}\n  - Hidden child\n")
	got, drop, err := markdown.ScrubMarkdownByAttrs(nested, excl)
	if err != nil || drop {
		t.Fatalf("nested list scrub failed: drop=%v err=%v", drop, err)
	}
	for _, want := range []string{"Public parent", "Public sibling"} {
		if !strings.Contains(string(got), want) {
			t.Fatalf("nested list scrub over-dropped %q:\n%s", want, got)
		}
	}
	for _, leaked := range []string{"Secret child", "Secret parent", "Hidden child"} {
		if strings.Contains(string(got), leaked) {
			t.Fatalf("nested list scrub leaked %q:\n%s", leaked, got)
		}
	}

	// Bare empty fence earlier in the doc must not match an empty fence inside a footnote.
	bare := []byte("---\ntype: concept\n---\n\n# Doc\n\n```\n```\n\nPublic paragraph.\n\nSee[^1].\n\n[^1]:\n    ```\n    ```\n\n    Secret {: scope=private}\n")
	got, drop, err = markdown.ScrubMarkdownByAttrs(bare, excl)
	if err != nil || drop {
		t.Fatalf("bare fence footnote scrub failed: drop=%v err=%v", drop, err)
	}
	if !strings.Contains(string(got), "Public paragraph.") || strings.Contains(string(got), "Secret") {
		t.Fatalf("bare fence footnote scrub wrong span:\n%s", got)
	}

	// Unmatched earlier '{' must not shield a trailing '{: scope=private}' attribute.
	for _, tc := range []string{
		"## Secret {foo {: scope=private}\n\nbody-unmatched\n",
		"## Secret { {: scope=private}\n\nbody-openbrace\n",
		"## Secret {x {: scope=private} {: label=ok}\n\nbody-double\n",
		"Paragraph `{` {: scope=private}\n",
		"Paragraph `foo {bar` {: scope=private}\n",
		"Paragraph [{](https://example.com) {: scope=private}\n",
	} {
		doc := []byte("---\ntype: concept\n---\n\n# Doc\n\n" + tc + "\n## Public\n\nkept-end\n")
		got, drop, err = markdown.ScrubMarkdownByAttrs(doc, excl)
		if err != nil || drop {
			t.Fatalf("unmatched brace case %q failed: drop=%v err=%v", tc, drop, err)
		}
		if strings.Contains(string(got), "Secret") || strings.Contains(string(got), "body-") || strings.Contains(string(got), "Paragraph") || !strings.Contains(string(got), "kept-end") {
			t.Fatalf("unmatched brace case %q leaked or over-dropped:\n%s", tc, got)
		}
	}

	// Tight non-colon attribute blocks immediately after '}' must fail closed.
	for _, bad := range []string{
		"Line {: scope=private}{scope=draft}",
		"Line {: scope=private}{.draft}",
		"Line {: scope=private}{#id}",
		"## Secret {foo=bar{:scope=private}",
		"## Secret {foo={:scope=private}",
		"## Secret {foo={: scope=private}",
		"## Secret {.public{.private}",
		"## Secret {#sec{scope=private}",
	} {
		if _, _, _, err := markdown.SplitTrailingAttrs(bad); err == nil {
			t.Errorf("expected invalid_attr error for tight attr %q, got nil", bad)
		}
		doc := []byte("---\ntype: concept\n---\n\n# Doc\n\n" + bad + "\n")
		if _, _, err := markdown.ScrubMarkdownByAttrs(doc, excl); err == nil {
			t.Errorf("expected ScrubMarkdownByAttrs to fail closed on tight attr %q", bad)
		}
	}

	// Nested list/blockquote empty fences must drop both delimiters without leaving an unclosed fence.
	for _, nestedFence := range []string{
		"- - ```\n    ```\n\n    Secret-nest-list {: scope=private}\n\nPublic tail.\n",
		"- > ```\n  > ```\n\n  Secret-nest-bq {: scope=private}\n\nPublic tail.\n",
	} {
		doc := []byte("---\ntype: concept\n---\n\n# Doc\n\n" + nestedFence)
		got, drop, err = markdown.ScrubMarkdownByAttrs(doc, excl)
		if err != nil || drop {
			t.Fatalf("nested fence case %q failed: drop=%v err=%v", nestedFence, drop, err)
		}
		if strings.Contains(string(got), "```") || strings.Contains(string(got), "Secret-nest") || !strings.Contains(string(got), "Public tail.") {
			t.Fatalf("nested fence case %q left unclosed fence or leaked:\n%s", nestedFence, got)
		}
	}

	// Out-of-order fenced-code footnotes before a trailing public paragraph must drop cleanly without leaking.
	reordered := []byte("---\ntype: concept\n---\n\n# Doc\n\nSee[^b] and [^a].\n\n[^a]:\n    ```txt\n    secret-fn-a\n    ```\n\n    tag-a {: scope=private}\n\n[^b]:\n    ```\n    ```\n\n    secret-fn-b {: scope=private}\n\nTrailing public paragraph.\n")
	got, drop, err = markdown.ScrubMarkdownByAttrs(reordered, excl)
	if err != nil || drop {
		t.Fatalf("reordered footnote scrub failed: drop=%v err=%v", drop, err)
	}
	for _, leak := range []string{"secret-fn-a", "tag-a", "secret-fn-b"} {
		if strings.Contains(string(got), leak) {
			t.Fatalf("reordered footnote scrub leaked %q:\n%s", leak, got)
		}
	}
	if !strings.Contains(string(got), "Trailing public paragraph.") {
		t.Fatalf("reordered footnote scrub dropped trailing public paragraph:\n%s", got)
	}
}
