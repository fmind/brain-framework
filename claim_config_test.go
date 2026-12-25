package bf_test

import (
	"strings"
	"testing"

	"github.com/fmind/go-claims"
)

var modConfig = claims.Module{
	Slug:        "config",
	Title:       "Configuration",
	Description: "Strict YAML 1.2 bf.yaml v24 validation, view discovery locks, group inheritance, and removed v40 fields.",
}

func TestClaimConfigVersion24AndStrictYAML(t *testing.T) {
	t.Parallel()
	modConfig.Test(t, claims.Spec{
		ID:          "CFG-V24-STRICT",
		Title:       "bf rejects unsupported versions, YAML anchors/aliases, and removed v40 fields",
		Description: "bf.yaml must be version 24 strict YAML 1.2 without anchors, aliases, duplicate keys, gate, gate_timeout, or allow_intents.",
		Tags:        []string{"config", "security"},
	}, func(c *claims.C) {
		dir := newClaimBrain(c)

		cases := []struct {
			name string
			yaml string
		}{
			{"wrong_version", "version: 23\nname: specbrain\n"},
			{"yaml_alias", "version: 24\nname: &n specbrain\ndescription: *n\n"},
			{"removed_gate", "version: 24\nname: specbrain\nloops:\n  a:\n    run: [/bin/true]\n    gate: [/bin/true]\n"},
			{"removed_allow_intents", "version: 24\nname: specbrain\nviews:\n  v:\n    notes: [concepts]\n    allow_intents: true\n"},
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
			valid := `version: 24
name: specbrain
timezone: UTC
groups:
  workers:
    run: ["/bin/true"]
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
