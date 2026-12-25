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

# Foyer

See [other](../projects/other.md).

Inline code ` + "`{scope=private}`" + ` must stay visible.

### Private decisions {#private-items} {: scope=private}

| Dossier | Détail |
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
