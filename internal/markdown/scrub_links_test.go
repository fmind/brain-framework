package markdown_test

import (
	"bytes"
	"strings"
	"testing"
	"time"

	"github.com/fmind/brain-framework/v45/internal/markdown"
)

func TestScrubOutOfViewLinks(t *testing.T) {
	t.Parallel()
	raw := `---
type: concept
status: stable
superseded_by: /concepts/private.md
links:
  - /concepts/allowed.md#keep
  - to: /concepts/private.md
    rel: cites
  - to: inbox:m1
    rel: evidence
  - to: secret:s1
    rel: evidence
  - to: sib/concepts/peer.md
    rel: cites
  - https://example.com/ok
---

# Public

Keep [allowed](allowed.md#keep), [self](#local), [url](https://example.com), [mail](inbox:m1), and ![img](img.png).

Scrub [private note](private.md), [bad anchor](allowed.md#dropped), [secret ref](secret:s1), [mail:priv123](secret:s2), [Note: ok](secret:s3), [12:30](secret:s4), [sib](../../sib/concepts/peer.md), and [ref link][rpriv] plus [ref keep][rkeep].

Preserve ` + "`[code](secret:s9)`" + ` and fenced blocks:

` + "```markdown" + `
[fenced](private.md)
` + "```" + `

[rkeep]: inbox:m1
[rpriv]: secret:s99
`
	policy := markdown.ExportLinkPolicy{
		AllowedNotes: map[string]bool{
			"concepts/pub.md":     true,
			"concepts/allowed.md": true,
		},
		AllowedSources: map[string]bool{
			"inbox": true,
		},
		AllowedAnchors: map[string]map[string]bool{
			"concepts/pub.md":     {"local": true},
			"concepts/allowed.md": {"keep": true},
		},
		SiblingRoots: map[string]string{
			"sib": "../../sib",
		},
	}

	gotBytes, err := markdown.ScrubOutOfViewLinks([]byte(raw), "concepts/pub.md", policy)
	if err != nil {
		t.Fatalf("ScrubOutOfViewLinks error: %v", err)
	}
	got := string(gotBytes)

	mustContain := []string{
		"/concepts/allowed.md#keep",
		"inbox:m1",
		"https://example.com/ok",
		"[allowed](allowed.md#keep)",
		"[self](#local)",
		"[url](https://example.com)",
		"[mail](inbox:m1)",
		"![img](img.png)",
		"Scrub private note, bad anchor, secret ref, redacted, Note: ok, 12:30, sib, and ref link plus [ref keep][rkeep].",
		"`[code](secret:s9)`",
		"[fenced](private.md)",
		"[rkeep]: inbox:m1",
	}
	for _, want := range mustContain {
		if !strings.Contains(got, want) {
			t.Errorf("missing expected %q in:\n%s", want, got)
		}
	}

	mustNotContain := []string{
		"superseded_by",
		"[private note](private.md)",
		"secret:s1",
		"secret:s2",
		"mail:priv123",
		"secret:s99",
		"[rpriv]:",
		"../../sib/concepts/peer.md",
		"allowed.md#dropped",
	}
	for _, bad := range mustNotContain {
		if strings.Contains(got, bad) {
			t.Errorf("unexpected leaked %q in:\n%s", bad, got)
		}
	}
}

func TestScrubOutOfViewLinksMultilineAndContainers(t *testing.T) {
	t.Parallel()
	raw := `---
type: concept
status: stable
---

# Public

See [multi
line](private.md) and [dest on
next](
  secret:s1
) plus [kept
multiline](allowed.md#keep) and [filtered record](inbox:excluded).

> Quoted [ref][qref] and [qmulti
> label](private.md).
>
> [qref]: private.md

- List [lref][lref] item.
- [lref]:
  secret:s2
  "secret title"

[mdef]:
  private.md
  "dropped title"

Use [multiline def][mdef] and [keep][kdef].

[kdef]:
  inbox:allowed
`
	policy := markdown.ExportLinkPolicy{
		AllowedNotes: map[string]bool{
			"concepts/pub.md":     true,
			"concepts/allowed.md": true,
		},
		AllowedSources: map[string]bool{
			"inbox": true,
		},
		AllowedAnchors: map[string]map[string]bool{
			"concepts/allowed.md": {"keep": true},
		},
		AllowedRecordRefs: map[string]map[string]bool{
			"inbox": {"inbox:allowed": true},
		},
	}

	gotBytes, err := markdown.ScrubOutOfViewLinks([]byte(raw), "concepts/pub.md", policy)
	if err != nil {
		t.Fatalf("ScrubOutOfViewLinks error: %v", err)
	}
	got := string(gotBytes)

	for _, want := range []string{"multi\nline", "dest on\nnext", "[kept\nmultiline](allowed.md#keep)", "filtered record", "Quoted ref", "List lref item.", "Use multiline def and [keep][kdef].", "inbox:allowed"} {
		if !strings.Contains(got, want) {
			t.Errorf("missing expected %q in:\n%s", want, got)
		}
	}
	for _, bad := range []string{"private.md", "secret:s1", "secret:s2", "inbox:excluded", "[qref]:", "[lref]:", "[mdef]:", "dropped title", "secret title"} {
		if strings.Contains(got, bad) {
			t.Errorf("unexpected leaked %q in:\n%s", bad, got)
		}
	}
}

func TestScrubRecordOutOfViewLinks(t *testing.T) {
	t.Parallel()
	policy := markdown.ExportLinkPolicy{
		AllowedNotes:   map[string]bool{"concepts/pub.md": true},
		AllowedSources: map[string]bool{"inbox": true},
		AllowedAnchors: map[string]map[string]bool{"concepts/pub.md": {"keep": true}},
		AllowedRecordRefs: map[string]map[string]bool{
			"inbox": {"inbox:1": true},
		},
		SiblingRoots: map[string]string{"sib": "../../sib"},
	}
	rec := map[string]any{
		"id":            "1",
		"superseded_by": "concepts/private.md",
		"links": []any{
			map[string]any{"to": "concepts/pub.md", "kind": "note", "anchor": "keep"},
			map[string]any{"to": "concepts/pub.md", "kind": "note", "anchor": "dropped"},
			map[string]any{"to": "concepts/private.md", "kind": "note"},
			map[string]any{"to": "inbox:1", "kind": "record"},
			map[string]any{"to": "inbox:excluded", "kind": "record"},
			map[string]any{"to": "secret:9", "kind": "record"},
			map[string]any{"to": "sib/concepts/peer.md", "kind": "brain"},
			map[string]any{"to": "https://example.com", "kind": "url"},
		},
	}
	if !markdown.ScrubRecordOutOfViewLinks(rec, policy) {
		t.Fatal("expected ScrubRecordOutOfViewLinks to modify rec")
	}
	if _, has := rec["superseded_by"]; has {
		t.Fatalf("expected superseded_by scrubbed: %+v", rec)
	}
	links, _ := rec["links"].([]any)
	if len(links) != 3 {
		t.Fatalf("expected 3 surviving links (pub#keep, inbox:1, https), got %d: %+v", len(links), links)
	}
}

func TestScrubOutOfViewLinksAllFMLinksRemovedAndNoChange(t *testing.T) {
	t.Parallel()
	policy := markdown.ExportLinkPolicy{AllowedNotes: map[string]bool{"concepts/a.md": true}}
	unchanged := []byte("# Plain\n\nKeep [here](#top) and [url](https://example.org).\n")
	got, err := markdown.ScrubOutOfViewLinks(unchanged, "concepts/a.md", policy)
	if err != nil || !bytes.Equal(got, unchanged) {
		t.Fatalf("expected byte-identical unchanged note: err=%v got=%q", err, string(got))
	}

	allDropped := []byte("---\ntitle: Only Secret Links\nlinks:\n  - secret:x1\n---\n\nBody.\n")
	got2, err := markdown.ScrubOutOfViewLinks(allDropped, "concepts/a.md", policy)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if strings.Contains(string(got2), "links:") || strings.Contains(string(got2), "secret:x1") {
		t.Fatalf("expected links key removed: %s", string(got2))
	}
}

func TestScrubOutOfViewLinksAdversarialCommonMarkAndLinearTime(t *testing.T) {
	t.Parallel()
	policy := markdown.ExportLinkPolicy{
		AllowedNotes:   map[string]bool{"concepts/pub.md": true, "concepts/allowed.md": true},
		AllowedSources: map[string]bool{"cal": true},
		AllowedAnchors: map[string]map[string]bool{"concepts/allowed.md": {"keep": true}},
		AllowedRecordRefs: map[string]map[string]bool{
			"cal": {"cal:ok": true},
		},
	}

	raw := `---
type: concept
status: stable
---

# Adversarial

See \` + "`" + ` [escaped tick](private.md) and ` + "`ok`" + `.

Paren title [p1](private.md "see (a") and angle dest [p2](<private(.md>) and [ok](https://example.com "see (") plus [after](private.md) and ).

Nested [outer [inner](private.md)](other.md) and image ![alt [imglink](private.md)](img.png).

Autolinks <secret:s1>, <cal:priv>, and keep <https://example.com>.

Filtered label [cal:priv](cal:priv) and allowed [cal:ok](cal:ok).

- top
  - level2
    - [nested-ref]: secret:s99 "Confidential"

10. item

` + "\t" + `[tab-ref]: private.md

[esc \[label
cont]: private.md
`
	gotBytes, err := markdown.ScrubOutOfViewLinks([]byte(raw), "concepts/pub.md", policy)
	if err != nil {
		t.Fatalf("ScrubOutOfViewLinks: %v", err)
	}
	got := string(gotBytes)
	for _, bad := range []string{"private.md", "private(.md", "other.md", "secret:s1", "secret:s99", "Confidential", "cal:priv", "[nested-ref]:", "[tab-ref]:"} {
		if strings.Contains(got, bad) {
			t.Fatalf("leaked %q in:\n%s", bad, got)
		}
	}
	for _, want := range []string{"[ok](https://example.com \"see (\")", "<https://example.com>", "[cal:ok](cal:ok)", "![alt imglink](img.png)", "Filtered label redacted"} {
		if !strings.Contains(got, want) {
			t.Fatalf("missing expected %q in:\n%s", want, got)
		}
	}
	if err := markdown.VerifyExportedNoteRaw(gotBytes, "concepts/pub.md", policy); err != nil {
		t.Fatalf("VerifyExportedNoteRaw rejected scrubbed note: %v", err)
	}
	if err := markdown.VerifyExportedNoteRaw([]byte("# Unused\n\n[unused]: private.md\n"), "concepts/pub.md", policy); err == nil {
		t.Fatal("expected VerifyExportedNoteRaw to fail closed on unused disallowed ref def")
	}

	// Verify crafted structured memory fields fail closed.
	crafted := map[string]any{
		"superseded_by": "<> secret:s1",
		"links": []any{
			"concepts/pub.md secret:s1",
			"<> secret:s1",
			map[string]any{"to": "concepts/allowed.md#keep", "kind": "note", "anchor": "dropped"},
			map[string]any{"to": "concepts/allowed.md", "kind": "note", "anchor": "keep"},
		},
	}
	if !markdown.ScrubRecordOutOfViewLinks(crafted, policy) {
		t.Fatal("expected crafted memory record modified")
	}
	if _, has := crafted["superseded_by"]; has {
		t.Fatalf("expected crafted superseded_by removed: %+v", crafted)
	}
	if links, _ := crafted["links"].([]any); len(links) != 1 {
		t.Fatalf("expected only 1 valid link surviving, got %+v", links)
	}
	if err := markdown.VerifyExportedRecordLinks(crafted, "memories/cal.jsonl", policy); err != nil {
		t.Fatalf("VerifyExportedRecordLinks failed on scrubbed record: %v", err)
	}
	nonList := map[string]any{"links": "secret:s1"}
	if !markdown.ScrubRecordOutOfViewLinks(nonList, policy) || nonList["links"] != nil {
		t.Fatalf("expected non-array links removed: %+v", nonList)
	}

	// Verify linear-time performance on deeply nested brackets and repeated unclosed titles.
	start := time.Now()
	deep := "# Deep\n\n" + strings.Repeat("[", 2500) + "x" + strings.Repeat("](https://a.example)", 2500) + "\n\n" +
		strings.Repeat("[k]: https://a.example\n\"unclosed\n", 800)
	if _, err := markdown.ScrubOutOfViewLinks([]byte(deep), "concepts/pub.md", policy); err != nil {
		t.Fatalf("ScrubOutOfViewLinks deep: %v", err)
	}
	if elapsed := time.Since(start); elapsed > 2*time.Second {
		t.Fatalf("adversarial scrub took %v (expected linear time)", elapsed)
	}
}
