//go:build unix

package fsx

import (
	"errors"
	"fmt"
	"os"
	"strings"
	"syscall"

	"golang.org/x/sys/unix"
)

var errExchangeUnsupported = errors.New("atomic directory exchange unsupported")

// SwapDirAtomic atomically replaces destName with stageName inside parentDir.
// On Linux and Darwin it uses native atomic directory exchange when destName
// exists, falling back to randomized backup-rename with rollback on filesystems
// or platforms without exchange support.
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
	destExists, err := validateSwapDest(parentRoot, destName)
	if err != nil {
		return err
	}
	if !destExists {
		if err := parentRoot.Rename(stageName, destName); err != nil {
			return err
		}
		return syncDirFD(parentFD)
	}
	err = exchangeDir(parentFD, parentDir, stageName, destName)
	if err == nil {
		rmErr := RemoveTreeNoFollow(parentRoot, stageName)
		return errors.Join(rmErr, syncDirFD(parentFD))
	}
	if !errors.Is(err, errExchangeUnsupported) {
		return err
	}
	return swapDirFallback(parentRoot, parentFD, stageName, destName)
}

func validateSwapDest(parentRoot *os.Root, destName string) (bool, error) {
	destInfo, err := parentRoot.Lstat(destName)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return false, nil
		}
		return false, err
	}
	if destInfo.Mode()&os.ModeSymlink != 0 || !destInfo.IsDir() {
		return false, fmt.Errorf("%w: %s", ErrNonRegular, destName)
	}
	if err := CheckOwnerInfo(destInfo, destName); err != nil {
		return false, err
	}
	return true, nil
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
	return errors.Join(rmErr, syncDirFD(parentFD))
}

func verifySameParentDir(parentFD int, parentRoot *os.Root, parentDir string) error {
	var fdStat unix.Stat_t
	if err := unix.Fstat(parentFD, &fdStat); err != nil {
		return err
	}
	rootInfo, err := parentRoot.Stat(".")
	if err != nil {
		return err
	}
	st, ok := rootInfo.Sys().(*syscall.Stat_t)
	if !ok || fdStat.Dev != st.Dev || fdStat.Ino != st.Ino {
		return fmt.Errorf("parent directory changed during swap: %s", parentDir)
	}
	return nil
}

func syncDirFD(fd int) error {
	if err := unix.Fsync(fd); err != nil && !errors.Is(err, syscall.EINVAL) {
		return err
	}
	return nil
}
