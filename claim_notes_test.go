package bf_test

import (
	"testing"

	"github.com/fmind/go-claims"
)

var modNotes = claims.Module{
	Slug:        "notes",
	Title:       "Notes Compilation",
	Description: "Incremental Markdown compilation into memories/_notes.jsonl, reserved frontmatter guards, anchors, and schema checks.",
}

func TestClaimNotesIncrementalBuildAndGuards(t *testing.T) {
	t.Parallel()
	modNotes.Test(t, claims.Spec{
		ID:          "NOTE-BUILD",
		Title:       "bf build compiles notes incrementally and rejects reserved frontmatter keys",
		Description: "Unchanged notes reuse compiled JSONL lines across builds, while reserved frontmatter keys like ref or sha256 fail build with exit 1.",
		Tags:        []string{"notes"},
	}, func(c *claims.C) {
		dir := newClaimBrain(c)
		writeBrainFile(c, dir, "concepts/arch.md", "---\ntype: concept\nstatus: stable\ntags: [go]\n---\n\n# Architecture\n\n## Core {#sec-core}\n\nPlain files.\n", 0o644)

		c.Step("Initial build compiles arch.md and reuses welcome.md", func() {
			res := runBF(c, "", "", nil, "build", "--brain", dir, "--json")
			if res.code != 0 {
				c.Fatalf("build failed: %s %s", res.stdout, res.stderr)
			}
			doc := mustJSON(c, res.stdout)
			if doc["built"] != float64(1) || doc["reused"] != float64(1) || doc["total"] != float64(2) {
				c.Fatalf("unexpected build counts: %+v", doc)
			}
		})

		c.Step("Second build reuses both notes without recompiling", func() {
			res := runBF(c, "", "", nil, "build", "--brain", dir, "--json")
			doc := mustJSON(c, res.stdout)
			if res.code != 0 || doc["built"] != float64(0) || doc["reused"] != float64(2) {
				c.Fatalf("expected full reuse: %+v", doc)
			}
		})

		c.Step("Reserved frontmatter key fails bf build report with exit 1", func() {
			writeBrainFile(c, dir, "concepts/bad.md", "---\nref: fake\n---\n\n# Bad\n", 0o644)
			res := runBF(c, "", "", nil, "build", "--brain", dir, "--json")
			if res.code != 1 {
				c.Fatalf("expected exit 1, got %d out=%q err=%q", res.code, res.stdout, res.stderr)
			}
			doc := mustJSON(c, res.stdout)
			ok, _ := doc["ok"].(bool)
			if ok {
				c.Fatalf("expected ok:false report, got %+v", doc)
			}
		})
	})
}
