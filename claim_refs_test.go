package bf_test

import (
	"testing"

	"github.com/fmind/go-claims"
)

var modRefs = claims.Module{
	Slug:        "refs",
	Title:       "Links & References",
	Description: "Bidirectional link queries (--links-to and --links-from), anchor validation, and link-ID readouts.",
}

func TestClaimRefsBidirectionalAndCheck(t *testing.T) {
	t.Parallel()
	modRefs.Test(t, claims.Spec{
		ID:          "REF-BIDIRECTIONAL",
		Title:       "bf query supports --links-to and --links-from and bf check catches broken anchors",
		Description: "Links between notes and memory records resolve symmetrically via --links-to and --links-from; broken anchors fail bf check.",
		Tags:        []string{"refs", "retrieval"},
	}, func(c *claims.C) {
		dir := newClaimBrain(c)
		writeBrainFile(c, dir, "bf.yaml", "version: \"0.45\"\nname: specbrain\ntimezone: UTC\nsources:\n  issues:\n    description: Issues\n", 0o600)
		in := runBF(c, "", `{"id":"42","title":"Bug 42","text":"Fix anchor"}`+"\n", nil, "ingest", "issues", "--brain", dir)
		if in.code != 0 {
			c.Fatalf("ingest failed: %s %s", in.stdout, in.stderr)
		}
		writeBrainFile(c, dir, "concepts/spec.md", "# Spec\n\n## Details {#sec-det}\n\nTracks [bug](issues:42).\n", 0o644)
		if b := runBF(c, "", "", nil, "build", "--brain", dir); b.code != 0 {
			c.Fatalf("build failed: %s %s", b.stdout, b.stderr)
		}

		c.Step("Verify --links-to finds citing note and --links-from finds target record", func() {
			to := mustJSON(c, runBF(c, "", "", nil, "query", "--brain", dir, "--links-to", "issues:42", "--json").stdout)
			from := mustJSON(c, runBF(c, "", "", nil, "query", "--brain", dir, "--links-from", "concepts/spec.md", "--json").stdout)
			if to["total"] != float64(1) || from["total"] != float64(1) {
				c.Fatalf("links mismatch: to=%+v from=%+v", to, from)
			}
		})

		c.Step("Verify --links resolves 1-based link IDs", func() {
			res := runBF(c, "", "", nil, "read", "concepts/spec.md", "--brain", dir, "--links", "1", "--json")
			doc := mustJSON(c, res.stdout)
			if res.code != 0 || doc["kind"] != "links" {
				c.Fatalf("read --links failed: %+v", doc)
			}
		})

		c.Step("Verify broken anchor fails bf check", func() {
			writeBrainFile(c, dir, "concepts/broken.md", "# Broken\n\nSee [missing](spec.md#nope).\n", 0o644)
			_ = runBF(c, "", "", nil, "build", "--brain", dir)
			chk := runBF(c, "", "", nil, "check", "--brain", dir)
			if chk.code != 1 {
				c.Fatalf("expected check exit 1 on broken anchor, got %d out=%q", chk.code, chk.stdout)
			}
		})
	})
}
