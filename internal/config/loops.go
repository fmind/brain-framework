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

	"github.com/fmind/brain-framework/v42/internal/fsx"
	"github.com/fmind/brain-framework/v42/internal/model"
)

// ResolveLoopArgv returns the loop's explicit argv after validating that run[0]
// is present and contains no placeholders.
func ResolveLoopArgv(_ *fsx.Store, loop LoopSpec) ([]string, error) {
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
	if exe == "" {
		return model.NewRuntimeError("config_error", "loop executable is empty", nil)
	}
	if exe == "bf" {
		return nil
	}
	if !strings.Contains(exe, "/") {
		if _, err := exec.LookPath(exe); err != nil {
			return model.NewRuntimeError("config_error", fmt.Sprintf("executable %q not found on PATH: %v", exe, err), err)
		}
		return nil
	}
	if filepath.IsAbs(exe) {
		return validateExternalExecutable(exe)
	}
	cleaned := filepath.Clean(exe)
	if cleaned == ".." || strings.HasPrefix(cleaned, ".."+string(filepath.Separator)) {
		return validateExternalExecutable(filepath.Join(store.RootPath(), cleaned))
	}
	rel := filepath.ToSlash(cleaned)
	f, info, err := fsx.OpenRegularNoFollow(store.Root(), rel, false)
	if err != nil {
		return model.NewRuntimeError("config_error", fmt.Sprintf("executable %q: %v", exe, err), err)
	}
	_ = f.Close()
	if err := fsx.CheckOwnerInfo(info, rel); err != nil {
		return model.NewRuntimeError("config_error", fmt.Sprintf("executable %q is not owned by current user", exe), err)
	}
	perm := info.Mode().Perm()
	if perm&0o022 != 0 {
		return model.NewRuntimeError("config_error", fmt.Sprintf("executable %q must not be group/world-writable (mode %04o)", exe, perm), nil)
	}
	if perm&0o111 == 0 {
		return model.NewRuntimeError("config_error", fmt.Sprintf("executable %q is not executable (mode %04o)", exe, perm), nil)
	}
	return nil
}

func validateExternalExecutable(path string) error {
	info, err := os.Stat(path)
	if err != nil {
		return model.NewRuntimeError("config_error", fmt.Sprintf("executable %q: %v", path, err), err)
	}
	if !info.Mode().IsRegular() {
		return model.NewRuntimeError("config_error", fmt.Sprintf("executable %q is not a regular file", path), fsx.ErrNonRegular)
	}
	st, ok := info.Sys().(*syscall.Stat_t)
	if !ok {
		return model.NewRuntimeError("config_error", fmt.Sprintf("executable %q: stat metadata unavailable", path), nil)
	}
	if st.Uid != 0 && int(st.Uid) != os.Geteuid() {
		return model.NewRuntimeError("config_error", fmt.Sprintf("executable %q must be owned by root or current user", path), fsx.ErrOwnership)
	}
	perm := info.Mode().Perm()
	if perm&0o022 != 0 {
		return model.NewRuntimeError("config_error", fmt.Sprintf("executable %q must not be group/world-writable (mode %04o)", path, perm), nil)
	}
	if perm&0o111 == 0 {
		return model.NewRuntimeError("config_error", fmt.Sprintf("executable %q is not executable (mode %04o)", path, perm), errors.New("not executable"))
	}
	return nil
}
