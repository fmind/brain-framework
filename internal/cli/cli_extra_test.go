package cli_test

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestCLISubcommandsTextFormatsAndErrors(t *testing.T) {
	t.Parallel()
	dir := filepath.Join(t.TempDir(), "brain")
	if c, o, e := runBF(t, "init", dir, "--name", "extra"); c != 0 || !strings.Contains(o, "initialized") {
		t.Fatalf("init text: %d %q %q", c, o, e)
	}
	script := filepath.Join(dir, "echo.sh")
	if err := os.WriteFile(script, []byte("#!/bin/sh\necho \"$@\"\n"), 0o700); err != nil {
		t.Fatal(err)
	}
	bfYAML := "version: \"0.45\"\nname: extra\ntimezone: UTC\nsources:\n  items:\n    description: Items\nviews:\n  pub:\n    notes: [concepts/welcome.md]\n    sources: [items]\ngroups:\n  grp:\n    pool: default\nloops:\n  job-a:\n    enabled: true\n    group: grp\n    run: [\"/bin/sh\", \"-c\", \"exit 0\", \"--\"]\n  job-b:\n    enabled: true\n    run: [\"/bin/sh\", \"" + script + "\"]\n"
	if err := os.WriteFile(filepath.Join(dir, "bf.yaml"), []byte(bfYAML), 0o600); err != nil {
		t.Fatal(err)
	}
	payload := filepath.Join(t.TempDir(), "items.jsonl")
	if err := os.WriteFile(payload, []byte(`{"id":"1","title":"One","text":"Hello world"}`+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if c, o, e := runBF(t, "ingest", "items", "--brain", dir, "--file", payload); c != 0 || !strings.Contains(o, "added=1") {
		t.Fatalf("ingest --file text: %d %q %q", c, o, e)
	}
	if c, o, e := runBF(t, "build", "--brain", dir); c != 0 || !strings.Contains(o, "build ok") {
		t.Fatalf("build text: %d %q %q", c, o, e)
	}
	if c, o, e := runBF(t, "query", "Hello", "--brain", dir, "-s", "items", "-n", "5", "--jsonl"); c != 0 || !strings.Contains(o, `"items:1"`) {
		t.Fatalf("query jsonl: %d %q %q", c, o, e)
	}
	if c, o, e := runBF(t, "query", "Hello", "--brain", dir); c != 0 || !strings.Contains(o, "items:1") {
		t.Fatalf("query text: %d %q %q", c, o, e)
	}
	if c, o, e := runBF(t, "read", "items:1", "--brain", dir, "--raw"); c != 0 || !strings.Contains(o, "Hello world") {
		t.Fatalf("read raw: %d %q %q", c, o, e)
	}
	if c, o, e := runBF(t, "read", "concepts/welcome.md", "items:1", "--brain", dir, "--budget", "300"); c != 0 || len(o) > 300 {
		t.Fatalf("read budget: %d len=%d %q", c, len(o), e)
	}
	// Passthrough args via `bf run --group ... -- --extra` work (single match).
	if c, o, e := runBF(t, "run", "job-b", "--brain", dir, "--", "--extra-arg"); c != 0 || !strings.Contains(o, "run ok") {
		t.Fatalf("run passthrough: %d %q %q", c, o, e)
	}
	if c, o, e := runBF(t, "run", "--group", "grp", "--brain", dir, "--", "--extra-arg"); c != 0 || !strings.Contains(o, "run ok") {
		t.Fatalf("run --group -- --extra: %d %q %q", c, o, e)
	}
	for _, args := range [][]string{
		{"review", "concepts/welcome.md", "--brain", dir},
		{"check", "--brain", dir},
		{"status", "--brain", dir, "--loops", "--pool", "default"},
		{"status", "--brain", dir, "--failed"},
		{"pause", "job-*", "--brain", dir, "--for", "10m"},
		{"resume", "--all", "--brain", dir},
		{"emit", "test.ev", "--brain", dir, "--data", `{"id":"e1"}`},
		{"events", "--brain", dir, "--include-internal", "-n", "5"},
		{"events", "--brain", dir, "--jsonl", "-n", "5"},
		{"logs", "--brain", dir, "-n", "5"},
		{"logs", "--brain", dir, "--jsonl", "-n", "5"},
		{"state", "show", "job-a", "--brain", dir},
		{"state", "show", "job-a", "--brain", dir, "--json"},
		{"state", "reset", "job-*", "--brain", dir, "--errors"},
		{"state", "reset", "--all", "--brain", dir, "--errors"},
		{"state", "--json", "reset", "--all", "--brain", dir, "--errors"},
		{"state", "--brain", dir, "prune", "--dry-run"},
		{"state", "prune", "--brain", dir, "--dry-run"},
		{"state", "prune", "--brain", dir, "--dry-run", "--json"},
		{"export", "--json", "pub", filepath.Join(t.TempDir(), "exp-dry"), "--brain", dir, "--dry-run"},
		{"export", "pub", filepath.Join(t.TempDir(), "exp"), "--brain", dir},
	} {
		if c, o, e := runBF(t, args...); c != 0 || e != "" || o == "" {
			t.Fatalf("%v failed: code=%d out=%q err=%q", args, c, o, e)
		}
	}
	// Verify state show includes resolved loop config.
	if c, o, e := runBF(t, "state", "show", "job-a", "--brain", dir); c != 0 || !strings.Contains(o, "group=grp") || !strings.Contains(o, "pool=default") {
		t.Fatalf("state show config: %d %q %q", c, o, e)
	}
	// Error cases and removed flags/aliases.
	for _, bad := range [][]string{
		{"read", "--meta", "--outline", "concepts/welcome.md", "--brain", dir},
		{"read", "--json", "--raw", "items:1", "--brain", dir},
		{"query", "Hello", "--brain", dir, "--json", "--jsonl"},
		{"query", "Hello", "--brain", dir, "-n", "5", "--all"},
		{"review", "--brain", dir, "-n", "5", "--all"},
		{"events", "--brain", dir, "-n", "5", "--all"},
		{"logs", "--brain", dir, "-n", "5", "--all"},
		{"pause", "--all", "job-a", "--brain", dir},
		{"resume", "--all", "job-a", "--brain", dir},
		{"state", "reset", "--all", "job-a", "--brain", dir},
		{"ingest", "items", "--brain", dir, "--input", payload},
		{"events", "--brain", dir, "--all-kinds"},
		{"query", "Hello", "--brain", dir, "--format", "json"},
		{"watch", "--brain", dir, "--json"},
		{"schema", "unknown"},
		{"ingest", "--brain", dir},
		{"pause", "--brain", dir},
		{"resume", "--brain", dir},
		{"emit", "--brain", dir},
		{"export", "onlyone", "--brain", dir},
	} {
		if c, _, _ := runBF(t, bad...); c != 2 {
			t.Fatalf("expected exit 2 for %v, got %d", bad, c)
		}
	}
}

func TestCLIBFViewConfinementAndConflictRejection(t *testing.T) {
	dir := filepath.Join(t.TempDir(), "brain")
	if c, o, e := runBF(t, "init", dir, "--name", "viewguard"); c != 0 {
		t.Fatalf("init: %d %q %q", c, o, e)
	}
	bfYAML := "version: \"0.45\"\nname: viewguard\ntimezone: UTC\nsources:\n  items:\n    description: Items\nviews:\n  pub:\n    notes: [concepts/welcome.md]\n    sources: [items]\n  other:\n    notes: [concepts/welcome.md]\nloops:\n  job:\n    enabled: true\n    run: [\"/bin/sh\", \"-c\", \"exit 0\"]\n"
	if err := os.WriteFile(filepath.Join(dir, "bf.yaml"), []byte(bfYAML), 0o600); err != nil {
		t.Fatal(err)
	}
	t.Setenv("BF_BRAIN", dir)
	t.Setenv("BF_VIEW", "pub")

	if c, _, e := runBF(t, "query", "welcome", "--view", "other"); c == 0 || e == "" {
		t.Fatalf("expected BF_VIEW conflict rejection: code=%d err=%q", c, e)
	}
	dest := filepath.Join(t.TempDir(), "exp")
	for _, blocked := range [][]string{
		{"check"},
		{"events"},
		{"logs"},
		{"state", "show", "job"},
		{"track", "seen", "job"},
		{"export", "pub", dest},
		{"build"},
		{"ingest", "items"},
		{"status", "--loops"},
		{"status", "--failed"},
		{"status", "--pool", "default"},
	} {
		if c, _, e := runBF(t, blocked...); c == 0 || e == "" {
			t.Fatalf("expected BF_VIEW to block %v: code=%d err=%q", blocked, c, e)
		}
	}
}

func TestCLIExportedViewSelfLocksUnderBFView(t *testing.T) {
	src := filepath.Join(t.TempDir(), "src")
	dest := filepath.Join(t.TempDir(), "dest")
	if c, o, e := runBF(t, "init", src, "--name", "srclock"); c != 0 {
		t.Fatalf("init: %d %q %q", c, o, e)
	}
	bfYAML := strings.Join([]string{
		"version: \"0.45\"",
		"name: srclock",
		"timezone: UTC",
		"sources:",
		"  items:",
		"    description: Items",
		"views:",
		"  shared:",
		"    description: Shared view",
		"    export:",
		"      exclude_attrs:",
		"        scope: private",
		"    notes:",
		"      - concepts/public.md",
		"      - concepts/secret.md",
		"    sources:",
		"      - items",
		"loops: {}",
		"",
	}, "\n")
	if err := os.WriteFile(filepath.Join(src, "bf.yaml"), []byte(bfYAML), 0o600); err != nil {
		t.Fatal(err)
	}
	publicNote := "---\ntype: concept\nstatus: stable\n---\n\n# Public\n\nVisible fact.\n\nHidden line {: scope=private}\n"
	secretNote := "---\ntype: concept\nstatus: stable\nscope: private\n---\n\n# Secret\n\nTopSecretToken\n"
	if err := os.WriteFile(filepath.Join(src, "concepts", "public.md"), []byte(publicNote), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(src, "concepts", "secret.md"), []byte(secretNote), 0o600); err != nil {
		t.Fatal(err)
	}
	payload := filepath.Join(t.TempDir(), "items.jsonl")
	lines := "{\"id\":\"1\",\"title\":\"PubItem\",\"text\":\"Shared text\"}\n{\"id\":\"2\",\"title\":\"PrivItem\",\"text\":\"TopSecretMem\",\"attributes\":{\"scope\":\"private\"}}\n"
	if err := os.WriteFile(payload, []byte(lines), 0o600); err != nil {
		t.Fatal(err)
	}
	if c, o, e := runBF(t, "ingest", "items", "--brain", src, "--file", payload); c != 0 {
		t.Fatalf("ingest: %d %q %q", c, o, e)
	}
	if c, o, e := runBF(t, "build", "--brain", src); c != 0 {
		t.Fatalf("build: %d %q %q", c, o, e)
	}
	if c, o, e := runBF(t, "export", "shared", dest, "--brain", src); c != 0 {
		t.Fatalf("export: %d %q %q", c, o, e)
	}

	t.Setenv("BF_BRAIN", dest)
	t.Setenv("BF_VIEW", "shared")

	if c, o, e := runBF(t, "query", "Visible", "--json"); c != 0 || !strings.Contains(o, "concepts/public.md") {
		t.Fatalf("query visible in exported view: %d out=%q err=%q", c, o, e)
	}
	if c, o, e := runBF(t, "query", "Hidden", "--json"); c != 0 || strings.Contains(o, "Hidden line") {
		t.Fatalf("scrubbed inline line leaked: %d out=%q err=%q", c, o, e)
	}
	if c, o, e := runBF(t, "query", "TopSecretToken", "--json"); c != 0 || strings.Contains(o, "TopSecretToken") {
		t.Fatalf("excluded note leaked: %d out=%q err=%q", c, o, e)
	}
	if c, o, e := runBF(t, "query", "TopSecretMem", "--json"); c != 0 || strings.Contains(o, "TopSecretMem") {
		t.Fatalf("excluded memory leaked: %d out=%q err=%q", c, o, e)
	}
	if c, _, e := runBF(t, "query", "Visible", "--brain", src, "--json"); c == 0 || !strings.Contains(e, "cannot override brain with --brain while BF_VIEW is active") {
		t.Fatalf("expected --brain escape refusal: code=%d err=%q", c, e)
	}
}
