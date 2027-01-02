package bf_test

import (
	"strings"
	"testing"

	"github.com/fmind/go-claims"
)

var modConfig = claims.Module{
	Slug:        "config",
	Title:       "Configuration",
	Description: "Strict YAML 1.2 bf.yaml 0.45 validation, view discovery locks, group inheritance, and removed fields.",
}

func TestClaimConfigVersion24AndStrictYAML(t *testing.T) {
	t.Parallel()
	modConfig.Test(t, claims.Spec{
		ID:          "CFG-045-STRICT",
		Title:       "bf rejects unsupported versions, YAML anchors/aliases, and removed fields",
		Description: "bf.yaml must be version \"0.45\" strict YAML 1.2 without anchors, aliases, duplicate keys, gate, allow_intents, network, or top-level view export rules.",
		Tags:        []string{"config", "security"},
	}, func(c *claims.C) {
		dir := newClaimBrain(c)

		cases := []struct {
			name string
			yaml string
		}{
			{"legacy_integer_version", "version: 27\nname: specbrain\n"},
			{"unquoted_float_version", "version: 0.45\nname: specbrain\n"},
			{"wrong_string_version", "version: \"0.44\"\nname: specbrain\n"},
			{"yaml_alias", "version: \"0.45\"\nname: &n specbrain\ndescription: *n\n"},
			{"removed_gate", "version: \"0.45\"\nname: specbrain\nloops:\n  a:\n    run: [/bin/true]\n    gate: [/bin/true]\n"},
			{"removed_allow_intents", "version: \"0.45\"\nname: specbrain\nviews:\n  v:\n    notes: [concepts]\n    allow_intents: true\n"},
			{"removed_network", "version: \"0.45\"\nname: specbrain\nloops:\n  a:\n    run: [/bin/true]\n    network: true\n"},
			{"removed_top_level_exclude_attrs", "version: \"0.45\"\nname: specbrain\nviews:\n  v:\n    notes: [concepts]\n    exclude_attrs:\n      scope: private\n"},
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

		c.Step("Accept valid 0.45 group run, require_network, and debounce inheritance", func() {
			valid := `version: "0.45"
name: specbrain
timezone: UTC
groups:
  workers:
    run: ["true"]
    require_network: true
    debounce: 2s
loops:
  job:
    group: workers
    enabled: true
`
			writeBrainFile(c, dir, "bf.yaml", valid, 0o600)
			res := runBF(c, "", "", nil, "check", "--brain", dir, "--only", "config", "--only", "loops", "--json")
			if res.code != 0 || !strings.Contains(res.stdout, `"ok":true`) {
				c.Fatalf("expected valid 0.45 config: code=%d out=%q err=%q", res.code, res.stdout, res.stderr)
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
		ID:          "CFG-045-FEATURES",
		Title:       "bf 0.45 supports group extends, partial ingest, loop timing, export.source_filters, eval schema, and status grace",
		Description: "Version \"0.45\" configs inherit group defaults via extends, merge partial ingest overrides, accept loop active_hours/debounce, export views with export.source_filters, expose bf schema eval, and support bf status/doctor --min-failures/--failure-grace.",
		Tags:        []string{"config", "retrieval", "loops"},
	}, func(c *claims.C) {
		dir := newClaimBrain(c)
		writeBrainFile(c, dir, "bf.yaml", `version: "0.45"
name: bf045claim
timezone: UTC
sources:
  cal:
    description: Calendar
    search: exclude
views:
  shared:
    sources: [cal]
    export:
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

		c.Step("Validate 0.45 config and loops", func() {
			res := runBF(c, "", "", nil, "check", "--brain", dir, "--only", "config", "--only", "loops", "--json")
			if res.code != 0 || !strings.Contains(res.stdout, `"ok":true`) {
				c.Fatalf("expected valid 0.45 config: code=%d out=%q err=%q", res.code, res.stdout, res.stderr)
			}
		})
		c.Step("Serve embedded eval JSON Schema", func() {
			res := runBF(c, "", "", nil, "schema", "eval")
			if res.code != 0 || !strings.Contains(res.stdout, `"EvalCase"`) {
				c.Fatalf("expected eval schema: code=%d out=%q err=%q", res.code, res.stdout, res.stderr)
			}
		})
		c.Step("Block live query on export.source_filters view and export scrubbed copy", func() {
			live := runBF(c, "", "", nil, "query", "Family", "--brain", dir, "--view", "shared")
			if live.code == 0 {
				c.Fatalf("expected live query on source_filters view to fail, got %s", live.stdout)
			}
			dest := dir + "-shared"
			exp := runBF(c, "", "", nil, "export", "shared", dest, "--brain", dir, "--json")
			if exp.code != 0 || !strings.Contains(exp.stdout, `"ok":true`) {
				c.Fatalf("bf export failed: code=%d out=%q err=%q", exp.code, exp.stdout, exp.stderr)
			}
			q := runBF(c, "", "", nil, "query", "Private", "--brain", dest, "--view", "shared", "--json")
			if q.code != 0 || strings.Contains(q.stdout, `"Private"`) {
				c.Fatalf("expected Private record excluded in exported view: code=%d out=%q", q.code, q.stdout)
			}
		})
		c.Step("Accept bf status and bf doctor grace flags", func() {
			if b := runBF(c, "", "", nil, "build", "--brain", dir); b.code != 0 {
				c.Fatalf("build failed: code=%d out=%q err=%q", b.code, b.stdout, b.stderr)
			}
			res := runBF(c, "", "", nil, "status", "--brain", dir, "--min-failures", "2", "--failure-grace", "48h", "--json")
			if res.code != 0 || !strings.Contains(res.stdout, `"ok":true`) {
				c.Fatalf("status with grace flags failed: code=%d out=%q err=%q", res.code, res.stdout, res.stderr)
			}
			doc := runBF(c, "", "", nil, "doctor", "--brain", dir, "--strict", "--min-failures", "2", "--failure-grace", "48h", "--json")
			if doc.code != 0 || !strings.Contains(doc.stdout, `"ok":true`) {
				c.Fatalf("doctor --strict with grace flags failed: code=%d out=%q err=%q", doc.code, doc.stdout, doc.stderr)
			}
		})
	})
}
