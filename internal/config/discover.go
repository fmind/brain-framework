package config

import (
	"fmt"
	"os"
	"path/filepath"
	"strings"

	"github.com/fmind/brain-framework/v44/internal/fsx"
	"github.com/fmind/brain-framework/v44/internal/model"
)

// Discovery holds the resolved brain root path and whether cwd is inside it.
type Discovery struct {
	Root   string
	Inside bool
}

// DiscoverBrain resolves the brain root following precedence:
// --brain PATH > nearest enclosing owned bf.yaml > BF_BRAIN > ~/brain.
// When BF_VIEW is set, brain resolution locks fail-closed (bug fix vs v40).
func DiscoverBrain(flagBrain, cwd, envBrain, envView string) (Discovery, error) {
	flagBrain = strings.TrimSpace(flagBrain)
	envBrain = strings.TrimSpace(envBrain)
	envView = strings.TrimSpace(envView)
	if cwd == "" {
		wd, err := os.Getwd()
		if err != nil {
			return Discovery{}, model.NewRuntimeError("cwd_error", "cannot determine working directory", err)
		}
		cwd = wd
	}
	absCWD, err := filepath.Abs(cwd)
	if err != nil {
		return Discovery{}, err
	}

	if envView != "" {
		return discoverViewLocked(flagBrain, absCWD, envBrain)
	}
	if flagBrain != "" {
		target, err := resolveBrainPath(flagBrain)
		if err != nil {
			return Discovery{}, err
		}
		return Discovery{Root: target, Inside: isWithin(absCWD, target)}, nil
	}
	if enc := findEnclosingBrain(absCWD); enc != "" {
		return Discovery{Root: enc, Inside: true}, nil
	}
	if envBrain != "" {
		target, err := resolveBrainPath(envBrain)
		if err != nil {
			return Discovery{}, err
		}
		return Discovery{Root: target, Inside: isWithin(absCWD, target)}, nil
	}
	def, err := ExpandHome("~/brain")
	if err != nil {
		return Discovery{}, err
	}
	absDef, err := filepath.Abs(def)
	if err != nil {
		return Discovery{}, err
	}
	return Discovery{Root: absDef, Inside: isWithin(absCWD, absDef)}, nil
}

func discoverViewLocked(flagBrain, absCWD, envBrain string) (Discovery, error) {
	// Decision / v40 bug fix: whenever BF_VIEW is active, lock the target brain strictly.
	var locked string
	switch {
	case envBrain != "":
		var err error
		locked, err = resolveBrainPath(envBrain)
		if err != nil {
			return Discovery{}, err
		}
	case findEnclosingBrain(absCWD) != "":
		locked = findEnclosingBrain(absCWD)
	default:
		return Discovery{}, model.NewUsageError("BF_VIEW requires BF_BRAIN (or running inside a brain)")
	}
	if flagBrain != "" {
		cand, err := resolveBrainPath(flagBrain)
		if err != nil {
			return Discovery{}, err
		}
		if cand != locked {
			return Discovery{}, model.NewUsageError("cannot override brain with --brain while BF_VIEW is active")
		}
	}
	return Discovery{Root: locked, Inside: isWithin(absCWD, locked)}, nil
}

func resolveBrainPath(raw string) (string, error) {
	exp, err := ExpandHome(raw)
	if err != nil {
		return "", err
	}
	abs, err := filepath.Abs(exp)
	if err != nil {
		return "", err
	}
	return filepath.Clean(abs), nil
}

func findEnclosingBrain(start string) string {
	cur := filepath.Clean(start)
	for {
		if isOwnedBrain(cur) {
			return cur
		}
		parent := filepath.Dir(cur)
		if parent == cur {
			return ""
		}
		cur = parent
	}
}

func isOwnedBrain(dir string) bool {
	info, err := os.Lstat(dir)
	if err != nil || info.Mode()&os.ModeSymlink != 0 || !info.IsDir() {
		return false
	}
	if err := fsx.CheckOwnerInfo(info, dir); err != nil {
		return false
	}
	cfgPath := filepath.Join(dir, "bf.yaml")
	cinfo, err := os.Lstat(cfgPath)
	if err != nil || cinfo.Mode()&os.ModeSymlink != 0 || !cinfo.Mode().IsRegular() {
		return false
	}
	return fsx.CheckOwnerInfo(cinfo, cfgPath) == nil
}

func isWithin(path, base string) bool {
	rel, err := filepath.Rel(filepath.Clean(base), filepath.Clean(path))
	if err != nil {
		return false
	}
	return rel == "." || (rel != ".." && !strings.HasPrefix(rel, ".."+string(filepath.Separator)))
}

// ResolveView validates an active --view / BF_VIEW selection against cfg.
// Refuses conflicting --view overrides of BF_VIEW and refuses live views with exclude_attrs or source_filters.
func ResolveView(cfg *Config, flagView, envView string) (*ViewSpec, error) {
	flagView = strings.TrimSpace(flagView)
	envView = strings.TrimSpace(envView)
	if envView != "" && flagView != "" && flagView != envView {
		return nil, model.NewUsageError(fmt.Sprintf("cannot override BF_VIEW=%q with --view %q", envView, flagView))
	}
	name := envView
	if name == "" {
		name = flagView
	}
	if name == "" {
		return nil, nil //nolint:nilnil // nil view means no view restriction is active
	}
	spec, ok := cfg.Views[name]
	if !ok {
		return nil, model.NewUsageError(fmt.Sprintf("unknown view %q", name))
	}
	if spec.RequiresExport() {
		return nil, model.NewUsageError(fmt.Sprintf("view %q declares exclude_attrs or source_filters and cannot be used live; run bf view export %s <DEST>", name, name))
	}
	return &spec, nil
}

// ResolveSibling opens a declared sibling brain alias under cfg.Brains, verifying
// ownership and valid bf.yaml without following symlinks.
func ResolveSibling(parent *fsx.Store, cfg *Config, alias string) (*fsx.Store, *Config, error) {
	rawPath, ok := cfg.Brains[alias]
	if !ok {
		return nil, nil, model.NewUsageError(fmt.Sprintf("undeclared sibling brain %q", alias))
	}
	exp, err := ExpandHome(rawPath)
	if err != nil {
		return nil, nil, err
	}
	abs := exp
	if !filepath.IsAbs(abs) {
		abs = filepath.Join(parent.RootPath(), abs)
	}
	abs = filepath.Clean(abs)
	if !isOwnedBrain(abs) {
		return nil, nil, model.NewRuntimeError("sibling_error", fmt.Sprintf("sibling brain %q is missing or not owned by current user", alias), nil)
	}
	sibStore, err := fsx.OpenStore(abs)
	if err != nil {
		return nil, nil, err
	}
	sibCfg, err := Load(sibStore)
	if err != nil {
		_ = sibStore.Close()
		return nil, nil, err
	}
	return sibStore, sibCfg, nil
}

// SiblingRelRoots maps each declared sibling brain alias to its normalized "../..."
// POSIX path relative to parentRoot.
func SiblingRelRoots(parentRoot string, cfg *Config) map[string]string {
	out := make(map[string]string, len(cfg.Brains))
	baseReal, err := filepath.EvalSymlinks(parentRoot)
	if err != nil {
		baseReal = parentRoot
	}
	for alias, rawPath := range cfg.Brains {
		exp, err := ExpandHome(rawPath)
		if err != nil {
			continue
		}
		abs := exp
		if !filepath.IsAbs(abs) {
			abs = filepath.Join(parentRoot, abs)
		}
		sibReal, err := filepath.EvalSymlinks(abs)
		if err != nil {
			sibReal = abs
		}
		rel, err := filepath.Rel(baseReal, sibReal)
		if err != nil {
			continue
		}
		posixRel := filepath.ToSlash(rel)
		if posixRel == "." || strings.HasPrefix(posixRel, "../") {
			out[alias] = posixRel
		}
	}
	return out
}
