package bf_test

import (
	"testing"

	"github.com/fmind/go-claims"
)

var modReview = claims.Module{
	Slug:        "review",
	Title:       "Review & Staleness",
	Description: "Note staleness detection, due task reporting, and terminal status exclusion.",
}

func TestClaimReviewStaleAndDueTasks(t *testing.T) {
	t.Parallel()
	modReview.Test(t, claims.Spec{
		ID:          "REV-STALE-DUE",
		Title:       "bf review flags past stale_after notes and overdue tasks while ignoring terminal notes",
		Description: "Active notes past stale_after appear in stale; open tasks carrying {: due=YYYY-MM-DD} appear in --due output; done/archived notes are excluded.",
		Tags:        []string{"review"},
	}, func(c *claims.C) {
		dir := newClaimBrain(c)
		writeBrainFile(c, dir, "concepts/old.md", "---\nstatus: stable\nupdated: 2020-01-01\nstale_after: 30d\n---\n\n# Old Note\n\n- [ ] Rotate keys {: due=2020-02-01}\n", 0o644)
		writeBrainFile(c, dir, "concepts/closed.md", "---\nstatus: deprecated\nupdated: 2020-01-01\nstale_after: 30d\n---\n\n# Deprecated\n\n- [ ] Ignored {: due=2020-02-01}\n", 0o644)
		if b := runBF(c, "", "", nil, "build", "--brain", dir); b.code != 0 {
			c.Fatalf("build failed: %s %s", b.stdout, b.stderr)
		}
		res := runBF(c, "", "", nil, "review", "--brain", dir, "--due", "all", "--json")
		doc := mustJSON(c, res.stdout)
		if res.code != 0 || doc["stale_count"] != float64(1) {
			c.Fatalf("unexpected review result: %+v err=%q", doc, res.stderr)
		}
		due, _ := doc["due_tasks"].([]any)
		if len(due) != 1 {
			c.Fatalf("expected 1 open due task, got %+v", due)
		}
	})
}
