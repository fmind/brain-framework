//go:build linux || darwin

package fsx

import (
	"fmt"
	"os"
	"syscall"

	"golang.org/x/sys/unix"
)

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
