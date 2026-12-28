package markdown_test

import (
	"bytes"
	"strings"
	"testing"

	"github.com/fmind/brain-framework/v44/internal/markdown"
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
	allowedNotes := map[string]bool{
		"concepts/pub.md":     true,
		"concepts/allowed.md": true,
	}
	allowedSources := map[string]bool{
		"inbox": true,
	}
	allowedAnchors := map[string]map[string]bool{
		"concepts/pub.md":     {"local": true},
		"concepts/allowed.md": {"keep": true},
	}
	siblingRoots := map[string]string{
		"sib": "../../sib",
	}

	gotBytes, err := markdown.ScrubOutOfViewLinks([]byte(raw), "concepts/pub.md", allowedNotes, allowedSources, allowedAnchors, siblingRoots)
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

func TestScrubOutOfViewLinksAllFMLinksRemovedAndNoChange(t *testing.T) {
	t.Parallel()
	unchanged := []byte("# Plain\n\nKeep [here](#top) and [url](https://example.org).\n")
	got, err := markdown.ScrubOutOfViewLinks(unchanged, "concepts/a.md", map[string]bool{"concepts/a.md": true}, nil, nil, nil)
	if err != nil || !bytes.Equal(got, unchanged) {
		t.Fatalf("expected byte-identical unchanged note: err=%v got=%q", err, string(got))
	}

	allDropped := []byte("---\ntitle: Only Secret Links\nlinks:\n  - secret:x1\n---\n\nBody.\n")
	got2, err := markdown.ScrubOutOfViewLinks(allDropped, "concepts/a.md", map[string]bool{"concepts/a.md": true}, nil, nil, nil)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if strings.Contains(string(got2), "links:") || strings.Contains(string(got2), "secret:x1") {
		t.Fatalf("expected links key removed: %s", string(got2))
	}
}
