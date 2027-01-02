package bf_test

import (
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/fmind/go-claims"
)

var modLoops = claims.Module{
	Slug:        "loops",
	Title:       "Loops & State",
	Description: "Nested .bf/state/loops/<name>.json state, isolated execution, exit 10/75 handling, pause/resume/reset/prune, and log filtering.",
}

func TestClaimLoopsExecutionStateAndLogs(t *testing.T) {
	t.Parallel()
	modLoops.Test(t, claims.Spec{
		ID:          "LOOP-LIFECYCLE",
		Title:       "bf run persists nested loop state, redacts secrets, and excludes exit 10/75 from bf logs --errors",
		Description: "Loops run with per-loop locks and nested state files under .bf/state/loops/<name>.json, redact stderr secrets, and keep skipped/deferred exits out of --errors.",
		Tags:        []string{"loops", "security"},
	}, func(c *claims.C) {
		dir := newClaimBrain(c)
		script := "#!/bin/sh\necho \"token=SECRET_LOOP_VALUE_12345\" >&2\nif [ \"$BF_LOOP\" = \"skipper\" ]; then exit 10; fi\nif [ \"$BF_LOOP\" = \"deferrer\" ]; then exit 75; fi\necho '{\"id\":\"l1\",\"title\":\"From loop\"}'\n"
		writeBrainFile(c, dir, "routines/job.sh", script, 0o700)
		jobPath := filepath.Join(dir, "routines/job.sh")
		writeBrainFile(c, dir, "bf.yaml", `version: "0.45"
name: specbrain
timezone: UTC
loops:
  job:
    enabled: true
    home: isolated
    run: ["`+jobPath+`"]
    ingest:
      mode: upsert
  skipper:
    enabled: true
    run: ["`+jobPath+`"]
  deferrer:
    enabled: true
    run: ["`+jobPath+`"]
`, 0o600)

		c.Step("Run job, skipper (exit 10), and deferrer (exit 75)", func() {
			r1 := runBF(c, "", "", nil, "run", "job", "skipper", "deferrer", "--brain", dir)
			if r1.code != 0 {
				c.Fatalf("run failed: code=%d out=%q err=%q", r1.code, r1.stdout, r1.stderr)
			}
			if _, err := os.Stat(filepath.Join(dir, ".bf/state/loops/job.json")); err != nil {
				c.Fatalf("missing nested state file: %v", err)
			}
			logs := runBF(c, "", "", nil, "logs", "--brain", dir, "--errors", "--json")
			doc := mustJSON(c, logs.stdout)
			if logs.code != 0 || doc["total"] != float64(0) || strings.Contains(logs.stdout, "SECRET_LOOP_VALUE_12345") {
				c.Fatalf("expected zero errors and redacted secrets: %+v", doc)
			}
		})

		c.Step("Verify pause, resume, state show, state reset, and state prune", func() {
			if r := runBF(c, "", "", nil, "pause", "job", "--brain", dir, "--for", "1h"); r.code != 0 {
				c.Fatalf("pause failed: %s", r.stderr)
			}
			st := mustJSON(c, runBF(c, "", "", nil, "state", "show", "job", "--brain", dir, "--json").stdout)
			loopSt, _ := st["state"].(map[string]any)
			paused, _ := loopSt["paused"].(bool)
			if !paused {
				c.Fatalf("expected paused=true: %+v", st)
			}
			if r := runBF(c, "", "", nil, "resume", "job", "--brain", dir); r.code != 0 {
				c.Fatalf("resume failed: %s", r.stderr)
			}
			if r := runBF(c, "", "", nil, "state", "reset", "job", "--brain", dir, "--errors"); r.code != 0 {
				c.Fatalf("reset failed: %s", r.stderr)
			}
			if r := runBF(c, "", "", nil, "state", "prune", "--brain", dir, "--dry-run"); r.code != 0 {
				c.Fatalf("prune failed: %s", r.stderr)
			}
		})

		c.Step("Verify bf run --due dispatches matching event-triggered loops", func() {
			writeBrainFile(c, dir, "routines/on-ev.sh", "#!/bin/sh\necho '{\"id\":\"e1\",\"title\":\"Triggered\"}'\n", 0o700)
			evScript := filepath.Join(dir, "routines/on-ev.sh")
			writeBrainFile(c, dir, "bf.yaml", "version: \"0.45\"\nname: specbrain\ntimezone: UTC\nloops:\n  on-ev:\n    enabled: true\n    run: [\""+evScript+"\"]\n    ingest:\n      mode: upsert\n    when:\n      event: custom.ping\n", 0o600)
			if r := runBF(c, "", "", nil, "run", "on-ev", "--brain", dir); r.code != 0 {
				c.Fatalf("initial run failed: %s %s", r.stdout, r.stderr)
			}
			if r := runBF(c, "", "", nil, "emit", "custom.ping", "--brain", dir, "--data", `{"id":"p1"}`); r.code != 0 {
				c.Fatalf("emit failed: %s %s", r.stdout, r.stderr)
			}
			res := runBF(c, "", "", nil, "run", "--due", "--brain", dir, "--json")
			doc := mustJSON(c, res.stdout)
			if res.code != 0 || doc["ran"] != float64(1) {
				c.Fatalf("expected run --due to dispatch event loop: code=%d doc=%+v err=%q", res.code, doc, res.stderr)
			}
		})

		c.Step("Verify bf track seen, decide, and cooldown subcommands", func() {
			if r := runBF(c, "", "", nil, "track", "seen", "on-ev", "--brain", dir, "--add", "item:1", "--hash", "abc"); r.code != 0 {
				c.Fatalf("track seen --add failed: %s", r.stderr)
			}
			if r := runBF(c, "", "", nil, "track", "seen", "on-ev", "--brain", dir, "--check", "item:1", "--hash", "abc"); r.code != 0 {
				c.Fatalf("track seen --check hit failed: %s %s", r.stdout, r.stderr)
			}
			if r := runBF(c, "", "", nil, "track", "seen", "on-ev", "--brain", dir, "--check", "missing"); r.code != 3 {
				c.Fatalf("track seen --check miss should exit 3, got %d", r.code)
			}
			if r := runBF(c, "", "", nil, "track", "decide", "on-ev", "--brain", dir, "--action", "ignore", "--key", "alert:1", "--ref", "item:1"); r.code != 0 {
				c.Fatalf("track decide --action failed: %s", r.stderr)
			}
			if r := runBF(c, "", "", nil, "track", "decide", "on-ev", "--brain", dir, "--check", "item:1"); r.code != 0 {
				c.Fatalf("track decide --check ref hit failed: %s", r.stderr)
			}
			if r := runBF(c, "", "", nil, "track", "decide", "on-ev", "--brain", dir, "--action", "snooze", "--key", "alert:2", "--until", "24h"); r.code != 0 {
				c.Fatalf("track decide --until 24h failed: %s", r.stderr)
			}
			if r := runBF(c, "", "", nil, "track", "decide", "on-ev", "--brain", dir, "--check", "alert:2"); r.code != 0 {
				c.Fatalf("track decide --check snoozed key failed: %s", r.stderr)
			}
			if r := runBF(c, "", "", nil, "track", "cooldown", "on-ev", "--brain", dir, "--set", "cd:1"); r.code != 0 {
				c.Fatalf("track cooldown --set failed: %s", r.stderr)
			}
			if r := runBF(c, "", "", nil, "track", "cooldown", "on-ev", "--brain", dir, "--check", "cd:1", "--window", "1h"); r.code != 0 {
				c.Fatalf("track cooldown --check active failed: %s", r.stderr)
			}
			if r := runBF(c, "", "", nil, "track", "cooldown", "on-ev", "--brain", dir, "--check", "cd:missing", "--window", "1h"); r.code != 3 {
				c.Fatalf("track cooldown --check miss should exit 3, got %d", r.code)
			}
		})
	})
}
