package bf_test

import (
	"strings"
	"testing"

	"github.com/fmind/go-claims"
)

var modConfig = claims.Module{
	Slug:        "config",
	Title:       "Configuration",
	Description: "Strict YAML 1.2 bf.yaml v26 validation, view discovery locks, group inheritance, and removed v40 fields.",
}

func TestClaimConfigVersion24AndStrictYAML(t *testing.T) {
	t.Parallel()
	modConfig.Test(t, claims.Spec{
		ID:          "CFG-V24-STRICT",
		Title:       "bf rejects unsupported versions, YAML anchors/aliases, and removed v40 fields",
		Description: "bf.yaml must be version 26 strict YAML 1.2 without anchors, aliases, duplicate keys, gate, gate_timeout, or allow_intents.",
		Tags:        []string{"config", "security"},
	}, func(c *claims.C) {
		dir := newClaimBrain(c)

		cases := []struct {
			name string
			yaml string
		}{
			{"wrong_version_23", "version: 23\nname: specbrain\n"},
			{"wrong_version_25", "version: 25\nname: specbrain\n"},
			{"yaml_alias", "version: 26\nname: &n specbrain\ndescription: *n\n"},
			{"removed_gate", "version: 26\nname: specbrain\nloops:\n  a:\n    run: [/bin/true]\n    gate: [/bin/true]\n"},
			{"removed_allow_intents", "version: 26\nname: specbrain\nviews:\n  v:\n    notes: [concepts]\n    allow_intents: true\n"},
		}
		for _, tc := range cases {
			c.Step("Reject "+tc.name, func() {
				writeBrainFile(c, dir, "bf.yaml", tc.yaml, 0o600)
				res := runBF(c, "", "", nil, "check", "--brain", dir)
				if res.code == 0 {
					c.Fatalf("expected failure for %s, got ok=%s", tc.name, res.stdout)
				}
			})
		}

		c.Step("Accept valid v24 group run and debounce inheritance", func() {
			valid := `version: 26
name: specbrain
timezone: UTC
groups:
  workers:
    run: ["true"]
    debounce: 2s
loops:
  job:
    group: workers
    enabled: true
`
			writeBrainFile(c, dir, "bf.yaml", valid, 0o600)
			res := runBF(c, "", "", nil, "check", "--brain", dir, "--only", "config", "--only", "loops", "--json")
			if res.code != 0 || !strings.Contains(res.stdout, `"ok":true`) {
				c.Fatalf("expected valid v24 config: code=%d out=%q err=%q", res.code, res.stdout, res.stderr)
			}
		})
	})
}

func TestClaimConfigViewDiscoveryLock(t *testing.T) {
	t.Parallel()
	modConfig.Test(t, claims.Spec{
		ID:          "CFG-VIEW-LOCK",
		Title:       "BF_VIEW locks brain discovery fail-closed",
		Description: "When BF_VIEW is set, attempting to override to a different brain root via --brain fails closed.",
		Tags:        []string{"config", "security"},
	}, func(c *claims.C) {
		dirA := newClaimBrain(c)
		dirB := newClaimBrain(c)
		res := runBF(c, dirA, "", map[string]string{"BF_BRAIN": dirA, "BF_VIEW": "pub"}, "status", "--brain", dirB)
		if res.code == 0 {
			c.Fatalf("expected BF_VIEW brain lock failure, got %s", res.stdout)
		}
	})
}

func TestClaimConfigV26FeaturesAndEvalSchema(t *testing.T) {
	t.Parallel()
	modConfig.Test(t, claims.Spec{
		ID:          "CFG-V26-FEATURES",
		Title:       "bf v26 supports group extends, partial ingest, loop timing, source_filters export, eval schema, and status grace",
		Description: "Version 26 configs inherit group defaults via extends, merge partial ingest overrides, accept loop active_hours/debounce, export source_filters views, expose bf schema eval, and support bf status --min-failures/--failure-grace.",
		Tags:        []string{"config", "retrieval", "loops"},
	}, func(c *claims.C) {
		dir := newClaimBrain(c)
		writeBrainFile(c, dir, "bf.yaml", `version: 26
name: v26claim
timezone: UTC
sources:
  cal:
    description: Calendar
    search: exclude
views:
  shared:
    sources: [cal]
    source_filters:
      cal:
        attributes.calendar: family
groups:
  base:
    run: ["true"]
    ingest:
      mode: snapshot
      rolling: true
  child:
    extends: base
    ingest:
      search: exclude
loops:
  job:
    group: child
    active_hours: "07:00-22:00"
    debounce: 10s
    when: 1h
`, 0o600)
		writeBrainFile(c, dir, "memories/cal.jsonl",
			`{"id":"1","ref":"cal:1","source":"cal","kind":"memory","title":"Family","created":"2026-12-01T09:00:00Z","updated":"2026-12-01T09:00:00Z","text":"ok","attributes":{"calendar":"family"}}`+"\n"+
				`{"id":"2","ref":"cal:2","source":"cal","kind":"memory","title":"Private","created":"2026-12-01T09:00:00Z","updated":"2026-12-01T09:00:00Z","text":"no","attributes":{"calendar":"private"}}`+"\n",
			0o600,
		)

		c.Step("Validate v26 config and loops", func() {
			res := runBF(c, "", "", nil, "check", "--brain", dir, "--only", "config", "--only", "loops", "--json")
			if res.code != 0 || !strings.Contains(res.stdout, `"ok":true`) {
				c.Fatalf("expected valid v26 config: code=%d out=%q err=%q", res.code, res.stdout, res.stderr)
			}
		})
		c.Step("Serve embedded eval JSON Schema", func() {
			res := runBF(c, "", "", nil, "schema", "eval")
			if res.code != 0 || !strings.Contains(res.stdout, `"EvalCase"`) {
				c.Fatalf("expected eval schema: code=%d out=%q err=%q", res.code, res.stdout, res.stderr)
			}
		})
		c.Step("Block live query on source_filters view and export scrubbed copy", func() {
			live := runBF(c, "", "", nil, "query", "Family", "--brain", dir, "--view", "shared")
			if live.code == 0 {
				c.Fatalf("expected live query on source_filters view to fail, got %s", live.stdout)
			}
			dest := dir + "-shared"
			exp := runBF(c, "", "", nil, "view", "export", "shared", dest, "--brain", dir, "--json")
			if exp.code != 0 || !strings.Contains(exp.stdout, `"ok":true`) {
				c.Fatalf("view export failed: code=%d out=%q err=%q", exp.code, exp.stdout, exp.stderr)
			}
			q := runBF(c, "", "", nil, "query", "Private", "--brain", dest, "--view", "shared", "--json")
			if q.code != 0 || strings.Contains(q.stdout, `"Private"`) {
				c.Fatalf("expected Private record excluded in exported view: code=%d out=%q", q.code, q.stdout)
			}
		})
		c.Step("Accept bf status grace flags", func() {
			if b := runBF(c, "", "", nil, "build", "--brain", dir); b.code != 0 {
				c.Fatalf("build failed: code=%d out=%q err=%q", b.code, b.stdout, b.stderr)
			}
			res := runBF(c, "", "", nil, "status", "--brain", dir, "--check", "--min-failures", "2", "--failure-grace", "48h", "--json")
			if res.code != 0 || !strings.Contains(res.stdout, `"ok":true`) {
				c.Fatalf("status with grace flags failed: code=%d out=%q err=%q", res.code, res.stdout, res.stderr)
			}
		})
	})
}
