//go:build unix

// Package fsx provides POSIX-confined filesystem operations built on os.Root,
// O_NOFOLLOW checks, owner-UID and mode validation, flock locking, atomic
// streaming writes, atomic directory swaps, and unified JSONL log storage.
package fsx

import (
	"crypto/rand"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"syscall"
	"time"

	"golang.org/x/sys/unix"
)

var (
	// ErrInvalidPath reports a malformed or escaping relative path.
	ErrInvalidPath = errors.New("invalid relative path")
	// ErrSymlink reports a symlink encountered where a real file or directory is required.
	ErrSymlink = errors.New("refusing symlink")
	// ErrNonRegular reports a non-regular file (FIFO, socket, device, or directory).
	ErrNonRegular = errors.New("not a regular file")
	// ErrOwnership reports a file or directory not owned by the current effective UID.
	ErrOwnership = errors.New("unexpected owner UID")
	// ErrMode reports a private file or directory with group/other permissions set.
	ErrMode = errors.New("insecure file or directory permissions")
	// ErrHardlink reports an append target with multiple hard links.
	ErrHardlink = errors.New("refusing hardlinked file")
	// ErrBusy reports lock contention beyond the configured wait deadline.
	ErrBusy = errors.New("resource busy")
	// ErrTooLarge reports a file exceeding its configured byte cap.
	ErrTooLarge = errors.New("file exceeds maximum size")
)

const (
	// DirModePrivate is the required mode for private runtime directories.
	DirModePrivate fs.FileMode = 0o700
	// FileModePrivate is the required mode for private files and canonical JSONL.
	FileModePrivate fs.FileMode = 0o600
	// DirModeDefault is the default mode for general brain directories.
	DirModeDefault fs.FileMode = 0o755
	// FileModeDefault is the default mode for general brain files.
	FileModeDefault fs.FileMode = 0o644

	dirOpenFlags = syscall.O_RDONLY | syscall.O_DIRECTORY | syscall.O_NOFOLLOW | syscall.O_CLOEXEC
	maxTreeDepth = 32
)

// Store confines operations to a single brain root directory using os.Root.
type Store struct {
	rootPath string
	root     *os.Root
}

// OpenStore verifies that rootPath is a real non-symlink directory and returns a confined Store.
func OpenStore(rootPath string) (*Store, error) {
	abs, err := filepath.Abs(rootPath)
	if err != nil {
		return nil, fmt.Errorf("resolve brain root %q: %w", rootPath, err)
	}
	info, err := os.Lstat(abs)
	if err != nil {
		return nil, fmt.Errorf("stat brain root %q: %w", abs, err)
	}
	if info.Mode()&os.ModeSymlink != 0 {
		return nil, fmt.Errorf("%w: %s", ErrSymlink, abs)
	}
	if !info.IsDir() {
		return nil, fmt.Errorf("brain root is not a directory: %s", abs)
	}
	root, err := os.OpenRoot(abs)
	if err != nil {
		return nil, fmt.Errorf("open root %q: %w", abs, err)
	}
	return &Store{rootPath: abs, root: root}, nil
}

// RootPath returns the cleaned absolute path to the brain root.
func (s *Store) RootPath() string { return s.rootPath }

// Root returns the underlying os.Root handle.
func (s *Store) Root() *os.Root { return s.root }

// Abs joins a validated relative path onto RootPath.
func (s *Store) Abs(rel string) string {
	return filepath.Join(s.rootPath, filepath.FromSlash(rel))
}

// Close releases the underlying os.Root descriptor.
func (s *Store) Close() error {
	if s.root == nil {
		return nil
	}
	err := s.root.Close()
	s.root = nil
	return err
}

// ValidateRel ensures rel is a clean, non-empty POSIX relative path with no
// leading slash, backslashes, NUL bytes, empty segments, "." or ".." segments.
func ValidateRel(rel string) error {
	if rel == "" || strings.HasPrefix(rel, "/") || strings.ContainsAny(rel, "\\\x00") {
		return fmt.Errorf("%w: %q", ErrInvalidPath, rel)
	}
	for seg := range strings.SplitSeq(rel, "/") {
		if seg == "" || seg == "." || seg == ".." {
			return fmt.Errorf("%w: %q", ErrInvalidPath, rel)
		}
	}
	return nil
}

// CheckPrivateInfo checks that info is owned by os.Geteuid() and grants no group/other bits.
func CheckPrivateInfo(info os.FileInfo, path string) error {
	if err := CheckOwnerInfo(info, path); err != nil {
		return err
	}
	if info.Mode().Perm()&0o077 != 0 {
		return fmt.Errorf("%w: %s (mode %04o)", ErrMode, path, info.Mode().Perm())
	}
	return nil
}

// CheckOwnerInfo checks only that info is owned by os.Geteuid().
func CheckOwnerInfo(info os.FileInfo, path string) error {
	st, ok := info.Sys().(*syscall.Stat_t)
	if !ok {
		return fmt.Errorf("stat metadata unavailable: %s", path)
	}
	if int(st.Uid) != os.Geteuid() {
		return fmt.Errorf("%w: %s", ErrOwnership, path)
	}
	return nil
}

// OpenRegularNoFollow opens rel inside root without following symlinks and
// validates regular file type (plus owner UID and 0600 mode when private is true).
func OpenRegularNoFollow(root *os.Root, rel string, private bool) (*os.File, os.FileInfo, error) {
	if err := ValidateRel(rel); err != nil {
		return nil, nil, err
	}
	if err := rejectSymlinkComponents(root, rel); err != nil {
		return nil, nil, err
	}
	f, err := root.OpenFile(rel, syscall.O_RDONLY|syscall.O_NONBLOCK|syscall.O_NOFOLLOW|syscall.O_CLOEXEC, 0)
	if err != nil {
		if errors.Is(err, syscall.ELOOP) {
			return nil, nil, fmt.Errorf("%w: %s", ErrSymlink, rel)
		}
		if errors.Is(err, syscall.ENXIO) || errors.Is(err, syscall.EOPNOTSUPP) {
			return nil, nil, fmt.Errorf("%w: %s", ErrNonRegular, rel)
		}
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
	if private {
		if err := CheckPrivateInfo(info, rel); err != nil {
			_ = f.Close()
			return nil, nil, err
		}
	}
	return f, info, nil
}

// OpenRegularAbsNoFollow opens an absolute file path without following a symlink
// leaf and validates regular file type (and ownership/0600 when private is true).
func OpenRegularAbsNoFollow(path string, private bool) (*os.File, os.FileInfo, error) {
	f, err := os.OpenFile(path, syscall.O_RDONLY|syscall.O_NONBLOCK|syscall.O_NOFOLLOW|syscall.O_CLOEXEC, 0) //nolint:gosec // callers validate path scope
	if err != nil {
		if errors.Is(err, syscall.ELOOP) {
			return nil, nil, fmt.Errorf("%w: %s", ErrSymlink, path)
		}
		if errors.Is(err, syscall.ENXIO) || errors.Is(err, syscall.EOPNOTSUPP) {
			return nil, nil, fmt.Errorf("%w: %s", ErrNonRegular, path)
		}
		return nil, nil, err
	}
	info, err := f.Stat()
	if err != nil {
		_ = f.Close()
		return nil, nil, err
	}
	if !info.Mode().IsRegular() {
		_ = f.Close()
		return nil, nil, fmt.Errorf("%w: %s", ErrNonRegular, path)
	}
	if private {
		if err := CheckPrivateInfo(info, path); err != nil {
			_ = f.Close()
			return nil, nil, err
		}
	}
	return f, info, nil
}

func rejectSymlinkComponents(root *os.Root, rel string) error {
	cur := ""
	for part := range strings.SplitSeq(rel, "/") {
		if cur == "" {
			cur = part
		} else {
			cur = cur + "/" + part
		}
		info, err := root.Lstat(cur)
		if err != nil {
			if errors.Is(err, os.ErrNotExist) {
				return nil
			}
			return err
		}
		if info.Mode()&os.ModeSymlink != 0 {
			return fmt.Errorf("%w: %s", ErrSymlink, cur)
		}
	}
	return nil
}

// ReadRegular reads a confined regular file up to maxBytes.
func ReadRegular(root *os.Root, rel string, maxBytes int64, private bool) ([]byte, error) {
	f, info, err := OpenRegularNoFollow(root, rel, private)
	if err != nil {
		return nil, err
	}
	defer func() { _ = f.Close() }()
	if maxBytes > 0 && info.Size() > maxBytes {
		return nil, fmt.Errorf("%w: %s", ErrTooLarge, rel)
	}
	r := io.Reader(f)
	if maxBytes > 0 {
		r = io.LimitReader(f, maxBytes+1)
	}
	data, err := io.ReadAll(r)
	if err != nil {
		return nil, err
	}
	if maxBytes > 0 && int64(len(data)) > maxBytes {
		return nil, fmt.Errorf("%w: %s", ErrTooLarge, rel)
	}
	return data, nil
}

// ExistsRegular reports whether rel exists as a regular file inside root without following symlinks.
func ExistsRegular(root *os.Root, rel string) (bool, error) {
	if err := ValidateRel(rel); err != nil {
		return false, err
	}
	if err := rejectSymlinkComponents(root, rel); err != nil {
		return false, err
	}
	info, err := root.Lstat(rel)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return false, nil
		}
		return false, err
	}
	if !info.Mode().IsRegular() {
		return false, fmt.Errorf("%w: %s", ErrNonRegular, rel)
	}
	return true, nil
}

// ReadDirNoFollow lists directory entries inside root using O_DIRECTORY|O_NOFOLLOW|O_CLOEXEC.
// When private is true, verifies owner UID and 0700 mode on the opened directory fd.
func ReadDirNoFollow(root *os.Root, rel string, private bool) ([]os.DirEntry, error) {
	if err := ValidateRel(rel); err != nil {
		return nil, err
	}
	if err := rejectSymlinkComponents(root, rel); err != nil {
		return nil, err
	}
	f, err := root.OpenFile(rel, os.O_RDONLY|syscall.O_DIRECTORY|syscall.O_NOFOLLOW|syscall.O_CLOEXEC, 0)
	if err != nil {
		return nil, err
	}
	info, statErr := f.Stat()
	if statErr != nil {
		_ = f.Close()
		return nil, statErr
	}
	if !info.IsDir() {
		_ = f.Close()
		return nil, ErrNonRegular
	}
	if private {
		if err := CheckPrivateInfo(info, rel); err != nil {
			_ = f.Close()
			return nil, err
		}
	}
	entries, readErr := f.ReadDir(-1)
	closeErr := f.Close()
	return entries, errors.Join(readErr, closeErr)
}

// FileStat returns (mtimeNs, sizeBytes, ino) for an open file or os.FileInfo.
func FileStat(info os.FileInfo) (mtimeNs, sizeBytes int64, ino uint64) {
	sizeBytes = info.Size()
	mtimeNs = info.ModTime().UnixNano()
	if st, ok := info.Sys().(*syscall.Stat_t); ok {
		ino = st.Ino
	}
	return mtimeNs, sizeBytes, ino
}

// SameInode compares the inode and device of two FileInfos.
func SameInode(a, b os.FileInfo) bool {
	sa, oka := a.Sys().(*syscall.Stat_t)
	sb, okb := b.Sys().(*syscall.Stat_t)
	if !oka || !okb {
		return false
	}
	return sa.Dev == sb.Dev && sa.Ino == sb.Ino
}

// CanonicalizeOSPrefix resolves standard macOS root OS symlinks (/var, /tmp, /etc -> /private/*)
// so ancestor symlink checks remain portable without weakening user-space symlink defense.
func CanonicalizeOSPrefix(abs string) string {
	clean := filepath.Clean(abs)
	if runtime.GOOS != "darwin" {
		return clean
	}
	for _, pair := range [][2]string{
		{"/var", "/private/var"},
		{"/tmp", "/private/tmp"},
		{"/etc", "/private/etc"},
	} {
		if clean == pair[0] || strings.HasPrefix(clean, pair[0]+"/") {
			return pair[1] + strings.TrimPrefix(clean, pair[0])
		}
	}
	return clean
}

// RejectSymlinkAncestors walks all existing ancestor directories and leaf of path
// (canonicalizing standard macOS root OS symlinks first) and fails closed on any symlink.
func RejectSymlinkAncestors(path string) error {
	abs, err := filepath.Abs(path)
	if err != nil {
		return err
	}
	clean := CanonicalizeOSPrefix(abs)
	cur := "/"
	for part := range strings.SplitSeq(strings.TrimPrefix(clean, "/"), "/") {
		if part == "" {
			continue
		}
		cur = filepath.Join(cur, part)
		info, err := os.Lstat(cur)
		if err != nil {
			if errors.Is(err, os.ErrNotExist) {
				return nil
			}
			return err
		}
		if info.Mode()&os.ModeSymlink != 0 {
			return fmt.Errorf("%w: %s", ErrSymlink, cur)
		}
	}
	return nil
}

// OpenOrCreatePrivateDir ensures absDir exists without following symlinks,
// validating existing ancestors as real directories and creating missing
// directories with 0700 mode and owner-UID checks via directory fd.
func OpenOrCreatePrivateDir(absDir string) error {
	abs, err := filepath.Abs(absDir)
	if err != nil {
		return err
	}
	clean := CanonicalizeOSPrefix(abs)
	cur := "/"
	for part := range strings.SplitSeq(strings.TrimPrefix(clean, "/"), "/") {
		if part == "" {
			continue
		}
		next := filepath.Join(cur, part)
		if err := ensureAbsDirStep(next); err != nil {
			return err
		}
		cur = next
	}
	return nil
}

func ensureAbsDirStep(next string) error {
	err := os.Mkdir(next, DirModePrivate)
	created := err == nil
	if err != nil && !errors.Is(err, os.ErrExist) {
		return err
	}
	fd, openErr := syscall.Open(next, syscall.O_RDONLY|syscall.O_DIRECTORY|syscall.O_NOFOLLOW|syscall.O_CLOEXEC, 0)
	if openErr != nil {
		if errors.Is(openErr, syscall.ELOOP) {
			return fmt.Errorf("%w: %s", ErrSymlink, next)
		}
		if errors.Is(openErr, syscall.ENOTDIR) {
			return fmt.Errorf("not a directory: %s", next)
		}
		return openErr
	}
	f := os.NewFile(uintptr(fd), next)
	defer func() { _ = f.Close() }()
	if created {
		if err := f.Chmod(DirModePrivate); err != nil {
			return err
		}
	}
	info, err := f.Stat()
	if err != nil {
		return err
	}
	if !info.IsDir() {
		return fmt.Errorf("not a directory: %s", next)
	}
	if created {
		return CheckPrivateInfo(info, next)
	}
	return nil
}

// IsNotExist reports whether err represents a missing path inside os.Root or os.
func IsNotExist(err error) bool {
	return errors.Is(err, os.ErrNotExist) || errors.Is(err, unix.ENOENT)
}

// IsWithin reports whether target equals base or lies strictly inside base.
func IsWithin(base, target string) bool {
	rel, err := filepath.Rel(filepath.Clean(base), filepath.Clean(target))
	if err != nil {
		return false
	}
	return rel == "." || (rel != ".." && !strings.HasPrefix(rel, ".."+string(filepath.Separator)))
}

func randomHex8() string {
	var b [8]byte
	_, _ = rand.Read(b[:])
	return hex.EncodeToString(b[:])
}

func sleepJitter() time.Duration {
	var b [1]byte
	_, _ = rand.Read(b[:])
	return time.Duration(20+int(b[0])%30) * time.Millisecond
}
