//go:build linux

package fsx

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"syscall"

	"golang.org/x/sys/unix"
)

// SwapDirAtomic atomically replaces destName with stageName inside parentDir.
// On Linux it uses renameat2(RENAME_EXCHANGE) when destName already exists so
// concurrent readers never observe a missing destination directory, falling back
// to backup-rename on filesystems that return EINVAL/ENOSYS/EOPNOTSUPP.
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
	parentFD, err := unix.Open(parentDir, dirOpenFlags, 0)
	if err != nil {
		return fmt.Errorf("open parent %q: %w", parentDir, err)
	}
	defer func() { _ = unix.Close(parentFD) }()

	parentRoot, err := os.OpenRoot(parentDir)
	if err != nil {
		return err
	}
	defer func() { _ = parentRoot.Close() }()

	if err := verifySameParentDir(parentFD, parentRoot, parentDir); err != nil {
		return err
	}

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
		return unix.Fsync(parentFD)
	}

	err = unix.Renameat2(parentFD, stageName, parentFD, destName, unix.RENAME_EXCHANGE)
	if err == nil {
		rmErr := RemoveTreeNoFollow(parentRoot, stageName)
		syncErr := unix.Fsync(parentFD)
		return errors.Join(rmErr, syncErr)
	}
	if !errors.Is(err, unix.EINVAL) && !errors.Is(err, unix.ENOSYS) && !errors.Is(err, unix.EOPNOTSUPP) {
		return fmt.Errorf("exchange %s and %s: %w", filepath.Join(parentDir, stageName), filepath.Join(parentDir, destName), err)
	}
	return swapDirFallback(parentRoot, parentFD, stageName, destName)
}

func swapDirFallback(parentRoot *os.Root, parentFD int, stageName, destName string) error {
	backup := destName + ".old-swap-" + randomHex8()
	if err := parentRoot.Rename(destName, backup); err != nil {
		return err
	}
	if err := parentRoot.Rename(stageName, destName); err != nil {
		_ = parentRoot.Rename(backup, destName)
		return err
	}
	rmErr := RemoveTreeNoFollow(parentRoot, backup)
	syncErr := syscall.Fsync(parentFD)
	return errors.Join(rmErr, syncErr)
}
