package bf_test

import (
	"fmt"
	"strings"
	"testing"

	"github.com/fmind/go-claims"
)

var modRecords = claims.Module{
	Slug:        "records",
	Title:       "Records & Ingest",
	Description: "Upsert/snapshot ingestion, removal guards, forgotten tombstones, and duplicate rejection.",
}

func TestClaimRecordsIngestSnapshotAndForgotten(t *testing.T) {
	t.Parallel()
	modRecords.Test(t, claims.Spec{
		ID:          "REC-INGEST",
		Title:       "bf ingest enforces snapshot removal guards and forgotten tombstones",
		Description: "Upsert adds/updates idempotently, snapshot refuses large removals without --allow-removal, and .forgotten tombstones block re-ingestion.",
		Tags:        []string{"records"},
	}, func(c *claims.C) {
		dir := newClaimBrain(c)
		writeBrainFile(c, dir, "bf.yaml", "version: \"0.45\"\nname: specbrain\ntimezone: UTC\nsources:\n  items:\n    description: Items\n", 0o600)

		lines := make([]string, 0, 12)
		for i := range 12 {
			lines = append(lines, fmt.Sprintf(`{"id":"%d","title":"Item %d","text":"Synthetic item %d"}`, i, i, i))
		}
		c.Step("Initial upsert inserts 12 records", func() {
			res := runBF(c, "", strings.Join(lines, "\n")+"\n", nil, "ingest", "items", "--brain", dir, "--json")
			doc := mustJSON(c, res.stdout)
			if res.code != 0 || doc["added"] != float64(12) {
				c.Fatalf("initial upsert failed: code=%d out=%q err=%q", res.code, res.stdout, res.stderr)
			}
		})

		c.Step("Snapshot removing >50% refuses without --allow-removal", func() {
			res := runBF(c, "", `{"id":"0","title":"Item 0"}`+"\n", nil, "ingest", "items", "--brain", dir, "--mode", "snapshot")
			if res.code == 0 || res.stdout != "" {
				c.Fatalf("expected snapshot guard refusal: code=%d out=%q err=%q", res.code, res.stdout, res.stderr)
			}
		})

		c.Step("Pure-append fast path does not bypass .forgotten tombstones", func() {
			writeBrainFile(c, dir, "memories/items.forgotten", "99\n", 0o600)
			res := runBF(c, "", `{"id":"99","title":"Blocked"}`+"\n", nil, "ingest", "items", "--brain", dir, "--json")
			doc := mustJSON(c, res.stdout)
			if res.code != 0 || doc["forgotten"] != float64(1) || doc["added"] != float64(0) {
				c.Fatalf("forgotten tombstone bypassed: %+v", doc)
			}
		})
	})
}
