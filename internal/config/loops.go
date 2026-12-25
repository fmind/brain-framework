package config

import (
	"bytes"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"slices"
	"strings"

	"github.com/fmind/brain-framework/v41/internal/fsx"
	"github.com/fmind/brain-framework/v41/internal/model"
)

// ResolveLoopArgv returns the loop's explicit argv or resolves an executable
// (+x, #! shebang, non-symlink dir/file, owned by euid, not group/world-writable)
// convention script under sensors/, routines/, or agents/.
func ResolveLoopArgv(store *fsx.Store, loop LoopSpec) ([]string, error) {
	if len(loop.Run) > 0 {
		if strings.Contains(loop.Run[0], "{{") && strings.Contains(loop.Run[0], "}}") {
			return nil, model.NewRuntimeError("config_error", fmt.Sprintf("loop %s: placeholders are forbidden in run[0]", loop.Name), nil)
		}
		return slices.Clone(loop.Run), nil
	}
	matches, err := findConventionScripts(store, loop.Name)
	if err != nil {
		return nil, err
	}
	if len(matches) != 1 {
		if len(matches) == 0 {
			return nil, model.NewRuntimeError("config_error", fmt.Sprintf("loop %s: no run command or executable script found under sensors/, routines/, or agents/", loop.Name), nil)
		}
		return nil, model.NewRuntimeError("config_error", fmt.Sprintf("loop %s: ambiguous convention scripts %v; set run: explicitly", loop.Name, matches), nil)
	}
	rel := matches[0]
	f, info, err := fsx.OpenRegularNoFollow(store.Root(), rel, false)
	if err != nil {
		return nil, model.NewRuntimeError("config_error", fmt.Sprintf("loop %s: %s: %v", loop.Name, rel, err), err)
	}
	defer func() { _ = f.Close() }()
	if err := fsx.CheckOwnerInfo(info, rel); err != nil {
		return nil, model.NewRuntimeError("config_error", fmt.Sprintf("loop %s: %s is not owned by current user", loop.Name, rel), err)
	}
	perm := info.Mode().Perm()
	if perm&0o022 != 0 {
		return nil, model.NewRuntimeError("config_error", fmt.Sprintf("loop %s: %s must not be group/world-writable (mode %04o)", loop.Name, rel, perm), nil)
	}
	if perm&0o111 == 0 {
		return nil, model.NewRuntimeError("config_error", fmt.Sprintf("loop %s: %s must be executable (+x) with a shebang (or set run: explicitly)", loop.Name, rel), nil)
	}
	if err := verifyShebang(f, loop.Name, rel); err != nil {
		return nil, err
	}
	return []string{filepath.FromSlash(store.Abs(rel))}, nil
}

func verifyShebang(f *os.File, loopName, rel string) error {
	var head [256]byte
	n, err := f.ReadAt(head[:], 0)
	if err != nil && err != io.EOF {
		return model.NewRuntimeError("config_error", fmt.Sprintf("loop %s: read %s: %v", loopName, rel, err), err)
	}
	data := head[:n]
	if len(data) < 3 || data[0] != '#' || data[1] != '!' {
		return model.NewRuntimeError("config_error", fmt.Sprintf("loop %s: %s must start with a #! shebang (or set run: explicitly)", loopName, rel), nil)
	}
	line, _, _ := bytes.Cut(data[2:], []byte{'\n'})
	if len(bytes.TrimSpace(line)) == 0 {
		return model.NewRuntimeError("config_error", fmt.Sprintf("loop %s: %s has an empty #! shebang", loopName, rel), nil)
	}
	return nil
}

func findConventionScripts(store *fsx.Store, name string) ([]string, error) {
	var matches []string
	for _, dir := range loopDirs {
		dinfo, derr := store.Root().Lstat(dir)
		if derr != nil {
			if fsx.IsNotExist(derr) {
				continue
			}
			return nil, model.NewRuntimeError("config_error", fmt.Sprintf("loop %s: inspect %s: %v", name, dir, derr), derr)
		}
		if dinfo.Mode()&os.ModeSymlink != 0 {
			return nil, model.NewRuntimeError("config_error", fmt.Sprintf("loop %s: refusing symlink directory %s", name, dir), fsx.ErrSymlink)
		}
		if !dinfo.IsDir() {
			continue
		}
		for _, ext := range []string{"", ".sh", ".py"} {
			rel := dir + "/" + name + ext
			info, err := store.Root().Lstat(rel)
			if err != nil {
				if fsx.IsNotExist(err) {
					continue
				}
				return nil, model.NewRuntimeError("config_error", fmt.Sprintf("loop %s: inspect %s: %v", name, rel, err), err)
			}
			if info.Mode()&os.ModeSymlink != 0 {
				return nil, model.NewRuntimeError("config_error", fmt.Sprintf("loop %s: refusing symlink %s", name, rel), fsx.ErrSymlink)
			}
			if info.Mode().IsRegular() {
				matches = append(matches, rel)
			}
		}
	}
	return matches, nil
}
