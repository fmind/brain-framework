//go:build unix && !linux && !darwin

package fsx

import (
	"errors"
	"fmt"
	"os"
	"strings"
	"syscall"
)

// SwapDirAtomic replaces destName with stageName inside parentDir with rollback
// on rename error, using a randomized backup name to avoid collisions on crash recovery.
func SwapDirAtomic(parentDir, stageName, destName string) error {
	if err := ValidateRel(stageName); err != nil {
		return err
	}
	if err := ValidateRel(destName); err != nil {
		return err
	}
	if strings.Contains(stageName, "/") || strings.Contains(destName, "/") {
		return fmt.Errorf("swap names must be single directory segments: %q, %q", stageName, destName)
	}
	parentRoot, err := os.OpenRoot(parentDir)
	if err != nil {
		return err
	}
	defer func() { _ = parentRoot.Close() }()

	destInfo, destErr := parentRoot.Lstat(destName)
	destExists := destErr == nil
	if destErr != nil && !errors.Is(destErr, os.ErrNotExist) {
		return destErr
	}
	if destExists && (destInfo.Mode()&os.ModeSymlink != 0 || !destInfo.IsDir()) {
		return fmt.Errorf("%w: %s", ErrNonRegular, destName)
	}
	if destExists {
		if err := CheckOwnerInfo(destInfo, destName); err != nil {
			return err
		}
	}
	if !destExists {
		if err := parentRoot.Rename(stageName, destName); err != nil {
			return err
		}
		return SyncDir(parentRoot, ".")
	}
	backup := destName + ".old-swap-" + randomHex8()
	if err := parentRoot.Rename(destName, backup); err != nil {
		return err
	}
	if err := parentRoot.Rename(stageName, destName); err != nil {
		_ = parentRoot.Rename(backup, destName)
		return err
	}
	rmErr := RemoveTreeNoFollow(parentRoot, backup)
	syncErr := SyncDir(parentRoot, ".")
	if syncErr != nil && errors.Is(syncErr, syscall.EINVAL) {
		syncErr = nil
	}
	return errors.Join(rmErr, syncErr)
}
