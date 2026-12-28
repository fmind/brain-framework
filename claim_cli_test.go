package bf_test

import (
	"strings"
	"testing"

	"github.com/fmind/go-claims"
)

var modCLI = claims.Module{
	Slug:        "cli",
	Title:       "CLI",
	Description: "Plain text default output, global --json structured envelopes, command-scoped --jsonl and --raw, flag interleaving, color precedence, shell completion, and removed v40 commands.",
}

func TestClaimCLIDefaultsAndErrors(t *testing.T) {
	t.Parallel()
	modCLI.Test(t, claims.Spec{
		ID:          "CLI-ENVELOPE",
		Title:       "Plain text is default on stdout, --json emits structured envelopes, and pre-report errors emit structured JSON to stderr",
		Description: "bf defaults to plain text output for humans and agents; --json emits compact JSON when piped (pretty on TTY). Usage and runtime errors leave stdout empty and emit {" + `"error_code","message"` + "} to stderr under --json or a single sanitized bf: line with optional hint: otherwise.",
		Tags:        []string{"cli", "contract"},
	}, func(c *claims.C) {
		dir := newClaimBrain(c)

		c.Step("Verify plain text default and compact --json envelope on bf status", func() {
			txt := runBF(c, "", "", nil, "status", "--brain", dir, "-v")
			if txt.code != 0 || txt.stderr != "" || !strings.Contains(txt.stdout, "specbrain") {
				c.Fatalf("status text failed: code=%d out=%q stderr=%q", txt.code, txt.stdout, txt.stderr)
			}
			res := runBF(c, "", "", nil, "status", "--brain", dir, "--json")
			if res.code != 0 || res.stderr != "" {
				c.Fatalf("status --json failed: code=%d stderr=%q", res.code, res.stderr)
			}
			doc := mustJSON(c, res.stdout)
			ok, _ := doc["ok"].(bool)
			if !ok || doc["brain"] != "specbrain" || doc["root"] == "" {
				c.Fatalf("unexpected status json: %+v", doc)
			}
			if strings.Count(res.stdout, "\n") != 1 {
				c.Fatalf("expected compact JSON when piped, got %q", res.stdout)
			}
		})

		c.Step("Verify pre-report usage error uses stderr JSON envelope under --json and empty stdout", func() {
			res := runBF(c, "", "", nil, "--brain", dir, "--json", "query")
			if res.code != 2 || res.stdout != "" {
				c.Fatalf("expected exit 2 with empty stdout, got code=%d stdout=%q stderr=%q", res.code, res.stdout, res.stderr)
			}
			errDoc := mustJSON(c, res.stderr)
			if errDoc["error_code"] != "usage_error" {
				c.Fatalf("unexpected error envelope: %+v", errDoc)
			}
		})

		c.Step("Verify default text-mode error emits single sanitized bf: line to stderr", func() {
			res := runBF(c, "", "", nil, "--brain", dir, "query")
			if res.code != 2 || res.stdout != "" || !strings.HasPrefix(res.stderr, "bf: ") {
				c.Fatalf("unexpected text error: code=%d out=%q err=%q", res.code, res.stdout, res.stderr)
			}
		})

		c.Step("Verify cut v40 commands timers and intent are absent", func() {
			for _, cut := range []string{"timers", "intent"} {
				res := runBF(c, "", "", nil, "--brain", dir, cut)
				if res.code == 0 {
					c.Fatalf("cut command %s unexpectedly succeeded", cut)
				}
			}
		})

		c.Step("Verify version, help, completion, and schema commands", func() {
			for _, args := range [][]string{
				{"--version"},
				{"--help"},
				{"completion", "bash"},
				{"schema", "bf"},
				{"schema", "record"},
			} {
				res := runBF(c, "", "", nil, args...)
				if res.code != 0 || strings.TrimSpace(res.stdout) == "" {
					c.Fatalf("bf %v failed: code=%d out=%q err=%q", args, res.code, res.stdout, res.stderr)
				}
			}
		})
	})
}

func TestClaimCLIColorControl(t *testing.T) {
	t.Parallel()
	modCLI.Test(t, claims.Spec{
		ID:          "CLI-COLOR",
		Title:       "Color flags and NO_COLOR disable ANSI escapes reliably",
		Description: "bf honors --no-color, --color=never, and NO_COLOR while permitting explicit --color=always when requested.",
		Tags:        []string{"cli"},
	}, func(c *claims.C) {
		dir := newClaimBrain(c)

		c.Step("Verify NO_COLOR suppresses ANSI escapes", func() {
			res := runBF(c, "", "", map[string]string{"NO_COLOR": "1"}, "status", "--brain", dir)
			if res.code != 0 || strings.Contains(res.stdout, "\x1b[") {
				c.Fatalf("NO_COLOR leaked ANSI: code=%d out=%q", res.code, res.stdout)
			}
		})

		c.Step("Verify --no-color overrides --color=always", func() {
			res := runBF(c, "", "", nil, "status", "--brain", dir, "--color=always", "--no-color")
			if res.code != 0 || strings.Contains(res.stdout, "\x1b[") {
				c.Fatalf("--no-color leaked ANSI: code=%d out=%q", res.code, res.stdout)
			}
		})
	})
}

func TestClaimCLIDoctor(t *testing.T) {
	t.Parallel()
	modCLI.Test(t, claims.Spec{
		ID:          "CLI-DOCTOR",
		Title:       "bf doctor unifies status, check, orphan, and optional eval auditing strictly read-only",
		Description: "bf doctor aggregates loop attention, config/note/memory checks, orphan artifacts, and optional eval/baseline results into one JSON envelope and exits 1 on errors (or warnings with --strict).",
		Tags:        []string{"cli", "health"},
	}, func(c *claims.C) {
		dir := newClaimBrain(c)

		c.Step("Healthy brain passes bf doctor --json", func() {
			res := runBF(c, "", "", nil, "doctor", "--brain", dir, "--json")
			doc := mustJSON(c, res.stdout)
			ok, _ := doc["ok"].(bool)
			if res.code != 0 || !ok || doc["error_count"] != float64(0) {
				c.Fatalf("expected healthy doctor: code=%d doc=%+v err=%q", res.code, doc, res.stderr)
			}
		})

		c.Step("Orphan warning passes default doctor and fails --strict", func() {
			writeBrainFile(c, dir, ".bf/state/loops/orphan.json", "{}\n", 0o600)
			rDef := runBF(c, "", "", nil, "doctor", "--brain", dir, "--json")
			if rDef.code != 0 {
				c.Fatalf("default doctor should pass on warning: code=%d out=%q err=%q", rDef.code, rDef.stdout, rDef.stderr)
			}
			rStrict := runBF(c, "", "", nil, "doctor", "--brain", dir, "--strict")
			if rStrict.code != 1 || !strings.Contains(rStrict.stdout, "doctor failed:") {
				c.Fatalf("strict doctor should fail on warning: code=%d out=%q err=%q", rStrict.code, rStrict.stdout, rStrict.stderr)
			}
		})
	})
}
