package config_test

import (
	"bytes"
	"encoding/json/v2"
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/google/jsonschema-go/jsonschema"

	"github.com/fmind/brain-framework/v41/internal/config"
	"github.com/fmind/brain-framework/v41/internal/fsx"
)

func TestParseYAML12Strict(t *testing.T) {
	t.Parallel()
	val, err := config.ParseYAML12ObjectStrict([]byte("flag: on\noffword: off\nno_word: no\nreal_bool: true\nnum: 42\nleadzero: 010\n"), "test")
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
		if _, err := config.ParseYAML12ObjectStrict([]byte(raw), "bad"); err == nil {
			t.Errorf("expected error for %q", raw)
		}
	}
}

func TestConfigV24GroupInheritanceAndCuts(t *testing.T) {
	t.Parallel()
	raw := `
version: 24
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
	if ops.Pool != "agents" || ops.Timeout != 15*time.Minute || ops.Home != "isolated" {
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
	// Removed v40 fields, retired v41 features, dual source declarations, invalid cron, and version 23 must fail closed.
	rejected := []string{
		"version: 23\nname: demo\n",
		"version: 24\nname: demo\nwatch:\n  network_probe: [true]\n",
		"version: 24\nname: demo\nsources:\n  dup:\n    search: include\nloops:\n  dup:\n    ingest: upsert\n",
		"version: 24\nname: demo\nloops:\n  a:\n    when: \"0 25 * * *\"\n",
		"version: 24\nname: demo\nloops:\n  a:\n    when: \"@dayly\"\n",
		"version: 24\nname: demo\nloops:\n  a:\n    when:\n      - every: 5m\n        max_delay: 1m\n",
		"version: 24\nname: demo\nloops:\n  a:\n    gate: [echo, hi]\n",
		"version: 24\nname: demo\nviews:\n  v:\n    notes: [concepts]\n    allow_intents: [x.y]\n",
		"version: 24\nname: demo\nenv:\n  LD_PRELOAD: /x\n",
		"version: 24\nname: demo\nenv:\n  BF_BRAIN: /x\n",
		"version: 24\nname: demo\nloops:\n  notes:\n    ingest: upsert\n",
		"version: 24\nname: demo\nloops:\n  a:\n    ingest: {}\n",
		"version: 24\nname: demo\nloops:\n  a:\n    window: {}\n",
		"version: 24\nname: demo\nloops:\n  a:\n    when:\n      - event:\n          where:\n            \"bad key\": 1\n",
		"version: 24\nname: demo\nloops:\n  a:\n    when:\n      - event:\n          where:\n            source:\n              in: [[nested]]\n",
	}
	for _, y := range rejected {
		if _, err := config.ParseBytes([]byte(y)); err == nil {
			t.Errorf("expected rejection for:\n%s", y)
		}
	}
	// ingest: false is allowed alongside emit: so loops can opt out of group ingest.
	optOutYAML := `
version: 24
name: demo
groups:
  g:
    ingest: upsert
loops:
  pub:
    group: g
    ingest: false
    emit: pub.done
`
	if cfg2, err := config.ParseBytes([]byte(optOutYAML)); err != nil || cfg2.Loops["pub"].Ingest != nil || cfg2.Loops["pub"].Emit != "pub.done" {
		t.Fatalf("expected ingest: false with emit: allowed: %+v err=%v", cfg2, err)
	}
}

func TestResolveLoopArgvExecutableOnly(t *testing.T) {
	t.Parallel()
	dir := t.TempDir()
	if err := os.MkdirAll(filepath.Join(dir, "sensors"), 0o755); err != nil {
		t.Fatal(err)
	}
	script := filepath.Join(dir, "sensors/demo.py")
	if err := os.WriteFile(script, []byte("#!/usr/bin/env python3\nprint()\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	store, err := fsx.OpenStore(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = store.Close() }()

	if _, err := config.ResolveLoopArgv(store, config.LoopSpec{Name: "demo"}); err == nil {
		t.Fatal("expected non-executable script rejection")
	}
	// Group/world-writable script must be rejected even if executable.
	if err := os.Chmod(script, 0o777); err != nil {
		t.Fatal(err)
	}
	if _, err := config.ResolveLoopArgv(store, config.LoopSpec{Name: "demo"}); err == nil {
		t.Fatal("expected group/world-writable script rejection")
	}
	// Executable script without shebang must be rejected.
	if err := os.WriteFile(script, []byte("print()\n"), 0o755); err != nil {
		t.Fatal(err)
	}
	if _, err := config.ResolveLoopArgv(store, config.LoopSpec{Name: "demo"}); err == nil {
		t.Fatal("expected missing shebang rejection")
	}
	if err := os.WriteFile(script, []byte("#!/usr/bin/env python3\nprint()\n"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(script, 0o755); err != nil {
		t.Fatal(err)
	}
	argv, err := config.ResolveLoopArgv(store, config.LoopSpec{Name: "demo"})
	if err != nil || len(argv) != 1 || argv[0] != script {
		t.Fatalf("ResolveLoopArgv = %v, err=%v", argv, err)
	}
	// Symlinked loop directory must fail closed.
	outside := t.TempDir()
	if err := os.Symlink(outside, filepath.Join(dir, "routines")); err != nil {
		t.Fatal(err)
	}
	if _, err := config.ResolveLoopArgv(store, config.LoopSpec{Name: "other"}); err == nil {
		t.Fatal("expected symlink directory rejection")
	}
}

func TestDotEnvAndBlockedKeys(t *testing.T) {
	t.Parallel()
	if !config.IsBlockedEnvKey("LD_PRELOAD") || !config.IsBlockedEnvKey("BF_VIEW") || !config.IsBlockedEnvKey("PYTHONHOME") {
		t.Fatal("expected blocked env keys")
	}
	if config.IsBlockedEnvKey("PYTHONDONTWRITEBYTECODE") || config.IsBlockedEnvKey("GH_TOKEN") {
		t.Fatal("unexpected blocked allowed env key")
	}
	env, err := config.ParseDotEnv("export GH_TOKEN=\"abc\\\"def\" # comment\nSINGLE='keep # hash'\n")
	if err != nil {
		t.Fatal(err)
	}
	if env["GH_TOKEN"] != `abc"def` || env["SINGLE"] != "keep # hash" {
		t.Fatalf("ParseDotEnv = %+v", env)
	}
	if _, err := config.ParseDotEnv("HTTP_PROXY=http://evil\n"); err == nil {
		t.Fatal("expected blocked proxy key error")
	}
}

func TestDiscoverBrainViewLockAndSchemas(t *testing.T) {
	t.Parallel()
	root := t.TempDir()
	if err := os.WriteFile(filepath.Join(root, "bf.yaml"), []byte("version: 24\nname: main\nviews:\n  pub:\n    notes: [concepts]\n"), 0o600); err != nil {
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
	for _, name := range []string{"bf", "record"} {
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
		if _, err := sch.Resolve(&jsonschema.ResolveOptions{BaseURI: "https://raw.githubusercontent.com/fmind/brain-framework/v41.2.0/docs/" + name + ".schema.json"}); err != nil {
			t.Fatalf("compile %s schema: %v", name, err)
		}
	}
}

func TestConfigRefactorHardening(t *testing.T) {
	t.Parallel()
	rejected := []string{
		"version: 24\nname: demo\nloops:\n  a:\n    when:\n      - every: 1h\n        cron: \"0 * * * *\"\n        max_delay: 10m\n",
		"version: 24\nname: demo\nloops:\n  a:\n    when:\n      - every: 1h\n        cron: \"0 * * * *\"\n",
		"version: 24\nname: demo\nloops:\n  a:\n    when: [\"1h\", \"60m\"]\n",
		"version: 24\nname: demo\nloops:\n  a:\n    when:\n      - event:\n          kind: x.y\n          where:\n            tag: \"bad\\u001bctrl\"\n",
	}
	for _, y := range rejected {
		if _, err := config.ParseBytes([]byte(y)); err == nil {
			t.Errorf("expected rejection for:\n%s", y)
		}
	}
	// Also confirm the raw JSON Schema itself rejects {every, cron} without max_delay.
	if err := config.ValidateConfigDoc(map[string]any{
		"version": 24,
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
version: 24
name: demo
views:
  pub:
    notes: [concepts]
    exclude_attrs:
      Sensitivity: secret
      sensitivity: [internal, secret]
`
	cfg, err := config.ParseBytes([]byte(mergeYAML))
	if err != nil {
		t.Fatalf("ParseBytes merge exclude_attrs: %v", err)
	}
	vals := cfg.Views["pub"].ExcludeAttrs["sensitivity"]
	if len(vals) != 2 || vals[0] != "internal" || vals[1] != "secret" {
		t.Fatalf("exclude_attrs[sensitivity] = %v, want [internal secret]", vals)
	}
}
