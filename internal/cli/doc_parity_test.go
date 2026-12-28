package cli

import (
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"

	urfave "github.com/urfave/cli/v3"

	"github.com/fmind/brain-framework/v44/internal/model"
)

func TestDocsReferenceParity(t *testing.T) {
	t.Parallel()
	raw, err := os.ReadFile(filepath.Join("..", "..", "docs", "reference.md"))
	if err != nil {
		t.Fatal(err)
	}
	doc := string(raw)
	if want := fmt.Sprintf("version: %d", model.FormatVersion); !strings.Contains(doc, want) {
		t.Errorf("docs/reference.md missing %q", want)
	}
	if !strings.Contains(doc, `bf schema [bf\|record\|eval]`) && !strings.Contains(doc, "bf schema [bf|record|eval]") {
		t.Errorf("docs/reference.md missing bf schema [bf|record|eval]")
	}
	_, rest, ok := strings.Cut(doc, "## CLI commands")
	table, _, ok2 := strings.Cut(rest, "## Exit codes")
	if !ok || !ok2 {
		t.Fatal("docs/reference.md missing CLI commands / Exit codes markers")
	}
	root := buildRootCommand(&runtimeEnv{})
	globals := map[string]bool{}
	for _, f := range root.Flags {
		for _, n := range f.Names() {
			globals[n] = len(n) > 1
		}
	}
	check := func(prefix, name string, flags []urfave.Flag) {
		if !strings.Contains(table, "`"+prefix) {
			t.Errorf("docs/reference.md missing command %q", name)
		}
		for _, f := range flags {
			for _, n := range f.Names() {
				if len(n) > 1 && !globals[n] && !strings.Contains(table, "--"+n) {
					t.Errorf("docs/reference.md missing --%s (%s)", n, name)
				}
			}
		}
	}
	for _, cmd := range root.Commands {
		check("bf "+cmd.Name, cmd.Name, cmd.Flags)
		for _, sub := range cmd.Commands {
			check("bf "+cmd.Name+" "+sub.Name, cmd.Name+" "+sub.Name, sub.Flags)
		}
	}
}
