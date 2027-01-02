package config_test

import (
	"bytes"
	"encoding/json/v2"
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/google/jsonschema-go/jsonschema"

	"github.com/fmind/brain-framework/internal/config"
	"github.com/fmind/brain-framework/internal/fsx"
	"github.com/fmind/brain-framework/internal/yaml12"
)

func TestParseYAML12Strict(t *testing.T) {
	t.Parallel()
	val, err := yaml12.ParseObjectStrict([]byte("flag: on\noffword: off\nno_word: no\nreal_bool: true\nnum: 42\nleadzero: 010\n"), "test")
	if err != nil {
		t.Fatal(err)
	}
	if val["flag"] != "on" || val["offword"] != "off" || val["no_word"] != "no" {
		t.Fatalf("YAML 1.1 words coerced: %+v", val)
	}
	if val["leadzero"] != int64(10) {
		t.Fatalf("YAML 1.2 leading zero parsed wrong: %#v", val["leadzero"])
	}
	if b, ok := val["real_bool"].(bool); !ok || !b {
		t.Fatalf("real_bool = %#v", val["real_bool"])
	}
	bad := []string{
		"a: &anc 1\nb: *anc\n",
		"a: 1\na: 2\n",
		"a: {<<: {}}\n",
		"x: .nan\n",
		"---\na: 1\n---\nb: 2\n",
		"a: &a [1, 2]\nb: [*a, *a, *a, *a]\n",
	}
	for _, raw := range bad {
		if _, err := yaml12.ParseObjectStrict([]byte(raw), "bad"); err == nil {
			t.Errorf("expected error for %q", raw)
		}
	}
}

func TestConfigV24GroupInheritanceAndCuts(t *testing.T) {
	t.Parallel()
	raw := `
version: "0.45"
name: demo
timezone: Europe/Paris
concurrency:
  agents: 2
groups:
  agent:
    pool: agents
    timeout: 15m
    active_hours: "07:00-21:00"
    debounce: 30s
    require_network: true
    run: [agents/run.py, "{{loop}}"]
    env_from: [API_KEY]
    home: isolated
loops:
  ops:
    group: agent
    when:
      - name: daily
        cron: "0 8 * * *"
        max_delay: 2h
      - event:
          kind: records.ingested
          where:
            source:
              in: [gcp-errors]
  chat:
    group: agent
    mode: daemon
    emit: loop.message
`
	cfg, err := config.ParseBytes([]byte(raw))
	if err != nil {
		t.Fatalf("ParseBytes: %v", err)
	}
	ops := cfg.Loops["ops"]
	if ops.Pool != "agents" || ops.Timeout != 15*time.Minute || ops.Home != "isolated" || !ops.RequireNetwork {
		t.Fatalf("unexpected ops inheritance: %+v", ops)
	}
	if len(ops.Run) != 2 || ops.Run[0] != "agents/run.py" {
		t.Fatalf("ops did not inherit group run: %+v", ops.Run)
	}
	if len(ops.Events) != 1 || ops.Events[0].Debounce != 30*time.Second || ops.Events[0].ActiveHours != "07:00-21:00" {
		t.Fatalf("ops event did not inherit debounce/active_hours: %+v", ops.Events)
	}
	if len(ops.Schedules) != 1 || ops.Schedules[0].Name != "daily" || ops.Schedules[0].ActiveHours != "07:00-21:00" {
		t.Fatalf("ops schedule mismatch: %+v", ops.Schedules)
	}
	chat := cfg.Loops["chat"]
	if chat.Mode != "daemon" || len(chat.Run) != 2 || chat.Pool != "" || chat.Timeout != 0 {
		t.Fatalf("unexpected daemon inheritance: %+v", chat)
	}
	// Removed fields, missing run:, dual source declarations, invalid cron, and unsupported/unquoted versions must fail closed.
	rejected := []string{
		"version: 26\nname: demo\n",
		"version: 27\nname: demo\n",
		"version: 0.45\nname: demo\n",
		"version: \"0.44\"\nname: demo\n",
		"version: \"0.45\"\nname: demo\nwatch:\n  network_probe: [true]\n",
		"version: \"0.45\"\nname: demo\nloops:\n  a:\n    run: [/bin/true]\n    network: true\n",
		"version: \"0.45\"\nname: demo\nviews:\n  v:\n    notes: [concepts]\n    exclude_attrs:\n      scope: private\n",
		"version: \"0.45\"\nname: demo\nsources:\n  dup:\n    search: include\nloops:\n  dup:\n    run: [/bin/true]\n    ingest: upsert\n",
		"version: \"0.45\"\nname: demo\nloops:\n  a:\n    run: [/bin/true]\n    when: \"0 25 * * *\"\n",
		"version: \"0.45\"\nname: demo\nloops:\n  a:\n    run: [/bin/true]\n    when: \"@dayly\"\n",
		"version: \"0.45\"\nname: demo\nloops:\n  a:\n    run: [/bin/true]\n    when:\n      - every: 5m\n        max_delay: 1m\n",
		"version: \"0.45\"\nname: demo\nloops:\n  a:\n    run: [/bin/true]\n    gate: [echo, hi]\n",
		"version: \"0.45\"\nname: demo\nviews:\n  v:\n    notes: [concepts]\n    allow_intents: [x.y]\n",
		"version: \"0.45\"\nname: demo\nenv:\n  LD_PRELOAD: /x\n",
		"version: \"0.45\"\nname: demo\nenv:\n  BF_BRAIN: /x\n",
		"version: \"0.45\"\nname: demo\nloops:\n  notes:\n    run: [/bin/true]\n    ingest: upsert\n",
		"version: \"0.45\"\nname: demo\nloops:\n  a:\n    run: [/bin/true]\n    ingest: {}\n",
		"version: \"0.45\"\nname: demo\nloops:\n  a:\n    run: [/bin/true]\n    window: {}\n",
		"version: \"0.45\"\nname: demo\nloops:\n  a:\n    run: [/bin/true]\n    when:\n      - event:\n          where:\n            \"bad key\": 1\n",
		"version: \"0.45\"\nname: demo\nloops:\n  a:\n    run: [/bin/true]\n    when:\n      - event:\n          where:\n            source:\n              in: [[nested]]\n",
		"version: \"0.45\"\nname: demo\nloops:\n  a:\n    ingest: upsert\n",
	}
	for _, y := range rejected {
		if _, err := config.ParseBytes([]byte(y)); err == nil {
			t.Errorf("expected rejection for:\n%s", y)
		}
	}
	// ingest: false is allowed alongside emit: so loops can opt out of group ingest.
	optOutYAML := `
version: "0.45"
name: demo
groups:
  g:
    run: [/bin/true]
    ingest: upsert
loops:
  pub:
    group: g
    args: [hello]
    ingest: false
    emit: pub.done
`
	if cfg2, err := config.ParseBytes([]byte(optOutYAML)); err != nil || cfg2.Loops["pub"].Ingest != nil || cfg2.Loops["pub"].Emit != "pub.done" || len(cfg2.Loops["pub"].Run) != 2 {
		t.Fatalf("expected ingest: false with emit: and args: allowed: %+v err=%v", cfg2, err)
	}
}

func TestValidateLoopExecutablePOSIXOnly(t *testing.T) {
	t.Parallel()
	dir := t.TempDir()
	if err := os.MkdirAll(filepath.Join(dir, "bin"), 0o755); err != nil {
		t.Fatal(err)
	}
	exe := filepath.Join(dir, "bin/tool")
	if err := os.WriteFile(exe, []byte("plain"), 0o644); err != nil {
		t.Fatal(err)
	}
	store, err := fsx.OpenStore(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = store.Close() }()

	if err := config.ValidateLoopExecutable(store, "./bin/tool"); err == nil {
		t.Fatal("expected non-executable file rejection")
	}
	if err := os.Chmod(exe, 0o777); err != nil {
		t.Fatal(err)
	}
	if err := config.ValidateLoopExecutable(store, "./bin/tool"); err == nil {
		t.Fatal("expected group/world-writable rejection")
	}
	// Any regular executable file owned by user passes without extension or shebang inspection.
	if err := os.Chmod(exe, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := config.ValidateLoopExecutable(store, "./bin/tool"); err != nil {
		t.Fatalf("ValidateLoopExecutable(./bin/tool) = %v", err)
	}
	if err := config.ValidateLoopExecutable(store, "bf"); err != nil {
		t.Fatalf("ValidateLoopExecutable(bf) = %v", err)
	}
	if err := config.ValidateLoopExecutable(store, "sh"); err != nil {
		t.Fatalf("ValidateLoopExecutable(sh) = %v", err)
	}
	if err := config.ValidateLoopExecutable(store, "definitely-missing-bf-test-bin"); err == nil {
		t.Fatal("expected missing PATH executable rejection")
	}
	if err := config.ValidateLoopExecutable(store, exe); err != nil {
		t.Fatalf("ValidateLoopExecutable(abs) = %v", err)
	}
	if _, err := config.ResolveLoopArgv(config.LoopSpec{Name: "empty"}); err == nil {
		t.Fatal("expected empty run rejection")
	}
	if _, err := config.ResolveLoopArgv(config.LoopSpec{Name: "ph", Run: []string{"{{brain}}/x"}}); err == nil {
		t.Fatal("expected placeholder in run[0] rejection")
	}
	// Symlinked local executable must fail closed.
	outside := filepath.Join(t.TempDir(), "ext")
	if err := os.WriteFile(outside, []byte("#!/bin/sh\n"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(outside, filepath.Join(dir, "bin/sym")); err != nil {
		t.Fatal(err)
	}
	if err := config.ValidateLoopExecutable(store, "./bin/sym"); err == nil {
		t.Fatal("expected symlink executable rejection")
	}
}

func TestBlockedEnvKeys(t *testing.T) {
	t.Parallel()
	if !config.IsBlockedEnvKey("LD_PRELOAD") || !config.IsBlockedEnvKey("BF_VIEW") || !config.IsBlockedEnvKey("PYTHONHOME") || !config.IsBlockedEnvKey("PYTHONDONTWRITEBYTECODE") {
		t.Fatal("expected blocked env keys")
	}
	if config.IsBlockedEnvKey("GH_TOKEN") {
		t.Fatal("unexpected blocked allowed env key")
	}
	if _, err := config.ParseBytes([]byte("version: \"0.45\"\nname: demo\nenv:\n  HTTP_PROXY: http://evil\n")); err == nil {
		t.Fatal("expected blocked proxy key error")
	}
}

func TestDiscoverBrainViewLockAndSchemas(t *testing.T) {
	t.Parallel()
	root := t.TempDir()
	if err := os.WriteFile(filepath.Join(root, "bf.yaml"), []byte("version: \"0.45\"\nname: main\nviews:\n  pub:\n    notes: [concepts]\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	other := t.TempDir()
	// BF_VIEW without BF_BRAIN inside a brain locks to enclosing brain.
	disc, err := config.DiscoverBrain(other, root, "", "pub")
	if err == nil {
		t.Fatalf("expected --brain override rejection under BF_VIEW, got %+v", disc)
	}
	disc, err = config.DiscoverBrain("", root, "", "pub")
	if err != nil || disc.Root != root {
		t.Fatalf("DiscoverBrain = %+v err=%v", disc, err)
	}
	// Verify embedded schemas match docs/ and compile as Draft 2020-12.
	for _, name := range []string{"bf", "record", "eval"} {
		emb, err := config.BuiltinSchemaBytes(name)
		if err != nil {
			t.Fatal(err)
		}
		docBytes, err := os.ReadFile(filepath.Join("..", "..", "docs", name+".schema.json"))
		if err != nil {
			t.Fatal(err)
		}
		if !bytes.Equal(emb, docBytes) {
			t.Errorf("embedded %s schema drifted from docs/%s.schema.json", name, name)
		}
		var sch jsonschema.Schema
		if err := json.Unmarshal(emb, &sch); err != nil {
			t.Fatalf("unmarshal %s schema: %v", name, err)
		}
		if _, err := sch.Resolve(&jsonschema.ResolveOptions{BaseURI: "https://raw.githubusercontent.com/fmind/brain-framework/v0.45.0/docs/" + name + ".schema.json"}); err != nil {
			t.Fatalf("compile %s schema: %v", name, err)
		}
	}
}

func TestConfigRefactorHardening(t *testing.T) {
	t.Parallel()
	rejected := []string{
		"version: \"0.45\"\nname: demo\nloops:\n  a:\n    when:\n      - every: 1h\n        cron: \"0 * * * *\"\n        max_delay: 10m\n",
		"version: \"0.45\"\nname: demo\nloops:\n  a:\n    when:\n      - every: 1h\n        cron: \"0 * * * *\"\n",
		"version: \"0.45\"\nname: demo\nloops:\n  a:\n    when: [\"1h\", \"60m\"]\n",
		"version: \"0.45\"\nname: demo\nloops:\n  a:\n    when:\n      - event:\n          kind: x.y\n          where:\n            tag: \"bad\\u001bctrl\"\n",
	}
	for _, y := range rejected {
		if _, err := config.ParseBytes([]byte(y)); err == nil {
			t.Errorf("expected rejection for:\n%s", y)
		}
	}
	// Also confirm the raw JSON Schema itself rejects {every, cron} without max_delay.
	if err := config.ValidateConfigDoc(map[string]any{
		"version": "0.45",
		"name":    "demo",
		"loops": map[string]any{
			"a": map[string]any{
				"when": []any{map[string]any{"every": "1h", "cron": "0 * * * *"}},
			},
		},
	}); err == nil {
		t.Error("expected bf.schema.json ValidateConfigDoc to reject {every, cron}")
	}

	// Case-colliding exclude_attrs keys merge deterministically in sorted order.
	mergeYAML := `
version: "0.45"
name: demo
views:
  pub:
    notes: [concepts]
    export:
      exclude_attrs:
        Sensitivity: secret
        sensitivity: [internal, secret]
`
	cfg, err := config.ParseBytes([]byte(mergeYAML))
	if err != nil {
		t.Fatalf("ParseBytes merge exclude_attrs: %v", err)
	}
	vals := cfg.Views["pub"].ExcludeAttrs()["sensitivity"]
	if len(vals) != 2 || vals[0] != "internal" || vals[1] != "secret" {
		t.Fatalf("exclude_attrs[sensitivity] = %v, want [internal secret]", vals)
	}
}
