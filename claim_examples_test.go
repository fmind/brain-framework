package bf_test

import (
	"io/fs"
	"os"
	"path/filepath"
	"testing"

	"github.com/fmind/go-claims"
)

func TestExampleBrainEndToEnd(t *testing.T) {
	t.Parallel()
	modNotes.Test(t, claims.Spec{
		ID:          "EXAMPLE-BRAIN",
		Title:       "Bundled examples/brain builds, passes checks, runs loops, and answers retrieval queries",
		Description: "Copying examples/brain to a temp directory and running the compiled Go bf binary succeeds across build, check, review, query, read, and loop execution.",
		Tags:        []string{"examples"},
	}, func(c *claims.C) {
		dest := filepath.Join(c.TempDir(), "example")
		if err := copyDirTree("examples/brain", dest); err != nil {
			c.Fatalf("copy examples/brain: %v", err)
		}
		if res := runBF(c, "", "", nil, "run", "issues", "digest", "--brain", dest); res.code != 0 {
			c.Fatalf("run issues digest failed: code=%d out=%q err=%q", res.code, res.stdout, res.stderr)
		}
		if res := runBF(c, "", "", nil, "build", "--brain", dest); res.code != 0 {
			c.Fatalf("build failed: code=%d out=%q err=%q", res.code, res.stdout, res.stderr)
		}
		if res := runBF(c, "", "", nil, "check", "--brain", dest); res.code != 0 {
			c.Fatalf("check failed: code=%d out=%q err=%q", res.code, res.stdout, res.stderr)
		}
		rev := mustJSON(c, runBF(c, "", "", nil, "review", "--brain", dest, "--json").stdout)
		if rev["total_tasks_open"] != float64(1) {
			c.Fatalf("unexpected open tasks: %+v", rev)
		}
		hits := mustJSON(c, runBF(c, "", "", nil, "query", "keyboard navigation", "--brain", dest, "--json").stdout)
		tot, ok := hits["total"].(float64)
		if hits["engine"] != "fts5" || !ok || tot < 1 {
			c.Fatalf("unexpected query hits: %+v", hits)
		}
		alias := mustJSON(c, runBF(c, "", "", nil, "read", "policy:launch", "--brain", dest, "--json").stdout)
		if alias["ref"] != "concepts/launch-policy.md" {
			c.Fatalf("unexpected alias read: %+v", alias)
		}
		ev := mustJSON(c, runBF(c, "", "", nil, "eval", "--brain", dest, "--json").stdout)
		if ok, _ := ev["ok"].(bool); !ok || ev["total"] != float64(5) || ev["mrr"] != float64(1) {
			c.Fatalf("unexpected eval result: %+v", ev)
		}
	})
}

func copyDirTree(src, dst string) error {
	return filepath.WalkDir(src, func(path string, d fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		rel, err := filepath.Rel(src, path)
		if err != nil {
			return err
		}
		target := filepath.Join(dst, rel)
		if d.IsDir() {
			return os.MkdirAll(target, 0o700)
		}
		info, err := d.Info()
		if err != nil {
			return err
		}
		data, err := os.ReadFile(path)
		if err != nil {
			return err
		}
		return os.WriteFile(target, data, info.Mode().Perm())
	})
}
