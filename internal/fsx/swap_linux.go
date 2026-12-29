//go:build linux

package fsx

import (
	"errors"
	"fmt"
	"path/filepath"

	"golang.org/x/sys/unix"
)

func exchangeDir(parentFD int, parentDir, stageName, destName string) error {
	err := unix.Renameat2(parentFD, stageName, parentFD, destName, unix.RENAME_EXCHANGE)
	if err == nil {
		return nil
	}
	if errors.Is(err, unix.EINVAL) || errors.Is(err, unix.ENOSYS) || errors.Is(err, unix.EOPNOTSUPP) {
		return errExchangeUnsupported
	}
	return fmt.Errorf("exchange %s and %s: %w", filepath.Join(parentDir, stageName), filepath.Join(parentDir, destName), err)
}
