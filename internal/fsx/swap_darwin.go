//go:build darwin

package fsx

import (
	"errors"
	"fmt"
	"path/filepath"

	"golang.org/x/sys/unix"
)

func exchangeDir(parentFD int, parentDir, stageName, destName string) error {
	err := unix.RenameatxNp(parentFD, stageName, parentFD, destName, unix.RENAME_SWAP)
	if err == nil {
		return nil
	}
	if errors.Is(err, unix.EINVAL) || errors.Is(err, unix.ENOSYS) || errors.Is(err, unix.ENOTSUP) {
		return errExchangeUnsupported
	}
	return fmt.Errorf("swap %s and %s: %w", filepath.Join(parentDir, stageName), filepath.Join(parentDir, destName), err)
}
