package bf_test

import (
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/fmind/go-claims"
)

var modStorage = claims.Module{
	Slug:        "storage",
	Title:       "Storage & Trust Boundaries",
	Description: "Confinement via os.Root, symlink rejection, private 0700/0600 permissions, and read-only SQLite sidecar/WAL safety.",
}

func TestClaimStorageSymlinkAndSidecarRejection(t *testing.T) {
	t.Parallel()
	modStorage.Test(t, claims.Spec{
		ID:          "STOR-CONFINEMENT",
		Title:       "Symlinks inside note folders and SQLite WAL sidecars fail closed",
		Description: "bf refuses symlinks inside managed note folders during build/check and falls back safely off SQLite when a -wal sidecar appears.",
		Tags:        []string{"storage", "security"},
	}, func(c *claims.C) {
		dir := newClaimBrain(c)

		c.Step("Inject -wal sidecar and confirm query falls back to scan with warning", func() {
			walPath := filepath.Join(dir, ".bf/cache/index.sqlite3-wal")
			if err := os.WriteFile(walPath, []byte("untrusted"), 0o600); err != nil {
				c.Fatalf("write wal sidecar: %v", err)
			}
			res := runBF(c, "", "", nil, "query", "Welcome", "--brain", dir, "--json")
			if res.code != 0 {
				c.Fatalf("query failed: code=%d err=%q", res.code, res.stderr)
			}
			doc := mustJSON(c, res.stdout)
			warn, _ := doc["index_warning"].(string)
			if doc["engine"] != "scan" || !strings.Contains(warn, "sidecar") {
				c.Fatalf("expected scan fallback on -wal sidecar, got %+v", doc)
			}
			_ = os.Remove(walPath)
		})

		c.Step("Plant symlink inside concepts/ and verify bf build fails closed", func() {
			target := filepath.Join(c.TempDir(), "outside.md")
			if err := os.WriteFile(target, []byte("# Outside\n"), 0o644); err != nil {
				c.Fatalf("write outside: %v", err)
			}
			if err := os.Symlink(target, filepath.Join(dir, "concepts/escape.md")); err != nil {
				c.Fatalf("symlink: %v", err)
			}
			res := runBF(c, "", "", nil, "build", "--brain", dir)
			if res.code == 0 {
				c.Fatalf("expected symlink refusal in bf build, got %s", res.stdout)
			}
		})
	})
}

func TestClaimV41SafetyAndParityRegressions(t *testing.T) {
	t.Parallel()
	modStorage.Test(t, claims.Spec{
		ID:          "STOR-V41-REGRESSIONS",
		Title:       "View export scrubbing, table search, citations, logs -n, and legacy state guard",
		Description: "Exporting a view scrubs private sections below ../ links, table cells stay searchable, underscore citations parse cleanly, concepts/index.md compiles, logs -n respects its bound, and legacy v40 state fails closed.",
		Tags:        []string{"storage", "security", "regression"},
	}, func(c *claims.C) {
		dir := newClaimBrain(c)
		cfg := `version: 24
name: specbrain
timezone: UTC
concurrency:
  default: 2
sources:
  drive:
    search: include
views:
  shared:
    notes: [concepts]
    exclude_attrs:
      scope: private
loops:
  poller:
    enabled: true
    run: ["/bin/true"]
`
		if err := os.WriteFile(filepath.Join(dir, "bf.yaml"), []byte(cfg), 0o600); err != nil {
			c.Fatalf("write bf.yaml: %v", err)
		}
		if err := os.MkdirAll(filepath.Join(dir, "projects"), 0o700); err != nil {
			c.Fatalf("mkdir projects: %v", err)
		}
		if err := os.WriteFile(filepath.Join(dir, "projects/ref.md"), []byte("# Ref\n"), 0o600); err != nil {
			c.Fatalf("write ref.md: %v", err)
		}
		if err := os.WriteFile(filepath.Join(dir, "concepts/index.md"), []byte("# Concepts Index\n\nOverview.\n"), 0o600); err != nil {
			c.Fatalf("write concepts/index.md: %v", err)
		}
		note := "# Shared\n\nSee [ref](../projects/ref.md) and drive:1abc_def_ghi.\n\n| Feature | Value |\n| --- | --- |\n| AlphaToken | BetaToken |\n\n### Private {#secret} {: scope=private}\n\n| Key | Val |\n| --- | --- |\n| hidden | LEAKMARKER |\n"
		if err := os.WriteFile(filepath.Join(dir, "concepts/shared.md"), []byte(note), 0o600); err != nil {
			c.Fatalf("write shared.md: %v", err)
		}
		if res := runBF(c, "", `{"id":"1abc_def_ghi","title":"Drive doc","type":"doc","text":"ok","created":"2026-01-01T00:00:00Z","updated":"2026-01-01T00:00:00Z"}`, nil, "ingest", "drive", "--brain", dir); res.code != 0 {
			c.Fatalf("ingest drive: %s %s", res.stdout, res.stderr)
		}
		if res := runBF(c, "", "", nil, "build", "--brain", dir); res.code != 0 {
			c.Fatalf("build: %s %s", res.stdout, res.stderr)
		}
		if res := runBF(c, "", "", nil, "check", "--strict", "--citations", "--brain", dir); res.code != 0 {
			c.Fatalf("check --strict --citations failed: %s %s", res.stdout, res.stderr)
		}
		c.Step("Verify concepts/index.md compiled and table cells stay separated in FTS5", func() {
			hit := mustJSON(c, runBF(c, "", "", nil, "query", "AlphaToken BetaToken", "--brain", dir, "--json").stdout)
			if tot, _ := hit["total"].(float64); tot < 1 {
				c.Fatalf("table query missed: %+v", hit)
			}
			idx := mustJSON(c, runBF(c, "", "", nil, "read", "concepts/index.md", "--brain", dir, "--json").stdout)
			if idx["ref"] != "concepts/index.md" {
				c.Fatalf("concepts/index.md missing: %+v", idx)
			}
		})
		c.Step("Verify view export drops private section below ../ link", func() {
			expDir := filepath.Join(c.TempDir(), "shared")
			if res := runBF(c, "", "", nil, "view", "export", "shared", expDir, "--brain", dir); res.code != 0 {
				c.Fatalf("view export: %s %s", res.stdout, res.stderr)
			}
			leak := mustJSON(c, runBF(c, "", "", nil, "query", "LEAKMARKER", "--brain", expDir, "--json").stdout)
			if tot, _ := leak["total"].(float64); tot != 0 {
				c.Fatalf("privacy leak detected in view export: %+v", leak)
			}
		})
		c.Step("Verify bf logs -n 2 returns at most 2 entries", func() {
			logPath := filepath.Join(dir, "logs/poller.jsonl")
			if err := os.MkdirAll(filepath.Dir(logPath), 0o700); err != nil {
				c.Fatalf("mkdir logs: %v", err)
			}
			lines := `{"time":"2026-01-01T00:00:01Z","loop":"poller","message":"a"}` + "\n" +
				`{"time":"2026-01-01T00:00:02Z","loop":"poller","message":"b"}` + "\n" +
				`{"time":"2026-01-01T00:00:03Z","loop":"poller","message":"c"}` + "\n"
			if err := os.WriteFile(logPath, []byte(lines), 0o600); err != nil {
				c.Fatalf("write logs: %v", err)
			}
			res := mustJSON(c, runBF(c, "", "", nil, "logs", "poller", "-n", "2", "--brain", dir, "--json").stdout)
			if cnt, _ := res["count"].(float64); cnt != 2 {
				c.Fatalf("logs -n 2 returned count=%v, want 2: %+v", res["count"], res)
			}
		})
		c.Step("Verify legacy v40 loop state fails closed on run and check", func() {
			legacy := filepath.Join(dir, ".bf/state/poller.json")
			if err := os.MkdirAll(filepath.Dir(legacy), 0o700); err != nil {
				c.Fatalf("mkdir .bf/state: %v", err)
			}
			if err := os.WriteFile(legacy, []byte(`{"name":"poller","paused":true}`), 0o600); err != nil {
				c.Fatalf("write legacy state: %v", err)
			}
			if res := runBF(c, "", "", nil, "run", "--due", "--brain", dir, "--json"); res.code == 0 || !strings.Contains(res.stderr, "legacy_state") {
				c.Fatalf("expected legacy_state failure on bf run --due, got code=%d stderr=%q", res.code, res.stderr)
			}
			if res := runBF(c, "", "", nil, "check", "--brain", dir, "--json"); res.code == 0 || !strings.Contains(res.stdout, "legacy_state") {
				c.Fatalf("expected legacy_state error on bf check, got code=%d stdout=%q", res.code, res.stdout)
			}
		})
	})
}
