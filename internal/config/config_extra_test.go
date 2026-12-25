package config_test

import (
	"os"
	"path/filepath"
	"testing"

	"github.com/fmind/brain-framework/v41/internal/config"
	"github.com/fmind/brain-framework/v41/internal/fsx"
)

func TestConfigExtraValidationDiscoveryAndDotEnv(t *testing.T) {
	t.Parallel()
	dir := filepath.Join(t.TempDir(), "brain")
	if err := os.MkdirAll(filepath.Join(dir, "concepts"), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(filepath.Join(dir, "sensors"), 0o700); err != nil {
		t.Fatal(err)
	}
	// Convention script must be executable (+x).
	script := filepath.Join(dir, "sensors/poll.sh")
	if err := os.WriteFile(script, []byte("#!/bin/sh\necho ok\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	bfYAML := `version: 24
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
    exclude_attrs:
      scope: [private, health]
groups:
  g1:
    pool: slow
    timeout: 1m
    active_hours: "08:00-20:00"
    debounce: 3s
    home: isolated
    network: true
    env:
      FOO: bar
    env_from: [ALLOWED_KEY]
loops:
  poll:
    group: g1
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
	if err := os.WriteFile(filepath.Join(dir, ".env"), []byte("API_TOKEN=secret12345\n# comment\n"), 0o600); err != nil {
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
	// Non-executable convention script must fail ResolveLoopArgv.
	if _, err := config.ResolveLoopArgv(store, cfg.Loops["poll"]); err == nil {
		t.Fatal("expected non-executable convention script failure")
	}
	if err := os.Chmod(script, 0o700); err != nil {
		t.Fatal(err)
	}
	if argv, err := config.ResolveLoopArgv(store, cfg.Loops["poll"]); err != nil || len(argv) != 1 {
		t.Fatalf("expected executable script argv: %v err=%v", argv, err)
	}
	dotEnv, err := config.LoadDotEnv(store)
	if err != nil || dotEnv["API_TOKEN"] != "secret12345" {
		t.Fatalf("LoadDotEnv: %+v err=%v", dotEnv, err)
	}
	disc, err := config.DiscoverBrain("", filepath.Join(dir, "concepts"), "", "")
	if err != nil || !disc.Inside || disc.Root != dir {
		t.Fatalf("DiscoverBrain enclosing: %+v err=%v", disc, err)
	}
	// Reject invalid configs.
	for _, bad := range []string{
		"version: 24\nname: BadName\n",
		"version: 24\nname: ok\ntimezone: Invalid/Zone\n",
		"version: 24\nname: ok\nconcurrency: 99\n",
		"version: 24\nname: ok\nviews:\n  v:\n    description: empty\n",
		"version: 24\nname: ok\nloops:\n  a:\n    run: [/bin/true]\n    pool: nope\n",
		"version: 24\nname: ok\nloops:\n  a:\n    mode: daemon\n    run: [/bin/true]\n    when: 1m\n",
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
