// Package safeio provides confined, symlink-free file I/O, private atomic JSON writes,
// advisory locking, strict YAML 1.2 parsing, and bounded subprocess execution.
//
// Deprecated: brain-framework is a language-agnostic CLI; this Go SDK package
// will move to internal/ in v44. Invoke the bf CLI instead.
package safeio

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json/v2"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"
	"unicode/utf8"

	"golang.org/x/sys/unix"
)

// Canonical CLI process exit codes shared across brains and automation helpers.
const (
	ExitOK       = 0
	ExitFailure  = 1
	ExitUsage    = 2
	ExitSkipped  = 10
	ExitDeferred = 75
	ExitSIGINT   = 130
	ExitSIGTERM  = 143
)

// Default I/O and subprocess bounds.
const (
	// DirFlags opens a directory strictly without following symlinks and with close-on-exec.
	DirFlags = unix.O_RDONLY | unix.O_DIRECTORY | unix.O_NOFOLLOW | unix.O_CLOEXEC

	DefaultMaxFileBytes        int64 = 256 << 20
	DefaultMaxPrivateJSONBytes int64 = 1 << 20
	DefaultMaxStdoutBytes      int64 = 16 << 20
	DefaultMaxStderrBytes      int64 = 256 << 10
)

var (
	// ErrTimeout indicates a bounded subprocess exceeded its wall-clock timeout.
	ErrTimeout = errors.New("subprocess timed out")
	// ErrSIGINT indicates an interactive interrupt signal (exit 130).
	ErrSIGINT = errors.New("interrupted")
	// ErrSIGTERM indicates a termination signal (exit 143).
	ErrSIGTERM = errors.New("terminated")

	nameRE = regexp.MustCompile(`^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$`)
)

// ExitError wraps an error with an explicit CLI exit code.
type ExitError struct {
	Code int
	Err  error
}

func (e ExitError) Error() string {
	if e.Err != nil {
		return e.Err.Error()
	}
	return fmt.Sprintf("exit status %d", e.Code)
}

func (e ExitError) Unwrap() error {
	return e.Err
}

// ExitCode returns the process exit code associated with this error.
func (e ExitError) ExitCode() int {
	return e.Code
}

// Error is returned on confinement, permission, symlink, format, or subprocess limit errors.
type Error struct {
	Msg string
	Err error
}

func (e *Error) Error() string {
	return e.Msg
}

func (e *Error) Unwrap() error {
	return e.Err
}

func newError(msg string, err error) error {
	return &Error{Msg: msg, Err: err}
}

// LoadStrictYAML parses YAML 1.2 strictly, returning Error on validation or parse failures.
func LoadStrictYAML(raw, name string) (any, error) {
	return LoadStrictYAMLWithOptions(raw, YAMLOptions{Name: name})
}

// LoadStrictYAMLWithOptions parses YAML 1.2 strictly using custom bounds, returning Error on failure.
func LoadStrictYAMLWithOptions(raw string, opts YAMLOptions) (any, error) {
	val, err := loadStrict(raw, opts)
	if err != nil {
		return nil, wrapYAMLError(err, opts.Name, "invalid YAML")
	}
	return val, nil
}

// LoadStrictYAMLInto validates YAML 1.2 strictly and decodes into dst (rejecting unknown fields).
func LoadStrictYAMLInto(raw, name string, dst any) error {
	if err := loadStrictInto(raw, name, dst); err != nil {
		return wrapYAMLError(err, name, "invalid YAML")
	}
	return nil
}

// ParseFrontmatter splits optional YAML 1.2 frontmatter ("---\n...\n---") from a Markdown document.
func ParseFrontmatter(raw, name string) (map[string]any, string, error) { //allow:dynamic-map deprecated v43 public SDK preserves exported signatures until v44
	normalized := strings.ReplaceAll(raw, "\r\n", "\n")
	if !strings.HasPrefix(normalized, "---\n") {
		return map[string]any{}, raw, nil //allow:dynamic-map deprecated v43 public SDK preserves exported signatures until v44
	}
	block, body, ok := splitFrontmatterClose(normalized[4:])
	if !ok {
		return map[string]any{}, raw, nil //allow:dynamic-map deprecated v43 public SDK preserves exported signatures until v44
	}
	parsed, err := loadStrict(block, YAMLOptions{Name: name})
	if err != nil {
		return nil, "", wrapYAMLError(err, name, "invalid YAML frontmatter")
	}
	if parsed == nil {
		return map[string]any{}, body, nil //allow:dynamic-map deprecated v43 public SDK preserves exported signatures until v44
	}
	mapping, ok := parsed.(map[string]any) //allow:dynamic-map deprecated v43 public SDK preserves exported signatures until v44
	if !ok {
		prefix := ""
		if name != "" {
			prefix = name + ": "
		}
		return nil, "", newError(prefix+"frontmatter must be a YAML mapping", nil)
	}
	return mapping, body, nil
}

func splitFrontmatterClose(rest string) (block, body string, ok bool) {
	offset := 0
	for {
		idx := strings.Index(rest[offset:], "\n---")
		if idx < 0 {
			return "", "", false
		}
		pos := offset + idx
		after := pos + 4
		if after == len(rest) {
			return rest[:pos], "", true
		}
		if rest[after] == '\n' {
			return rest[:pos], strings.TrimLeft(rest[after+1:], "\n"), true
		}
		offset = after
	}
}

func wrapYAMLError(err error, name, kind string) error {
	prefix := ""
	if name != "" {
		prefix = name + ": "
	}
	detail := err.Error()
	if name != "" {
		detail = strings.TrimPrefix(detail, "invalid YAML in "+name+": ")
	}
	detail = strings.TrimPrefix(detail, "invalid YAML: ")
	return newError(fmt.Sprintf("%s%s (%s)", prefix, kind, detail), err)
}

// ReadOptions configures confined file verification and reading.
type ReadOptions struct {
	Limit   int64
	Private bool
}

// VerifyConfinedFile verifies rel is a symlink-free regular file strictly inside root without reading it.
func VerifyConfinedFile(root, rel string, private bool) (string, error) {
	resolvedRoot, parts, err := resolveRelativeParts(root, rel)
	if err != nil {
		return "", err
	}
	label := strings.Join(parts, "/")
	parentFD, err := openDirChain(resolvedRoot, parts[:len(parts)-1])
	if err != nil {
		return "", err
	}
	defer func() { _ = unix.Close(parentFD) }()

	fd, err := openRegularAt(parentFD, parts[len(parts)-1], label, unix.O_RDONLY)
	if err != nil {
		return "", err
	}
	defer func() { _ = unix.Close(fd) }()

	if private {
		if err := checkPrivateFileFD(fd, label); err != nil {
			return "", err
		}
	}
	elems := append([]string{resolvedRoot}, parts...)
	return filepath.Join(elems...), nil
}

// ReadConfinedBytes reads up to Limit bytes from a symlink-free regular file strictly inside root.
func ReadConfinedBytes(root, rel string, opts ReadOptions) ([]byte, error) {
	limit := opts.Limit
	if limit <= 0 {
		limit = DefaultMaxFileBytes
	}
	resolvedRoot, parts, err := resolveRelativeParts(root, rel)
	if err != nil {
		return nil, err
	}
	label := strings.Join(parts, "/")
	parentFD, err := openDirChain(resolvedRoot, parts[:len(parts)-1])
	if err != nil {
		return nil, err
	}
	defer func() { _ = unix.Close(parentFD) }()

	fd, err := openRegularAt(parentFD, parts[len(parts)-1], label, unix.O_RDONLY)
	if err != nil {
		return nil, err
	}
	return readFileBounded(os.NewFile(uintptr(fd), label), label, limit, opts.Private)
}

// ReadConfinedText reads a UTF-8 regular file strictly inside root without following symlinks.
func ReadConfinedText(root, rel string, opts ReadOptions) (string, error) {
	data, err := ReadConfinedBytes(root, rel, opts)
	if err != nil {
		return "", err
	}
	if !utf8.Valid(data) {
		return "", newError(rel+": file is not valid UTF-8", nil)
	}
	return string(data), nil
}

// DirOptions configures OpenPrivateDirFD.
type DirOptions struct {
	Create  bool
	DirMode os.FileMode
	Tighten bool
}

// OpenPrivateDirFD walks path via O_NOFOLLOW, enforcing owner UID and dirMode (default 0700) on the leaf.
func OpenPrivateDirFD(path string, opts DirOptions) (int, error) {
	if path == "" || hasRawBadPath(path) {
		return -1, newError(path+": invalid directory path", nil)
	}
	dirMode := opts.DirMode
	if dirMode == 0 {
		dirMode = 0o700
	}
	strictPrivate := (dirMode & 0o077) == 0
	uid := os.Geteuid()

	start := "."
	if filepath.IsAbs(path) {
		start = "/"
	}
	dfd, err := unix.Open(start, DirFlags, 0)
	if err != nil {
		return -1, err
	}

	parts := splitPathParts(path)
	if len(parts) == 0 {
		if err := verifyLeafDir(dfd, path, uid, dirMode, strictPrivate, opts.Tighten); err != nil {
			_ = unix.Close(dfd)
			return -1, err
		}
		return dfd, nil
	}

	for idx, part := range parts {
		isLeaf := idx == len(parts)-1
		nxt, created, openErr := openOrCreateDirPart(dfd, part, path, dirMode, opts.Create)
		if openErr != nil {
			_ = unix.Close(dfd)
			return -1, openErr
		}
		_ = unix.Close(dfd)
		dfd = nxt
		if created {
			if err := unix.Fchmod(dfd, uint32(dirMode.Perm())); err != nil {
				_ = unix.Close(dfd)
				return -1, err
			}
		}
		if isLeaf {
			if err := verifyLeafDir(dfd, path, uid, dirMode, strictPrivate, opts.Tighten); err != nil {
				_ = unix.Close(dfd)
				return -1, err
			}
		}
	}
	return dfd, nil
}

func openOrCreateDirPart(dfd int, part, fullPath string, dirMode os.FileMode, create bool) (int, bool, error) {
	nxt, err := unix.Openat(dfd, part, DirFlags, 0)
	if err == nil {
		return nxt, false, nil
	}
	if errors.Is(err, unix.ENOENT) && create {
		return mkdirAndOpenDirPart(dfd, part, fullPath, dirMode)
	}
	return -1, false, classifyDirOpenError(fullPath, err)
}

func mkdirAndOpenDirPart(dfd int, part, fullPath string, dirMode os.FileMode) (int, bool, error) {
	created := true
	if mkErr := unix.Mkdirat(dfd, part, uint32(dirMode.Perm())); mkErr != nil {
		if !errors.Is(mkErr, unix.EEXIST) {
			return -1, false, mkErr
		}
		created = false
	}
	nxt, err := unix.Openat(dfd, part, DirFlags, 0)
	if err != nil {
		return -1, false, classifyDirOpenError(fullPath, err)
	}
	return nxt, created, nil
}

func classifyDirOpenError(fullPath string, err error) error {
	if errors.Is(err, unix.ELOOP) || errors.Is(err, unix.ENOTDIR) {
		return newError(fullPath+": expected a real directory without symlinks", err)
	}
	if errors.Is(err, unix.ENOENT) {
		return os.ErrNotExist
	}
	return err
}

func verifyLeafDir(dfd int, path string, uid int, dirMode os.FileMode, strictPrivate, tighten bool) error {
	var st unix.Stat_t
	if err := unix.Fstat(dfd, &st); err != nil {
		return err
	}
	if st.Mode&unix.S_IFMT != unix.S_IFDIR || int64(st.Uid) != int64(uid) {
		return newError(fmt.Sprintf("%s: directory must be owned by you with mode %04o", path, dirMode.Perm()), nil)
	}
	if strictPrivate && (st.Mode&0o077) != 0 {
		if tighten {
			return unix.Fchmod(dfd, uint32(dirMode.Perm()))
		}
		return newError(fmt.Sprintf("%s: directory must be owned by you with mode %04o", path, dirMode.Perm()), nil)
	}
	return nil
}

// WriteOptions configures atomic file writes.
type WriteOptions struct {
	Mode       os.FileMode
	DirMode    os.FileMode
	SkipFsync  bool
	TightenDir bool
}

// WriteAtomicBytes atomically writes data to path via an O_EXCL|O_NOFOLLOW sibling temp file
// inside a symlink-free directory, with fsync and renameat.
func WriteAtomicBytes(path string, data []byte, opts WriteOptions) error {
	base := filepath.Base(path)
	if base == "" || base == "." || base == ".." || base == "/" {
		return newError(path+": invalid target file name", nil)
	}
	mode := opts.Mode
	if mode == 0 {
		mode = 0o600
	}
	dirMode := opts.DirMode
	if dirMode == 0 {
		dirMode = 0o700
	}
	durable := !opts.SkipFsync

	dfd, err := OpenPrivateDirFD(filepath.Dir(path), DirOptions{
		Create:  true,
		DirMode: dirMode,
		Tighten: opts.TightenDir,
	})
	if err != nil {
		return err
	}
	defer func() { _ = unix.Close(dfd) }()

	token, err := randomHex(8)
	if err != nil {
		return newError("generate temp suffix", err)
	}
	tmpName := "." + base + "." + token + ".tmp"

	flags := unix.O_WRONLY | unix.O_CREAT | unix.O_EXCL | unix.O_NOFOLLOW | unix.O_CLOEXEC
	fd, err := unix.Openat(dfd, tmpName, flags, uint32(mode.Perm()))
	if err != nil {
		return newError(path+": create temp file", err)
	}

	cleanup := true
	defer func() {
		if cleanup {
			_ = unix.Unlinkat(dfd, tmpName, 0)
		}
	}()

	if err := writeAndSyncFD(fd, data, mode, durable); err != nil {
		return newError(path+": write failed", err)
	}

	var cur unix.Stat_t
	if err := unix.Fstatat(dfd, base, &cur, unix.AT_SYMLINK_NOFOLLOW); err == nil {
		if cur.Mode&unix.S_IFMT != unix.S_IFREG {
			return newError(path+": target must be a regular file without symlinks", nil)
		}
	} else if !errors.Is(err, unix.ENOENT) {
		return newError(path+": stat target", err)
	}

	if err := unix.Renameat(dfd, tmpName, dfd, base); err != nil {
		return newError(path+": atomic rename failed", err)
	}
	cleanup = false

	if durable {
		_ = unix.Fsync(dfd)
	}
	return nil
}

func writeAndSyncFD(fd int, data []byte, mode os.FileMode, durable bool) error {
	f := os.NewFile(uintptr(fd), "atomic-tmp")
	if err := unix.Fchmod(fd, uint32(mode.Perm())); err != nil {
		_ = f.Close()
		return err
	}
	if _, err := f.Write(data); err != nil {
		_ = f.Close()
		return err
	}
	if durable {
		if err := f.Sync(); err != nil {
			_ = f.Close()
			return err
		}
	}
	return f.Close()
}

// ReadPrivateJSON reads a 0600 owner-only JSON object from path inside a 0700 directory via O_NOFOLLOW.
func ReadPrivateJSON(path string, limit int64, strict bool) (map[string]any, error) { //allow:dynamic-map deprecated v43 public SDK preserves exported signatures until v44
	if limit <= 0 {
		limit = DefaultMaxPrivateJSONBytes
	}
	dfd, err := OpenPrivateDirFD(filepath.Dir(path), DirOptions{Create: false, DirMode: 0o700})
	if err != nil {
		if errors.Is(err, os.ErrNotExist) || !strict {
			return map[string]any{}, nil //allow:dynamic-map deprecated v43 public SDK preserves exported signatures until v44
		}
		return nil, err
	}
	defer func() { _ = unix.Close(dfd) }()

	fd, err := openRegularAt(dfd, filepath.Base(path), path, unix.O_RDONLY)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) || !strict {
			return map[string]any{}, nil //allow:dynamic-map deprecated v43 public SDK preserves exported signatures until v44
		}
		return nil, err
	}

	raw, err := readFileBounded(os.NewFile(uintptr(fd), path), path, limit, true)
	if err != nil {
		if strict {
			return nil, err
		}
		return map[string]any{}, nil //allow:dynamic-map deprecated v43 public SDK preserves exported signatures until v44
	}

	var parsed any
	if err := json.Unmarshal(raw, &parsed); err != nil {
		if strict {
			return nil, newError(path+": invalid JSON", err)
		}
		return map[string]any{}, nil //allow:dynamic-map deprecated v43 public SDK preserves exported signatures until v44
	}
	obj, ok := parsed.(map[string]any) //allow:dynamic-map deprecated v43 public SDK preserves exported signatures until v44
	if !ok || obj == nil {
		if strict {
			return nil, newError(path+": expected a JSON object", nil)
		}
		return map[string]any{}, nil //allow:dynamic-map deprecated v43 public SDK preserves exported signatures until v44
	}
	return obj, nil
}

// WritePrivateJSON atomically writes a compact UTF-8 JSON object with mode 0600 inside a 0700 directory.
func WritePrivateJSON(path string, data any, durable bool) error {
	raw, err := json.Marshal(data)
	if err != nil {
		return newError(path+": encode JSON", err)
	}
	raw = append(raw, '\n')
	return WriteAtomicBytes(path, raw, WriteOptions{
		Mode:      0o600,
		DirMode:   0o700,
		SkipFsync: !durable,
	})
}

// Lock holds an exclusive advisory flock on a 0600 owner-only regular file.
type Lock struct {
	fd int
}

// Close releases the flock and closes the underlying file descriptor.
func (l *Lock) Close() error {
	if l == nil || l.fd < 0 {
		return nil
	}
	fd := l.fd
	l.fd = -1
	unlockErr := unix.Flock(fd, unix.LOCK_UN)
	closeErr := unix.Close(fd)
	return errors.Join(unlockErr, closeErr)
}

// AcquirePrivateLock acquires an exclusive advisory flock on a 0600 regular file inside a 0700 directory.
func AcquirePrivateLock(path string) (*Lock, error) {
	dfd, err := OpenPrivateDirFD(filepath.Dir(path), DirOptions{Create: true, DirMode: 0o700})
	if err != nil {
		return nil, err
	}
	defer func() { _ = unix.Close(dfd) }()

	fd, err := openRegularAt(dfd, filepath.Base(path), path, unix.O_CREAT|unix.O_RDWR)
	if err != nil {
		return nil, err
	}
	if err := checkPrivateFileFD(fd, path); err != nil {
		_ = unix.Close(fd)
		return nil, newError(path+": lock file must be owned by you with mode 0600", err)
	}
	if err := unix.Flock(fd, unix.LOCK_EX); err != nil {
		_ = unix.Close(fd)
		return nil, err
	}
	return &Lock{fd: fd}, nil
}

// WithPrivateLock runs fn while holding an exclusive advisory flock on path.
func WithPrivateLock(path string, fn func() error) error {
	lock, err := AcquirePrivateLock(path)
	if err != nil {
		return err
	}
	runErr := fn()
	closeErr := lock.Close()
	return errors.Join(runErr, closeErr)
}

// ResolveStateDir resolves a loop state directory strictly confined inside <brain>/.bf/.
func ResolveStateDir(brain, loopName string, env map[string]string) (string, bool) {
	brainText := strings.TrimSpace(brain)
	if brainText == "" {
		return "", false
	}
	brainRoot := resolvePathBestEffort(brainText)
	brainBF := resolvePathBestEffort(filepath.Join(brainRoot, ".bf"))

	getEnv := func(key string) string {
		if env != nil {
			return env[key]
		}
		return os.Getenv(key)
	}
	rawLoop := strings.TrimSpace(getEnv("BF_LOOP"))
	if rawState := strings.TrimSpace(getEnv("BF_STATE")); rawState != "" {
		if filepath.IsAbs(rawState) && !hasRawBadPath(rawState) && !HasAnySymlink(rawState) && (rawLoop == "" || rawLoop == loopName) {
			resolvedCand := resolvePathBestEffort(rawState)
			if isWithinDir(brainBF, resolvedCand) {
				return resolvedCand, true
			}
		}
	}
	if nameRE.MatchString(loopName) {
		return filepath.Join(brainRoot, ".bf", "state", loopName), true
	}
	return "", false
}

// RuntimeDir returns the verified owner-only 0700 $XDG_RUNTIME_DIR (or /run/user/<uid>).
func RuntimeDir() (string, bool) {
	candidate, ok := os.LookupEnv("XDG_RUNTIME_DIR")
	if !ok {
		candidate = filepath.Join("/run/user", strconv.Itoa(os.Getuid()))
	}
	if !strings.HasPrefix(candidate, "/") || hasRawBadPath(candidate) {
		return "", false
	}
	dfd, err := OpenPrivateDirFD(candidate, DirOptions{Create: false, DirMode: 0o700})
	if err != nil {
		return "", false
	}
	_ = unix.Close(dfd)
	return filepath.Clean(candidate), true
}

// SubprocessOptions configures RunSubprocessBounded.
type SubprocessOptions struct {
	Argv               []string
	Payload            []byte
	Cwd                string
	Env                []string
	Timeout            time.Duration
	StdoutLimit        int64
	StderrLimit        int64
	StderrRollingLimit int64
	DisableNewSession  bool
}

// SubprocessResult holds the exit code and bounded stdout/stderr bytes from a subprocess.
type SubprocessResult struct {
	ExitCode int
	Stdout   []byte
	Stderr   []byte
}

// RunSubprocessBounded executes Argv with bounded stdout/stderr, wall-clock timeout,
// and process-group teardown (SIGTERM -> SIGKILL) on timeout or output overflow.
func RunSubprocessBounded(ctx context.Context, opts SubprocessOptions) (SubprocessResult, error) {
	if len(opts.Argv) == 0 || opts.Argv[0] == "" {
		return SubprocessResult{}, newError("argv must not be empty", nil)
	}
	exeName := filepath.Base(opts.Argv[0])
	timeout := opts.Timeout
	if timeout <= 0 {
		timeout = 60 * time.Second
	} else if timeout < 50*time.Millisecond {
		timeout = 50 * time.Millisecond
	}
	stdoutLimit := opts.StdoutLimit
	if stdoutLimit <= 0 {
		stdoutLimit = DefaultMaxStdoutBytes
	}
	stderrLimit := opts.StderrLimit
	if stderrLimit <= 0 {
		stderrLimit = DefaultMaxStderrBytes
	}

	timeoutCtx, cancelTimeout := context.WithTimeout(ctx, timeout)
	defer cancelTimeout()
	runCtx, cancelRun := context.WithCancelCause(timeoutCtx)
	defer cancelRun(nil)

	newSession := !opts.DisableNewSession
	cmd := exec.CommandContext(runCtx, opts.Argv[0], opts.Argv[1:]...) //nolint:gosec // bounded subprocess runner executes caller-supplied argv with shell=false
	cmd.Dir = opts.Cwd
	if opts.Env != nil {
		cmd.Env = opts.Env
	}
	if newSession {
		cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	}
	if len(opts.Payload) > 0 {
		cmd.Stdin = bytes.NewReader(opts.Payload)
	}

	outBuf := newBoundedWriter(stdoutLimit, exeName, cancelRun)
	var errReader interface{ Bytes() []byte }
	if opts.StderrRollingLimit > 0 {
		rt := newRollingTailWriter(opts.StderrRollingLimit)
		cmd.Stderr = rt
		errReader = rt
	} else {
		eb := newBoundedWriter(stderrLimit, exeName, cancelRun)
		cmd.Stderr = eb
		errReader = eb
	}
	cmd.Stdout = outBuf

	cmd.Cancel = func() error {
		return terminateProcess(cmd, newSession, syscall.SIGTERM)
	}
	cmd.WaitDelay = 2 * time.Second

	waitErr := cmd.Run()
	if newSession && cmd.Process != nil {
		_ = syscall.Kill(-cmd.Process.Pid, syscall.SIGKILL)
	}

	res := SubprocessResult{
		Stdout: outBuf.Bytes(),
		Stderr: errReader.Bytes(),
	}
	if cause := context.Cause(runCtx); cause != nil {
		if limitErr, ok := errors.AsType[*Error](cause); ok {
			return res, limitErr
		}
	}
	if errors.Is(timeoutCtx.Err(), context.DeadlineExceeded) {
		return res, fmt.Errorf("%s: %w", exeName, ErrTimeout)
	}
	if ctx.Err() != nil {
		return res, ctx.Err()
	}
	if waitErr != nil {
		if exitErr, ok := errors.AsType[*exec.ExitError](waitErr); ok {
			res.ExitCode = exitErr.ExitCode()
			return res, nil
		}
		return res, waitErr
	}
	return res, nil
}

func terminateProcess(cmd *exec.Cmd, newSession bool, sig syscall.Signal) error {
	if cmd.Process == nil {
		return nil
	}
	if newSession {
		if err := syscall.Kill(-cmd.Process.Pid, sig); err == nil || errors.Is(err, syscall.ESRCH) {
			return nil
		}
	}
	return cmd.Process.Signal(sig)
}

type boundedWriter struct {
	mu      sync.Mutex
	buf     bytes.Buffer
	limit   int64
	exeName string
	cancel  context.CancelCauseFunc
}

func newBoundedWriter(limit int64, exeName string, cancel context.CancelCauseFunc) *boundedWriter {
	return &boundedWriter{limit: limit, exeName: exeName, cancel: cancel}
}

func (w *boundedWriter) Write(p []byte) (int, error) {
	w.mu.Lock()
	defer w.mu.Unlock()
	if int64(w.buf.Len())+int64(len(p)) > w.limit {
		err := newError(fmt.Sprintf("%s output exceeded %d bytes", w.exeName, w.limit), nil)
		w.cancel(err)
		return 0, err
	}
	return w.buf.Write(p)
}

func (w *boundedWriter) Bytes() []byte {
	w.mu.Lock()
	defer w.mu.Unlock()
	return bytes.Clone(w.buf.Bytes())
}

type rollingTailWriter struct {
	mu    sync.Mutex
	buf   []byte
	limit int
}

func newRollingTailWriter(limit int64) *rollingTailWriter {
	return &rollingTailWriter{limit: int(limit)}
}

func (w *rollingTailWriter) Write(p []byte) (int, error) {
	w.mu.Lock()
	defer w.mu.Unlock()
	n := len(p)
	if len(p) >= w.limit {
		w.buf = append(w.buf[:0], p[len(p)-w.limit:]...)
		return n, nil
	}
	w.buf = append(w.buf, p...)
	if len(w.buf) > w.limit {
		excess := len(w.buf) - w.limit
		copy(w.buf, w.buf[excess:])
		w.buf = w.buf[:w.limit]
	}
	return n, nil
}

func (w *rollingTailWriter) Bytes() []byte {
	w.mu.Lock()
	defer w.mu.Unlock()
	return bytes.Clone(w.buf)
}

func resolveRelativeParts(root, rel string) (string, []string, error) {
	absRoot, err := filepath.Abs(root)
	if err != nil {
		return "", nil, newError(root+": cannot resolve root", err)
	}
	resolvedRoot, err := filepath.EvalSymlinks(absRoot)
	if err != nil {
		return "", nil, newError(root+": cannot resolve root", err)
	}
	resolvedRoot, err = filepath.Abs(resolvedRoot)
	if err != nil {
		return "", nil, newError(root+": cannot resolve root", err)
	}

	if hasRawBadPath(rel) {
		return "", nil, newError(rel+": path traversal is not allowed", nil)
	}
	relPath := rel
	if filepath.IsAbs(rel) {
		base := resolvedRoot
		if !isWithinDir(resolvedRoot, rel) {
			if !isWithinDir(absRoot, rel) {
				return "", nil, newError("path must be inside root", nil)
			}
			base = absRoot
		}
		computed, err := filepath.Rel(base, rel)
		if err != nil {
			return "", nil, newError("path must be inside root", err)
		}
		relPath = computed
	}

	cleaned := strings.Trim(relPath, "/")
	if cleaned == "" || strings.ContainsAny(cleaned, "\\\x00") {
		return "", nil, newError(rel+": invalid relative path", nil)
	}
	parts := strings.Split(cleaned, "/")
	for _, p := range parts {
		if p == "" || p == "." || p == ".." {
			return "", nil, newError(rel+": path traversal is not allowed", nil)
		}
	}
	return resolvedRoot, parts, nil
}

func openDirChain(root string, parts []string) (int, error) {
	dfd, err := unix.Open(root, DirFlags, 0)
	if err != nil {
		return -1, newError(root+": cannot open root directory", err)
	}
	for _, part := range parts {
		nxt, err := unix.Openat(dfd, part, DirFlags, 0)
		_ = unix.Close(dfd)
		if err != nil {
			joined := strings.Join(parts, "/")
			if errors.Is(err, unix.ELOOP) || errors.Is(err, unix.ENOTDIR) {
				return -1, newError(joined+": expected a real directory without symlinks", err)
			}
			return -1, newError(fmt.Sprintf("%s: %v", joined, err), err)
		}
		dfd = nxt
	}
	return dfd, nil
}

func hasRawBadPath(p string) bool {
	if strings.ContainsAny(p, "\\\x00") {
		return true
	}
	return slices.Contains(strings.Split(p, "/"), "..")
}

func openRegularAt(parentFD int, leaf, label string, flags int) (int, error) {
	fd, err := unix.Openat(parentFD, leaf, flags|unix.O_NOFOLLOW|unix.O_CLOEXEC|unix.O_NONBLOCK, 0o600)
	if err != nil {
		if errors.Is(err, unix.ELOOP) {
			return -1, newError(label+": symlinks are not allowed", err)
		}
		if errors.Is(err, unix.ENOENT) && (flags&unix.O_CREAT) == 0 {
			return -1, fmt.Errorf("%s: %w", label, os.ErrNotExist)
		}
		return -1, newError(fmt.Sprintf("%s: %v", label, err), err)
	}
	var st unix.Stat_t
	if err := unix.Fstat(fd, &st); err != nil {
		_ = unix.Close(fd)
		return -1, newError(label+": stat failed", err)
	}
	if st.Mode&unix.S_IFMT != unix.S_IFREG {
		_ = unix.Close(fd)
		return -1, newError(label+": expected a regular file", nil)
	}
	return fd, nil
}

func checkPrivateFileFD(fd int, label string) error {
	var st unix.Stat_t
	if err := unix.Fstat(fd, &st); err != nil {
		return err
	}
	if st.Mode&unix.S_IFMT != unix.S_IFREG || int64(st.Uid) != int64(os.Geteuid()) || (st.Mode&0o077) != 0 {
		return newError(label+": file must be owned by you with mode 0600", nil)
	}
	return nil
}

func readFileBounded(f *os.File, label string, limit int64, private bool) ([]byte, error) {
	defer func() { _ = f.Close() }()

	info, err := f.Stat()
	if err != nil {
		return nil, newError(label+": stat failed", err)
	}
	if !info.Mode().IsRegular() {
		return nil, newError(label+": expected a regular file", nil)
	}
	if private {
		st, ok := info.Sys().(*syscall.Stat_t)
		if !ok || int64(st.Uid) != int64(os.Geteuid()) || (info.Mode().Perm()&0o077) != 0 {
			return nil, newError(label+": file must be owned by you with mode 0600", nil)
		}
	}
	if info.Size() > limit {
		return nil, newError(fmt.Sprintf("%s: file exceeds %d bytes", label, limit), nil)
	}
	data, err := io.ReadAll(io.LimitReader(f, limit+1))
	if err != nil {
		return nil, newError(label+": read failed", err)
	}
	if int64(len(data)) > limit {
		return nil, newError(fmt.Sprintf("%s: file exceeds %d bytes", label, limit), nil)
	}
	return data, nil
}

func splitPathParts(p string) []string {
	cleaned := filepath.Clean(p)
	if cleaned == "/" || cleaned == "." {
		return nil
	}
	trimmed := strings.TrimPrefix(cleaned, "/")
	if trimmed == "" {
		return nil
	}
	return strings.Split(trimmed, "/")
}

func randomHex(nBytes int) (string, error) {
	b := make([]byte, nBytes)
	if _, err := rand.Read(b); err != nil {
		return "", err
	}
	return hex.EncodeToString(b), nil
}

func resolvePathBestEffort(p string) string {
	abs, err := filepath.Abs(p)
	if err != nil {
		abs = filepath.Clean(p)
	}
	if resolved, err := filepath.EvalSymlinks(abs); err == nil {
		return resolved
	}
	cur := abs
	var tail []string
	for cur != "/" && cur != "." {
		if resolved, err := filepath.EvalSymlinks(cur); err == nil {
			elems := make([]string, 0, 1+len(tail))
			elems = append(elems, resolved)
			for _, seg := range slices.Backward(tail) {
				elems = append(elems, seg)
			}
			return filepath.Join(elems...)
		}
		tail = append(tail, filepath.Base(cur))
		parent := filepath.Dir(cur)
		if parent == cur {
			break
		}
		cur = parent
	}
	return abs
}

func isWithinDir(base, target string) bool {
	rel, err := filepath.Rel(base, target)
	if err != nil {
		return false
	}
	return rel == "." || (rel != ".." && !strings.HasPrefix(rel, ".."+string(filepath.Separator)))
}
