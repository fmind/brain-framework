package bf_test

import (
	"go/ast"
	"go/parser"
	"go/token"
	"io/fs"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
)

const archModulePath = "github.com/fmind/brain-framework/v45"

var archSkipDirs = map[string]bool{
	".git":     true,
	"claims":   true,
	"dist":     true,
	"docs":     true,
	"examples": true,
	"skills":   true,
	"tmp":      true,
}

func classifyBFLayer(rel string) (int, bool) {
	switch rel {
	case ".", "internal/model", "internal/fsx", "internal/cronexpr":
		return 0, true
	case "internal/yaml12", "internal/state":
		return 1, true
	case "internal/config", "internal/markdown":
		return 2, true
	case "internal/index", "internal/schedule":
		return 3, true
	case "internal/records":
		return 4, true
	case "internal/retrieve", "internal/runtime":
		return 5, true
	case "internal/eval":
		return 6, true
	case "internal/health":
		return 7, true
	case "internal/render":
		return 8, true
	case "internal/tui":
		return 9, true
	case "internal/cli":
		return 10, true
	case "cmd/bf", "cmd/bf-bench":
		return 11, true
	default:
		return 0, false
	}
}

func walkBFProdGo(t *testing.T, mode parser.Mode, fn func(relPath, relDir string, file *ast.File)) {
	t.Helper()
	fset := token.NewFileSet()
	err := filepath.WalkDir(".", func(p string, d fs.DirEntry, walkErr error) error {
		if walkErr != nil {
			return walkErr
		}
		if d.IsDir() {
			if p != "." && (archSkipDirs[d.Name()] || strings.HasPrefix(d.Name(), ".")) {
				return filepath.SkipDir
			}
			return nil
		}
		if !strings.HasSuffix(d.Name(), ".go") || strings.HasSuffix(d.Name(), "_test.go") {
			return nil
		}
		rel := filepath.ToSlash(p)
		dir := filepath.ToSlash(filepath.Dir(p))
		file, parseErr := parser.ParseFile(fset, p, nil, mode)
		if parseErr != nil {
			return parseErr
		}
		fn(rel, dir, file)
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
}

func TestPackageImportDAG(t *testing.T) {
	t.Parallel()
	var violations []string
	walkBFProdGo(t, parser.ImportsOnly, func(relPath, relDir string, file *ast.File) {
		isStandaloneTool := relDir == "internal/covcheck"
		srcLayer, ok := classifyBFLayer(relDir)
		if !isStandaloneTool && !ok {
			violations = append(violations, relPath+": unclassified package "+relDir)
			return
		}
		for _, imp := range file.Imports {
			raw, err := strconv.Unquote(imp.Path.Value)
			if err != nil {
				violations = append(violations, relPath+": bad import "+imp.Path.Value)
				continue
			}
			var dstRel string
			switch {
			case raw == archModulePath:
				dstRel = "."
			case strings.HasPrefix(raw, archModulePath+"/"):
				dstRel = strings.TrimPrefix(raw, archModulePath+"/")
			default:
				continue
			}
			if isStandaloneTool {
				violations = append(violations, relPath+": standalone tool must not import module package "+dstRel)
				continue
			}
			if dstRel == "internal/covcheck" {
				violations = append(violations, relPath+": production package must not import internal/covcheck")
				continue
			}
			dstLayer, ok := classifyBFLayer(dstRel)
			if !ok {
				violations = append(violations, relPath+": unclassified import "+dstRel)
				continue
			}
			if dstLayer > srcLayer || (dstLayer == srcLayer && dstRel != relDir) {
				violations = append(violations, relPath+": forbidden layer edge "+relDir+" -> "+dstRel)
			}
		}
	})
	if len(violations) > 0 {
		t.Fatalf("architecture DAG violations:\n%s", strings.Join(violations, "\n"))
	}
}

func TestNoOSExitOrInitInInternal(t *testing.T) {
	t.Parallel()
	var violations []string
	walkBFProdGo(t, 0, func(relPath, relDir string, file *ast.File) {
		for _, decl := range file.Decls {
			if fn, ok := decl.(*ast.FuncDecl); ok && fn.Recv == nil && fn.Name.Name == "init" {
				violations = append(violations, relPath+": forbidden func init()")
			}
		}
		if strings.HasPrefix(relDir, "cmd/") || relDir == "internal/covcheck" {
			return
		}
		osAliases := map[string]bool{}
		for _, imp := range file.Imports {
			raw, err := strconv.Unquote(imp.Path.Value)
			if err != nil || raw != "os" {
				continue
			}
			alias := "os"
			if imp.Name != nil {
				alias = imp.Name.Name
			}
			if alias != "_" && alias != "." {
				osAliases[alias] = true
			}
		}
		if len(osAliases) == 0 {
			return
		}
		ast.Inspect(file, func(n ast.Node) bool {
			call, ok := n.(*ast.CallExpr)
			if !ok {
				return true
			}
			sel, ok := call.Fun.(*ast.SelectorExpr)
			if !ok || sel.Sel.Name != "Exit" {
				return true
			}
			if ident, ok := sel.X.(*ast.Ident); ok && osAliases[ident.Name] {
				violations = append(violations, relPath+": forbidden "+ident.Name+".Exit call")
			}
			return true
		})
	})
	if len(violations) > 0 {
		t.Fatalf("policy violations:\n%s", strings.Join(violations, "\n"))
	}
}
