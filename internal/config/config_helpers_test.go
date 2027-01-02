package config_test

import (
	"os"
	"path/filepath"
	"testing"

	"github.com/fmind/brain-framework/internal/config"
	"github.com/fmind/brain-framework/internal/fsx"
	"github.com/fmind/brain-framework/internal/model"
)

func TestConfigBrainsSiblingsWindowsAndViewHelpers(t *testing.T) {
	t.Parallel()
	root := t.TempDir()
	sib := filepath.Join(root, "sib")
	main := filepath.Join(root, "main")
	if err := os.MkdirAll(filepath.Join(sib, "concepts"), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(filepath.Join(main, "concepts"), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(sib, "bf.yaml"), []byte("version: \"0.45\"\nname: sib\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	mainYAML := `version: "0.45"
name: main
timezone: UTC
brains:
  sib: ../sib
check:
  citations: [issues]
  max_section_lines: 120
  max_section_bytes: 8192
sources:
  issues:
    schema: issues
views:
  pub:
    notes: [concepts/a.md]
    sources: [issues]
groups:
  g:
    window:
      backfill: 2d
      overlap: 10m
loops:
  job:
    group: g
    enabled: true
    run: ["/bin/true"]
    ingest:
      mode: snapshot
      schema: issues
      search: exclude
    window:
      backfill: 12h
      overlap: 5m
    when:
      - name: daily
        every: 1d
        backfill: 6h
        overlap: 1m
        active_hours: "09:00-17:00"
      - event:
          source: feed
        cooldown: 1m
        active_hours: "08:00-22:00"
`
	if err := os.WriteFile(filepath.Join(main, "bf.yaml"), []byte(mainYAML), 0o600); err != nil {
		t.Fatal(err)
	}
	store, err := fsx.OpenStore(main)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = store.Close() }()
	cfg, err := config.Load(store)
	if err != nil {
		t.Fatal(err)
	}
	if !cfg.Loops["job"].HasSchedule() || !cfg.Loops["job"].HasEvents() {
		t.Fatal("expected schedule and event flags")
	}
	v, err := config.ResolveView(cfg, "pub", "")
	if err != nil || v == nil {
		t.Fatalf("ResolveView: %v %v", v, err)
	}
	if !v.AllowsNote("concepts/a.md") || v.AllowsNote("concepts/b.md") {
		t.Fatal("AllowsNote mismatch")
	}
	if !v.AllowsRecord(model.Record{Kind: "note", Ref: "concepts/a.md"}) || !v.AllowsRecord(model.Record{Kind: "memory", Source: "issues"}) {
		t.Fatal("AllowsRecord mismatch")
	}
	if v.AllowsRecord(model.Record{Kind: "other"}) {
		t.Fatal("AllowsRecord should reject unknown kind")
	}
	sibStore, sibCfg, err := config.ResolveSibling(store, cfg, "sib")
	if err != nil || sibCfg.Name != "sib" {
		t.Fatalf("ResolveSibling: %+v err=%v", sibCfg, err)
	}
	_ = sibStore.Close()
	if rels := config.SiblingRelRoots(main, cfg); rels["sib"] == "" {
		t.Fatalf("SiblingRelRoots: %+v", rels)
	}
	if cfg.Check.MaxSectionLines != 120 || cfg.Check.MaxSectionBytes != 8192 {
		t.Fatalf("unexpected check config: %+v", cfg.Check)
	}
	if _, err := config.DiscoverBrain("", main, "", "pub"); err != nil {
		t.Fatalf("DiscoverBrain view-locked valid: %v", err)
	}
	if _, err := config.DiscoverBrain(main, root, main, ""); err != nil {
		t.Fatalf("DiscoverBrain explicit: %v", err)
	}
	if _, err := config.DiscoverBrain("", root, main, ""); err != nil {
		t.Fatalf("DiscoverBrain envBrain: %v", err)
	}
	// Check citations boolean form too.
	if _, err := config.ParseBytes([]byte("version: \"0.45\"\nname: ok\ncheck:\n  citations: true\n")); err != nil {
		t.Fatalf("citations true failed: %v", err)
	}
	if _, err := config.ExpandHome("~nobody/x"); err == nil {
		t.Fatal("expected ~user rejection")
	}
	if got, err := config.ExpandHome("/abs/path"); err != nil || got != "/abs/path" {
		t.Fatalf("ExpandHome abs: %q %v", got, err)
	}
	if got, err := config.ExpandHome("~/sub"); err != nil || got == "~/sub" {
		t.Fatalf("ExpandHome ~/: %q %v", got, err)
	}
	if _, err := config.ParseBytes([]byte("version: \"0.45\"\nname: bad\nloops:\n  a:\n    pool: missing\n    run: [/bin/true]\n")); err == nil {
		t.Fatal("expected unknown pool rejection")
	}
	if _, err := config.ParseBytes([]byte("version: \"0.45\"\nname: bad\nviews:\n  v:\n    notes: [../escape.md]\n")); err == nil {
		t.Fatal("expected bad view note rejection")
	}
	// Check group ingest false opt-out and validation rejections.
	if _, err := config.ParseBytes([]byte("version: \"0.45\"\nname: ok\ngroups:\n  g:\n    ingest: upsert\nloops:\n  a:\n    group: g\n    run: [/bin/true]\n    ingest: false\n")); err != nil {
		t.Fatalf("ingest opt-out failed: %v", err)
	}
	if _, err := config.ParseBytes([]byte("version: \"0.45\"\nname: bad\nloops:\n  a:\n    run: [/bin/true]\n    when:\n      - every: 1m\n        name: bad\n        cron: '* * * * *'\n")); err == nil {
		t.Fatal("expected conflicting every+cron rejection")
	}
	if _, err := config.ParseBytes([]byte("version: \"0.45\"\nname: bad\nsources:\n  s:\n    description: x\n    search: bogus\n")); err == nil {
		t.Fatal("expected bad source search mode rejection")
	}
	if _, err := config.ParseBytes([]byte("version: \"0.45\"\nname: bad\nconcurrency:\n  pools:\n    p: 0\n")); err == nil {
		t.Fatal("expected invalid pool limit rejection")
	}
	if _, err := config.ParseBytes([]byte("version: \"0.45\"\nname: bad\nwatch:\n  wake_settle: -1s\n")); err == nil {
		t.Fatal("expected negative wake_settle rejection")
	}
	if _, err := config.ParseBytes([]byte("version: \"0.45\"\nname: bad\ncheck:\n  max_section_lines: -1\n")); err == nil {
		t.Fatal("expected negative max_section_lines rejection")
	}
	if _, err := config.ParseBytes([]byte("version: \"0.45\"\nname: bad\nloops:\n  a:\n    run: [/bin/true]\n    mode: bogus\n")); err == nil {
		t.Fatal("expected invalid mode rejection")
	}
}
