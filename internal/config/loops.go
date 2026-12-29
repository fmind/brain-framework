package config

import (
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"syscall"

	"github.com/fmind/brain-framework/v45/internal/fsx"
	"github.com/fmind/brain-framework/v45/internal/model"
)

// ResolveLoopArgv returns the loop's explicit argv after validating that run[0]
// is present and contains no placeholders.
func ResolveLoopArgv(loop LoopSpec) ([]string, error) {
	if len(loop.Run) == 0 {
		return nil, model.NewRuntimeError("config_error", fmt.Sprintf("loop %s: run command is required (set run: on loop or group)", loop.Name), nil)
	}
	if strings.Contains(loop.Run[0], "{{") && strings.Contains(loop.Run[0], "}}") {
		return nil, model.NewRuntimeError("config_error", fmt.Sprintf("loop %s: placeholders are forbidden in run[0]", loop.Name), nil)
	}
	return slices.Clone(loop.Run), nil
}

// ValidateLoopExecutable checks purely POSIX executable readiness for run[0]
// without inspecting file extensions or shebangs.
func ValidateLoopExecutable(store *fsx.Store, exe string) error {
	_, _, err := ResolveValidatedExecutable(store, exe)
	return err
}

const maxExecSymlinkHops = 16

// ResolveValidatedExecutable validates run[0] and returns the canonical regular
// file path to exec (execPath) along with the invocation argv[0] to preserve
// symlink/shim dispatch (such as sh -> dash, venv python, or mise shims).
func ResolveValidatedExecutable(store *fsx.Store, exe string) (execPath, argv0 string, err error) {
	if exe == "" {
		return "", "", model.NewRuntimeError("config_error", "loop executable is empty", nil)
	}
	if exe == "bf" {
		self, serr := os.Executable()
		if serr != nil {
			return "", "", model.NewRuntimeError("config_error", fmt.Sprintf("resolve bf executable: %v", serr), serr)
		}
		return self, self, nil
	}
	if hasInteriorDotDot(exe) {
		return "", "", model.NewRuntimeError("config_error", fmt.Sprintf("executable %q must not contain interior '..' segments", exe), fsx.ErrInvalidPath)
	}
	if !strings.Contains(exe, "/") {
		looked, lerr := exec.LookPath(exe)
		if lerr != nil {
			return "", "", model.NewRuntimeError("config_error", fmt.Sprintf("executable %q not found on PATH: %v", exe, lerr), lerr)
		}
		abs, aerr := filepath.Abs(looked)
		if aerr != nil {
			return "", "", model.NewRuntimeError("config_error", fmt.Sprintf("executable %q: %v", exe, aerr), aerr)
		}
		target, verr := resolveExternalOrBrainExecutable(store, abs, exe)
		if verr != nil {
			return "", "", verr
		}
		return target, abs, nil
	}
	if filepath.IsAbs(exe) {
		abs := filepath.Clean(exe)
		target, verr := resolveExternalOrBrainExecutable(store, abs, exe)
		if verr != nil {
			return "", "", verr
		}
		return target, abs, nil
	}
	cleaned := filepath.Clean(exe)
	if cleaned == ".." || strings.HasPrefix(cleaned, ".."+string(filepath.Separator)) {
		abs := filepath.Join(store.RootPath(), cleaned)
		target, verr := resolveExternalOrBrainExecutable(store, abs, exe)
		if verr != nil {
			return "", "", verr
		}
		return target, abs, nil
	}
	rel := filepath.ToSlash(cleaned)
	target, verr := validateBrainLocalExecutable(store, rel, exe)
	if verr != nil {
		return "", "", verr
	}
	return target, target, nil
}

// hasInteriorDotDot rejects ".." segments anywhere in an absolute path or after
// any non-dot segment in a relative path (preventing symlink/../file mismatches).
func hasInteriorDotDot(exe string) bool {
	isAbs := filepath.IsAbs(exe)
	seenNamed := false
	for seg := range strings.SplitSeq(filepath.ToSlash(exe), "/") {
		if seg == "" || seg == "." {
			continue
		}
		if seg == ".." {
			if isAbs || seenNamed {
				return true
			}
			continue
		}
		seenNamed = true
	}
	return false
}

func validateBrainLocalExecutable(store *fsx.Store, rel, display string) (string, error) {
	f, info, err := fsx.OpenRegularNoFollow(store.Root(), rel, false)
	if err != nil {
		return "", model.NewRuntimeError("config_error", fmt.Sprintf("executable %q: %v", display, err), err)
	}
	_ = f.Close()
	if err := fsx.CheckOwnerInfo(info, rel); err != nil {
		return "", model.NewRuntimeError("config_error", fmt.Sprintf("executable %q is not owned by current user", display), err)
	}
	perm := info.Mode().Perm()
	if perm&0o022 != 0 {
		return "", model.NewRuntimeError("config_error", fmt.Sprintf("executable %q must not be group/world-writable (mode %04o)", display, perm), nil)
	}
	if perm&0o111 == 0 {
		return "", model.NewRuntimeError("config_error", fmt.Sprintf("executable %q is not executable (mode %04o)", display, perm), nil)
	}
	return store.Abs(rel), nil
}

func canonicalBrainRoot(store *fsx.Store) string {
	root := store.RootPath()
	if evaled, err := filepath.EvalSymlinks(root); err == nil {
		return filepath.Clean(evaled)
	}
	return fsx.CanonicalizeOSPrefix(root)
}

func brainLocalRel(store *fsx.Store, brainCanon, abs string) (string, bool) {
	cleanAbs := filepath.Clean(abs)
	if fsx.IsWithin(store.RootPath(), cleanAbs) {
		if rel, err := filepath.Rel(store.RootPath(), cleanAbs); err == nil && rel != "." {
			return filepath.ToSlash(rel), true
		}
	}
	canonAbs := fsx.CanonicalizeOSPrefix(cleanAbs)
	if fsx.IsWithin(brainCanon, canonAbs) {
		if rel, err := filepath.Rel(brainCanon, canonAbs); err == nil && rel != "." {
			return filepath.ToSlash(rel), true
		}
	}
	return "", false
}

func resolveExternalOrBrainExecutable(store *fsx.Store, abs, display string) (string, error) {
	brainCanon := canonicalBrainRoot(store)
	if rel, inside := brainLocalRel(store, brainCanon, abs); inside {
		return validateBrainLocalExecutable(store, rel, display)
	}
	target, err := walkExternalExecutable(abs, display)
	if err != nil {
		return "", err
	}
	if rel, inside := brainLocalRel(store, brainCanon, target); inside {
		return validateBrainLocalExecutable(store, rel, display)
	}
	return validateExternalLeaf(target, display)
}

func walkExternalExecutable(abs, display string) (string, error) {
	curPath := fsx.CanonicalizeOSPrefix(filepath.Clean(abs))
	for hops := 0; hops <= maxExecSymlinkHops; {
		parts := splitAbsParts(curPath)
		if len(parts) == 0 {
			return "", model.NewRuntimeError("config_error", fmt.Sprintf("executable %q is not a regular file", display), fsx.ErrNonRegular)
		}
		resolved, nextPath, err := walkExternalParts(parts, display)
		if err != nil {
			return "", err
		}
		if resolved != "" {
			return resolved, nil
		}
		hops++
		if hops > maxExecSymlinkHops {
			return "", model.NewRuntimeError("config_error", fmt.Sprintf("executable %q exceeds maximum symlink depth", display), fsx.ErrSymlink)
		}
		curPath = fsx.CanonicalizeOSPrefix(filepath.Clean(nextPath))
	}
	return "", model.NewRuntimeError("config_error", fmt.Sprintf("executable %q exceeds maximum symlink depth", display), fsx.ErrSymlink)
}

func splitAbsParts(cleanAbs string) []string {
	trimmed := strings.TrimPrefix(filepath.ToSlash(cleanAbs), "/")
	if trimmed == "" {
		return nil
	}
	return strings.Split(trimmed, "/")
}

func walkExternalParts(parts []string, display string) (resolved, redirect string, err error) {
	cur := "/"
	for i, part := range parts {
		next := filepath.Join(cur, part)
		info, lerr := os.Lstat(next)
		if lerr != nil {
			return "", "", model.NewRuntimeError("config_error", fmt.Sprintf("executable %q: %v", display, lerr), lerr)
		}
		if oerr := checkExternalOwner(info, display, next); oerr != nil {
			return "", "", oerr
		}
		if info.Mode()&os.ModeSymlink != 0 {
			linkTarget, rerr := os.Readlink(next)
			if rerr != nil {
				return "", "", model.NewRuntimeError("config_error", fmt.Sprintf("executable %q: %v", display, rerr), rerr)
			}
			dest := linkTarget
			if !filepath.IsAbs(dest) {
				dest = filepath.Join(cur, dest)
			}
			if i+1 < len(parts) {
				dest = filepath.Join(append([]string{dest}, parts[i+1:]...)...)
			}
			return "", dest, nil
		}
		if i < len(parts)-1 {
			if !info.IsDir() {
				return "", "", model.NewRuntimeError("config_error", fmt.Sprintf("executable %q: %q is not a directory", display, next), fsx.ErrNonRegular)
			}
			if info.Mode()&os.ModeSticky == 0 && info.Mode().Perm()&0o002 != 0 {
				return "", "", model.NewRuntimeError("config_error", fmt.Sprintf("executable %q has world-writable parent directory %q (mode %04o)", display, next, info.Mode().Perm()), fsx.ErrMode)
			}
			cur = next
			continue
		}
		return next, "", nil
	}
	return "", "", model.NewRuntimeError("config_error", fmt.Sprintf("executable %q is not a regular file", display), fsx.ErrNonRegular)
}

func validateExternalLeaf(path, display string) (string, error) {
	f, info, err := fsx.OpenRegularAbsNoFollow(path, false)
	if err != nil {
		return "", model.NewRuntimeError("config_error", fmt.Sprintf("executable %q: %v", display, err), err)
	}
	_ = f.Close()
	if err := checkExternalOwner(info, display, path); err != nil {
		return "", err
	}
	perm := info.Mode().Perm()
	if perm&0o022 != 0 {
		return "", model.NewRuntimeError("config_error", fmt.Sprintf("executable %q must not be group/world-writable (mode %04o)", display, perm), nil)
	}
	if perm&0o111 == 0 {
		return "", model.NewRuntimeError("config_error", fmt.Sprintf("executable %q is not executable (mode %04o)", display, perm), errors.New("not executable"))
	}
	return path, nil
}

func checkExternalOwner(info os.FileInfo, display, path string) error {
	st, ok := info.Sys().(*syscall.Stat_t)
	if !ok {
		return model.NewRuntimeError("config_error", fmt.Sprintf("executable %q: stat metadata unavailable for %q", display, path), nil)
	}
	if st.Uid != 0 && int(st.Uid) != os.Geteuid() {
		return model.NewRuntimeError("config_error", fmt.Sprintf("executable %q path %q must be owned by root or current user", display, path), fsx.ErrOwnership)
	}
	return nil
}
