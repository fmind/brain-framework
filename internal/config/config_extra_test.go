package config_test

import (
	"os"
	"path/filepath"
	"testing"

	"github.com/fmind/brain-framework/internal/config"
	"github.com/fmind/brain-framework/internal/fsx"
)

func TestConfigExtraValidationDiscoveryAndArgs(t *testing.T) {
	t.Parallel()
	dir := filepath.Join(t.TempDir(), "brain")
	if err := os.MkdirAll(filepath.Join(dir, "concepts"), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(filepath.Join(dir, "bin"), 0o700); err != nil {
		t.Fatal(err)
	}
	exe := filepath.Join(dir, "bin/poll")
	if err := os.WriteFile(exe, []byte("#!/bin/sh\necho ok\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	bfYAML := `version: "0.45"
name: ext
timezone: Europe/Paris
concurrency:
  default: 2
  slow: 1
watch:
  wake_settle: 5s
sources:
  mail:
    description: Mail
    search: exclude
views:
  v1:
    notes: [concepts]
    sources: [mail]
    export:
      exclude_attrs:
        scope: [private, health]
groups:
  g1:
    run: [./bin/poll]
    pool: slow
    timeout: 1m
    active_hours: "08:00-20:00"
    debounce: 3s
    home: isolated
    require_network: true
    env:
      FOO: bar
    env_from: [ALLOWED_KEY]
loops:
  poll:
    group: g1
    args: ["--flag", "{{loop}}"]
    enabled: true
    when:
      - name: hourly
        cron: "@hourly"
        max_delay: 10m
      - event:
          kind: item.added
          where:
            data.tag:
              in: [a, b]
            data.path:
              prefix: "concepts/"
            data.ok:
              exists: true
    emit: poll.done
`
	if err := os.WriteFile(filepath.Join(dir, "bf.yaml"), []byte(bfYAML), 0o600); err != nil {
		t.Fatal(err)
	}
	store, err := fsx.OpenStore(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = store.Close() }()
	cfg, err := config.Load(store)
	if err != nil {
		t.Fatal(err)
	}
	if cfg.Pools["default"] != 2 || cfg.Pools["slow"] != 1 || !cfg.SearchExcl["mail"] || cfg.EffectiveSourceSchema("mail") != "mail" {
		t.Fatalf("unexpected cfg: %+v", cfg)
	}
	if cfg.Views["v1"].AllowsSource("other") || !cfg.Views["v1"].AllowsSource("mail") {
		t.Fatal("view source allowlist failed")
	}
	argv, err := config.ResolveLoopArgv(cfg.Loops["poll"])
	if err != nil || len(argv) != 3 || argv[0] != "./bin/poll" || argv[1] != "--flag" || argv[2] != "{{loop}}" {
		t.Fatalf("expected composed group run + args argv: %v err=%v", argv, err)
	}
	// Non-executable local binary must fail ValidateLoopExecutable.
	if err := config.ValidateLoopExecutable(store, argv[0]); err == nil {
		t.Fatal("expected non-executable binary failure")
	}
	if err := os.Chmod(exe, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := config.ValidateLoopExecutable(store, argv[0]); err != nil {
		t.Fatalf("expected executable binary to pass: %v", err)
	}
	disc, err := config.DiscoverBrain("", filepath.Join(dir, "concepts"), "", "")
	if err != nil || !disc.Inside || disc.Root != dir {
		t.Fatalf("DiscoverBrain enclosing: %+v err=%v", disc, err)
	}
	// Reject invalid configs.
	for _, bad := range []string{
		"version: \"0.45\"\nname: BadName\n",
		"version: \"0.45\"\nname: ok\ntimezone: Invalid/Zone\n",
		"version: \"0.45\"\nname: ok\nconcurrency: 99\n",
		"version: \"0.45\"\nname: ok\nviews:\n  v:\n    description: empty\n",
		"version: \"0.45\"\nname: ok\nloops:\n  a:\n    run: [/bin/true]\n    pool: nope\n",
		"version: \"0.45\"\nname: ok\nloops:\n  a:\n    mode: daemon\n    run: [/bin/true]\n    when: 1m\n",
		"version: \"0.45\"\nname: ok\nloops:\n  a:\n    when: 1m\n",
		"version: \"0.45\"\nname: ok\nloops:\n  a:\n    run: [\"{{brain}}/bin/x\"]\n",
	} {
		if _, err := config.ParseBytes([]byte(bad)); err == nil {
			t.Fatalf("expected ParseBytes error for:\n%s", bad)
		}
	}
	if _, err := config.BuiltinSchemaBytes("nope"); err == nil {
		t.Fatal("expected unknown schema error")
	}
	if b, err := config.BuiltinSchemaBytes("bf"); err != nil || len(b) == 0 {
		t.Fatalf("BuiltinSchemaBytes(bf): len=%d err=%v", len(b), err)
	}
	if b, err := config.BuiltinSchemaBytes("record"); err != nil || len(b) == 0 {
		t.Fatalf("BuiltinSchemaBytes(record): len=%d err=%v", len(b), err)
	}
}
