//go:build unix

package fsx

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"syscall"
	"time"
)

// Lock holds an exclusive advisory flock descriptor pinned to a confined lock file.
type Lock struct {
	file *os.File
	rel  string
}

// Release unlocks and closes the underlying lock descriptor.
func (l *Lock) Release() error {
	if l == nil || l.file == nil {
		return nil
	}
	unlockErr := syscall.Flock(int(l.file.Fd()), syscall.LOCK_UN)
	closeErr := l.file.Close()
	l.file = nil
	return errors.Join(unlockErr, closeErr)
}

// Rel returns the lock file's brain-relative path.
func (l *Lock) Rel() string {
	if l == nil {
		return ""
	}
	return l.rel
}

// AcquireLock acquires an exclusive advisory flock on rel inside root, verifying
// regular file type, owner UID, 0600 permissions, and inode identity post-flock.
func AcquireLock(root *os.Root, rel string, wait time.Duration) (*Lock, error) {
	if err := ValidateRel(rel); err != nil {
		return nil, err
	}
	dir := filepath.ToSlash(filepath.Dir(rel))
	if dir != "." {
		if err := EnsureDir(root, dir, true); err != nil {
			return nil, err
		}
	}
	if err := rejectSymlinkComponents(root, rel); err != nil {
		return nil, err
	}
	deadline := time.Now().Add(wait)
	for range 50 {
		lk, retry, err := tryAcquireOnce(root, rel, wait, deadline)
		if err != nil {
			return nil, err
		}
		if !retry {
			return lk, nil
		}
	}
	return nil, fmt.Errorf("%w: %s", ErrBusy, rel)
}

func tryAcquireOnce(root *os.Root, rel string, wait time.Duration, deadline time.Time) (*Lock, bool, error) {
	f, info, err := openLockFile(root, rel)
	if err != nil {
		return nil, false, err
	}
	if err := flockWithRetry(f, rel, wait, deadline); err != nil {
		_ = f.Close()
		return nil, false, err
	}
	cur, statErr := root.Lstat(rel)
	if statErr == nil && SameInode(info, cur) {
		return &Lock{file: f, rel: rel}, false, nil
	}
	_ = syscall.Flock(int(f.Fd()), syscall.LOCK_UN)
	_ = f.Close()
	if wait <= 0 || time.Now().After(deadline) {
		return nil, false, fmt.Errorf("%w: %s", ErrBusy, rel)
	}
	return nil, true, nil
}

func flockWithRetry(f *os.File, rel string, wait time.Duration, deadline time.Time) error {
	for {
		err := syscall.Flock(int(f.Fd()), syscall.LOCK_EX|syscall.LOCK_NB)
		if err == nil {
			return nil
		}
		if !errors.Is(err, syscall.EWOULDBLOCK) && !errors.Is(err, syscall.EAGAIN) {
			return fmt.Errorf("flock %s: %w", rel, err)
		}
		if wait <= 0 || time.Now().After(deadline) {
			return fmt.Errorf("%w: %s", ErrBusy, rel)
		}
		time.Sleep(sleepJitter())
	}
}

func openLockFile(root *os.Root, rel string) (*os.File, os.FileInfo, error) {
	f, created, err := openCreateOrExisting(root, rel, syscall.O_RDWR, FileModePrivate)
	if err != nil {
		return nil, nil, err
	}
	info, err := f.Stat()
	if err != nil {
		_ = f.Close()
		return nil, nil, err
	}
	if !info.Mode().IsRegular() {
		_ = f.Close()
		return nil, nil, fmt.Errorf("%w: %s", ErrNonRegular, rel)
	}
	if created {
		if err := f.Chmod(FileModePrivate); err != nil {
			_ = f.Close()
			return nil, nil, err
		}
		info, err = f.Stat()
		if err != nil {
			_ = f.Close()
			return nil, nil, err
		}
	}
	if err := CheckPrivateInfo(info, rel); err != nil {
		_ = f.Close()
		return nil, nil, err
	}
	return f, info, nil
}

// IsLockHeld performs a read-only probe returning true if another holder owns an exclusive flock.
func IsLockHeld(root *os.Root, rel string) (bool, error) {
	f, _, err := OpenRegularNoFollow(root, rel, true)
	if err != nil {
		if IsNotExist(err) {
			return false, nil
		}
		return false, err
	}
	defer func() { _ = f.Close() }()
	err = syscall.Flock(int(f.Fd()), syscall.LOCK_SH|syscall.LOCK_NB)
	if err == nil {
		_ = syscall.Flock(int(f.Fd()), syscall.LOCK_UN)
		return false, nil
	}
	if errors.Is(err, syscall.EWOULDBLOCK) || errors.Is(err, syscall.EAGAIN) {
		return true, nil
	}
	return false, err
}

var orphanLockPrefixes = []string{"loop-", "state-", "log-", "source-", "view-", "export-"}

// TryUnlinkOrphanLock removes an unlocked orphan lock file under .bf/locks/
// matching one of the managed lock prefixes.
func TryUnlinkOrphanLock(root *os.Root, name string, wait time.Duration) (bool, error) {
	if !strings.HasSuffix(name, ".lock") || strings.ContainsAny(name, "/\\\x00") {
		return false, nil
	}
	if !slices.ContainsFunc(orphanLockPrefixes, func(p string) bool { return strings.HasPrefix(name, p) }) {
		return false, nil
	}
	rel := ".bf/locks/" + name
	lock, err := AcquireLock(root, rel, wait)
	if err != nil {
		if errors.Is(err, ErrBusy) || IsNotExist(err) {
			return false, nil
		}
		return false, err
	}
	defer func() { _ = lock.Release() }()
	info, err := lock.file.Stat()
	if err != nil {
		return false, err
	}
	cur, err := root.Lstat(rel)
	if err != nil {
		if IsNotExist(err) {
			return false, nil
		}
		return false, err
	}
	if !SameInode(info, cur) {
		return false, nil
	}
	if err := root.Remove(rel); err != nil {
		if IsNotExist(err) {
			return false, nil
		}
		return false, err
	}
	return true, nil
}
