package safeio_test

import (
	"errors"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
	"time"

	"golang.org/x/sys/unix"

	"github.com/fmind/brain-framework/v43/safeio"
)

func realTempDir(t *testing.T) string {
	t.Helper()
	dir, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatalf("resolve temp dir: %v", err)
	}
	return dir
}

func TestExitErrorContract(t *testing.T) {
	t.Parallel()

	base := errors.New("busy")
	err := safeio.ExitError{Code: safeio.ExitDeferred, Err: base}
	if err.ExitCode() != 75 || err.Error() != "busy" || !errors.Is(err, base) {
		t.Fatalf("unexpected ExitError: code=%d msg=%q", err.ExitCode(), err.Error())
	}
	bare := safeio.ExitError{Code: safeio.ExitSkipped}
	if bare.ExitCode() != 10 || bare.Error() != "exit status 10" {
		t.Fatalf("unexpected bare ExitError: code=%d msg=%q", bare.ExitCode(), bare.Error())
	}
}

func TestParseFrontmatterAndLoadStrictYAML(t *testing.T) {
	t.Parallel()

	meta, body, err := safeio.ParseFrontmatter("---\nflag: true\nword: no\ncount: 3\n---\n\n# Title\nBody\n", "")
	if err != nil {
		t.Fatalf("ParseFrontmatter error: %v", err)
	}
	wantMeta := map[string]any{"flag": true, "word": "no", "count": 3}
	if !reflect.DeepEqual(wantMeta, meta) {
		t.Errorf("frontmatter = %#v, want %#v", meta, wantMeta)
	}
	if body != "# Title\nBody\n" {
		t.Errorf("body = %q, want %q", body, "# Title\nBody\n")
	}

	emptyMeta, rawBody, err := safeio.ParseFrontmatter("plain markdown without frontmatter\n", "")
	if err != nil || len(emptyMeta) != 0 || rawBody != "plain markdown without frontmatter\n" {
		t.Errorf("plain markdown = (%v, %q, %v)", emptyMeta, rawBody, err)
	}

	if _, _, err := safeio.ParseFrontmatter("---\na: 1\na: 2\n---\nbody\n", ""); err == nil || !strings.Contains(err.Error(), "duplicate YAML key") {
		t.Errorf("expected duplicate key error, got %v", err)
	}
	if _, _, err := safeio.ParseFrontmatter("---\na: &x 1\nb: *x\n---\nbody\n", ""); err == nil || !strings.Contains(err.Error(), "anchors and aliases") {
		t.Errorf("expected anchors error, got %v", err)
	}
	if _, _, err := safeio.ParseFrontmatter("---\n- one\n- two\n---\nbody\n", "note.md"); err == nil || !strings.Contains(err.Error(), "YAML mapping") {
		t.Errorf("expected mapping error, got %v", err)
	}

	nested := strings.Repeat("[", 1200) + strings.Repeat("]", 1200)
	if _, err := safeio.LoadStrictYAML(nested, "evil.yaml"); err == nil || !strings.Contains(err.Error(), "nesting too deep") {
		t.Errorf("expected nesting too deep error, got %v", err)
	}
	_, _, err = safeio.ParseFrontmatter("---\nkey: "+nested+"\n---\nbody\n", "memo.md")
	if err == nil || strings.Count(err.Error(), "memo.md:") != 1 {
		t.Errorf("expected single memo.md: prefix, got %v", err)
	}
}

func TestReadConfinedAndVerify_EnforcesBoundsAndSymlinks(t *testing.T) {
	t.Parallel()

	tmp := t.TempDir()
	root := filepath.Join(tmp, "root")
	if err := os.MkdirAll(filepath.Join(root, "sub"), 0o700); err != nil {
		t.Fatal(err)
	}
	target := filepath.Join(root, "sub", "hello.txt")
	if err := os.WriteFile(target, []byte("bonjour\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	txt, err := safeio.ReadConfinedText(root, "sub/hello.txt", safeio.ReadOptions{Private: true})
	if err != nil || txt != "bonjour\n" {
		t.Fatalf("ReadConfinedText = (%q, %v)", txt, err)
	}
	raw, err := safeio.ReadConfinedBytes(root, target, safeio.ReadOptions{})
	if err != nil || string(raw) != "bonjour\n" {
		t.Fatalf("ReadConfinedBytes abs = (%q, %v)", raw, err)
	}
	rootLink := filepath.Join(tmp, "root-link")
	if err := os.Symlink(root, rootLink); err != nil {
		t.Fatal(err)
	}
	raw, err = safeio.ReadConfinedBytes(rootLink, filepath.Join(rootLink, "sub", "hello.txt"), safeio.ReadOptions{})
	if err != nil || string(raw) != "bonjour\n" {
		t.Fatalf("ReadConfinedBytes symlinked root abs = (%q, %v)", raw, err)
	}
	verified, err := safeio.VerifyConfinedFile(root, "sub/hello.txt", true)
	if err != nil || !strings.HasSuffix(verified, "sub/hello.txt") {
		t.Fatalf("VerifyConfinedFile = (%q, %v)", verified, err)
	}

	if _, err := safeio.ReadConfinedBytes(root, "sub/hello.txt", safeio.ReadOptions{Limit: 3}); err == nil || !strings.Contains(err.Error(), "exceeds") {
		t.Errorf("expected size limit error, got %v", err)
	}
	if _, err := safeio.ReadConfinedText(root, "../escape.txt", safeio.ReadOptions{}); err == nil || !strings.Contains(err.Error(), "traversal") {
		t.Errorf("expected traversal error, got %v", err)
	}

	outside := filepath.Join(tmp, "secret.txt")
	if err := os.WriteFile(outside, []byte("secret\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(outside, filepath.Join(root, "link.txt")); err != nil {
		t.Fatal(err)
	}
	if _, err := safeio.ReadConfinedText(root, "link.txt", safeio.ReadOptions{}); err == nil || !strings.Contains(err.Error(), "symlinks") {
		t.Errorf("expected symlink error, got %v", err)
	}

	badUTF8 := filepath.Join(root, "sub", "bad.bin")
	if err := os.WriteFile(badUTF8, []byte{0xff, 0xfe, 0x00}, 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := safeio.ReadConfinedText(root, "sub/bad.bin", safeio.ReadOptions{}); err == nil || !strings.Contains(err.Error(), "valid UTF-8") {
		t.Errorf("expected invalid UTF-8 error, got %v", err)
	}
}

func TestPrivateDirAtomicWriteJSONAndLock(t *testing.T) {
	t.Parallel()

	tmp := realTempDir(t)
	loose := filepath.Join(tmp, "loose")
	if err := os.Mkdir(loose, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(loose, 0o755); err != nil {
		t.Fatal(err)
	}

	if _, err := safeio.OpenPrivateDirFD(loose, safeio.DirOptions{}); err == nil || !strings.Contains(err.Error(), "0700") {
		t.Errorf("expected 0700 error on loose dir, got %v", err)
	}

	dfd, err := safeio.OpenPrivateDirFD(loose, safeio.DirOptions{Tighten: true})
	if err != nil {
		t.Fatalf("OpenPrivateDirFD tighten error: %v", err)
	}
	_ = unix.Close(dfd)
	info, err := os.Stat(loose)
	if err != nil || info.Mode().Perm() != 0o700 {
		t.Fatalf("tightened mode = %o, want 0700", info.Mode().Perm())
	}

	stateFile := filepath.Join(tmp, "private", "state.json")
	if err := safeio.WritePrivateJSON(stateFile, map[string]any{"ok": true, "n": 2}, false); err != nil {
		t.Fatalf("WritePrivateJSON error: %v", err)
	}
	pInfo, _ := os.Stat(filepath.Dir(stateFile))
	fInfo, _ := os.Stat(stateFile)
	if pInfo.Mode().Perm() != 0o700 || fInfo.Mode().Perm() != 0o600 {
		t.Errorf("permissions dir=%o file=%o, want 0700/0600", pInfo.Mode().Perm(), fInfo.Mode().Perm())
	}
	got, err := safeio.ReadPrivateJSON(stateFile, 0, true)
	if err != nil {
		t.Fatalf("ReadPrivateJSON error: %v", err)
	}
	want := map[string]any{"ok": true, "n": float64(2)}
	if !reflect.DeepEqual(want, got) {
		t.Errorf("ReadPrivateJSON = %#v, want %#v", got, want)
	}

	if err := os.Chmod(stateFile, 0o644); err != nil {
		t.Fatal(err)
	}
	nonStrict, err := safeio.ReadPrivateJSON(stateFile, 0, false)
	if err != nil || len(nonStrict) != 0 {
		t.Errorf("non-strict 0644 = (%v, %v), want empty nil", nonStrict, err)
	}
	if _, err := safeio.ReadPrivateJSON(stateFile, 0, true); err == nil || !strings.Contains(err.Error(), "0600") {
		t.Errorf("strict 0644 err = %v, want 0600 error", err)
	}

	symTarget := filepath.Join(tmp, "outside.json")
	if err := os.WriteFile(symTarget, []byte("{}\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	symPath := filepath.Join(loose, "sym.json")
	if err := os.Symlink(symTarget, symPath); err != nil {
		t.Fatal(err)
	}
	if err := safeio.WriteAtomicBytes(symPath, []byte("new"), safeio.WriteOptions{SkipFsync: true}); err == nil || !strings.Contains(err.Error(), "symlinks") {
		t.Errorf("expected symlink refusal, got %v", err)
	}

	lockPath := filepath.Join(tmp, "private", "run.lock")
	ran := false
	if err := safeio.WithPrivateLock(lockPath, func() error {
		ran = true
		lInfo, err := os.Stat(lockPath)
		if err != nil {
			return err
		}
		if lInfo.Mode().Perm() != 0o600 {
			t.Errorf("lock perm = %o, want 0600", lInfo.Mode().Perm())
		}
		return nil
	}); err != nil || !ran {
		t.Fatalf("WithPrivateLock = (%v, ran=%v)", err, ran)
	}
}

func TestResolveStateDirAndSubprocessBounded(t *testing.T) {
	t.Parallel()

	tmp := realTempDir(t)
	brain := filepath.Join(tmp, "brain")
	if err := os.MkdirAll(filepath.Join(brain, ".bf", "state", "demo"), 0o700); err != nil {
		t.Fatal(err)
	}
	dir, ok := safeio.ResolveStateDir(brain, "demo", map[string]string{})
	if !ok || !strings.HasSuffix(dir, "/.bf/state/demo") {
		t.Errorf("default ResolveStateDir = (%q, %v)", dir, ok)
	}
	inside := filepath.Join(brain, ".bf", "state", "custom")
	dir, ok = safeio.ResolveStateDir(brain, "demo", map[string]string{"BF_STATE": inside})
	if !ok || dir != inside {
		t.Errorf("inside BF_STATE = (%q, %v), want %q", dir, ok, inside)
	}
	outside := filepath.Join(tmp, "escape")
	dir, ok = safeio.ResolveStateDir(brain, "demo", map[string]string{"BF_STATE": outside})
	if !ok || !strings.HasSuffix(dir, "/.bf/state/demo") {
		t.Errorf("outside BF_STATE should fall back to default, got (%q, %v)", dir, ok)
	}
	if _, ok := safeio.ResolveStateDir(brain, "../bad", map[string]string{}); ok {
		t.Error("invalid loopName should return false")
	}

	res, err := safeio.RunSubprocessBounded(t.Context(), safeio.SubprocessOptions{
		Argv:    []string{"/bin/sh", "-c", "tr 'a-z' 'A-Z'"},
		Payload: []byte("hello"),
		Cwd:     tmp,
		Timeout: 5 * time.Second,
	})
	if err != nil || res.ExitCode != 0 || string(res.Stdout) != "HELLO" {
		t.Fatalf("subprocess = (%+v, %v)", res, err)
	}

	res, err = safeio.RunSubprocessBounded(t.Context(), safeio.SubprocessOptions{
		Argv:    []string{"/bin/sh", "-c", "echo fail >&2; exit 7"},
		Timeout: 5 * time.Second,
	})
	if err != nil || res.ExitCode != 7 || !strings.Contains(string(res.Stderr), "fail") {
		t.Fatalf("nonzero subprocess = (%+v, %v)", res, err)
	}

	_, err = safeio.RunSubprocessBounded(t.Context(), safeio.SubprocessOptions{
		Argv:        []string{"/bin/sh", "-c", "head -c 500 /dev/zero | tr '\\0' 'x'"},
		Timeout:     5 * time.Second,
		StdoutLimit: 64,
	})
	var ioErr *safeio.Error
	if !errors.As(err, &ioErr) || !strings.Contains(err.Error(), "exceeded") {
		t.Errorf("overflow err = %v, want *safeio.Error exceeded", err)
	}

	_, err = safeio.RunSubprocessBounded(t.Context(), safeio.SubprocessOptions{
		Argv:    []string{"/bin/sh", "-c", "sleep 10"},
		Timeout: 120 * time.Millisecond,
	})
	if !errors.Is(err, safeio.ErrTimeout) {
		t.Errorf("timeout err = %v, want ErrTimeout", err)
	}
}

func TestRuntimeDir(t *testing.T) {
	rtDir := filepath.Join(realTempDir(t), "rt")
	if err := os.Mkdir(rtDir, 0o700); err != nil {
		t.Fatal(err)
	}
	t.Setenv("XDG_RUNTIME_DIR", rtDir)
	got, ok := safeio.RuntimeDir()
	if !ok || got != rtDir {
		t.Errorf("RuntimeDir() = (%q, %v), want (%q, true)", got, ok, rtDir)
	}
	t.Setenv("XDG_RUNTIME_DIR", "relative/path")
	if _, ok := safeio.RuntimeDir(); ok {
		t.Error("relative XDG_RUNTIME_DIR should be rejected")
	}
	t.Setenv("XDG_RUNTIME_DIR", filepath.Join(realTempDir(t), "missing"))
	if _, ok := safeio.RuntimeDir(); ok {
		t.Error("missing XDG_RUNTIME_DIR should be rejected")
	}
}

func TestSafeIO_AdditionalErrorPathsAndEdgeCases(t *testing.T) {
	t.Parallel()

	tmp := realTempDir(t)
	val, err := safeio.LoadStrictYAML("k: true\nw: no\n", "ok.yaml")
	if err != nil {
		t.Fatalf("LoadStrictYAML error: %v", err)
	}
	if !reflect.DeepEqual(map[string]any{"k": true, "w": "no"}, val) {
		t.Errorf("LoadStrictYAML = %#v", val)
	}
	if _, _, err := safeio.ParseFrontmatter("---\n# empty\n---\nBody\n", "empty.md"); err != nil {
		t.Errorf("empty frontmatter error: %v", err)
	}
	if _, _, err := safeio.ParseFrontmatter("---\na: 1\n---", "eof.md"); err != nil {
		t.Errorf("EOF frontmatter error: %v", err)
	}
	if meta, body, err := safeio.ParseFrontmatter("---\nunclosed: 1\n", "unclosed.md"); err != nil || len(meta) != 0 || body != "---\nunclosed: 1\n" {
		t.Errorf("unclosed frontmatter = (%v, %q, %v)", meta, body, err)
	}

	root := filepath.Join(tmp, "root")
	if err := os.MkdirAll(filepath.Join(root, "real"), 0o700); err != nil {
		t.Fatal(err)
	}
	pubFile := filepath.Join(root, "real", "pub.txt")
	if err := os.WriteFile(pubFile, []byte("pub"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(pubFile, 0o644); err != nil {
		t.Fatal(err)
	}
	if _, err := safeio.VerifyConfinedFile(root, "real/pub.txt", true); err == nil {
		t.Error("VerifyConfinedFile(private=true) should reject 0644 file")
	}
	if _, err := safeio.ReadConfinedBytes(root, "real/missing.txt", safeio.ReadOptions{}); !errors.Is(err, os.ErrNotExist) {
		t.Errorf("missing confined err = %v, want ErrNotExist", err)
	}
	if _, err := safeio.ReadConfinedBytes(root, filepath.Join(tmp, "outside.txt"), safeio.ReadOptions{}); err == nil {
		t.Error("absolute path outside root should fail")
	}
	if _, err := safeio.ReadConfinedBytes(root, "", safeio.ReadOptions{}); err == nil {
		t.Error("empty relative path should fail")
	}
	if err := os.Symlink(filepath.Join(root, "real"), filepath.Join(root, "symdir")); err != nil {
		t.Fatal(err)
	}
	if _, err := safeio.ReadConfinedBytes(root, "symdir/pub.txt", safeio.ReadOptions{}); err == nil {
		t.Error("symlinked intermediate dir should fail")
	}

	if m, err := safeio.ReadPrivateJSON(filepath.Join(tmp, "nodir", "x.json"), 0, true); err != nil || len(m) != 0 {
		t.Errorf("missing dir ReadPrivateJSON = (%v, %v)", m, err)
	}
	privDir := filepath.Join(tmp, "priv")
	if err := os.Mkdir(privDir, 0o700); err != nil {
		t.Fatal(err)
	}
	if m, err := safeio.ReadPrivateJSON(filepath.Join(privDir, "missing.json"), 0, true); err != nil || len(m) != 0 {
		t.Errorf("missing file ReadPrivateJSON = (%v, %v)", m, err)
	}
	badJSON := filepath.Join(privDir, "bad.json")
	if err := os.WriteFile(badJSON, []byte("{bad"), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := safeio.ReadPrivateJSON(badJSON, 0, true); err == nil {
		t.Error("strict invalid JSON should error")
	}
	if m, err := safeio.ReadPrivateJSON(badJSON, 0, false); err != nil || len(m) != 0 {
		t.Errorf("non-strict invalid JSON = (%v, %v)", m, err)
	}
	arrJSON := filepath.Join(privDir, "arr.json")
	if err := os.WriteFile(arrJSON, []byte("[1,2]"), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := safeio.ReadPrivateJSON(arrJSON, 0, true); err == nil {
		t.Error("strict array JSON should error")
	}
	if m, err := safeio.ReadPrivateJSON(arrJSON, 0, false); err != nil || len(m) != 0 {
		t.Errorf("non-strict array JSON = (%v, %v)", m, err)
	}

	durableFile := filepath.Join(privDir, "durable.json")
	if err := safeio.WritePrivateJSON(durableFile, map[string]any{"durable": true}, true); err != nil {
		t.Fatalf("durable WritePrivateJSON error: %v", err)
	}
	if err := safeio.WriteAtomicBytes("/", []byte("x"), safeio.WriteOptions{}); err == nil {
		t.Error("root target should fail WriteAtomicBytes")
	}
	if _, err := safeio.RunSubprocessBounded(t.Context(), safeio.SubprocessOptions{}); err == nil {
		t.Error("empty argv should fail")
	}
	_, err = safeio.RunSubprocessBounded(t.Context(), safeio.SubprocessOptions{
		Argv:              []string{"/bin/sh", "-c", "sleep 5"},
		Timeout:           100 * time.Millisecond,
		DisableNewSession: true,
	})
	if !errors.Is(err, safeio.ErrTimeout) {
		t.Errorf("DisableNewSession timeout err = %v", err)
	}
	wrapped := &safeio.Error{Msg: "wrap", Err: os.ErrInvalid}
	if !errors.Is(wrapped, os.ErrInvalid) {
		t.Error("Error.Unwrap failed")
	}
	if _, err := safeio.OpenPrivateDirFD(filepath.Join(tmp, "does-not-exist"), safeio.DirOptions{}); !errors.Is(err, os.ErrNotExist) {
		t.Errorf("missing dir err = %v, want ErrNotExist", err)
	}
	symDirPath := filepath.Join(tmp, "sym-priv")
	if err := os.Symlink(privDir, symDirPath); err != nil {
		t.Fatal(err)
	}
	if _, err := safeio.OpenPrivateDirFD(symDirPath, safeio.DirOptions{}); err == nil || !strings.Contains(err.Error(), "without symlinks") {
		t.Errorf("symlink dir err = %v, want symlink error", err)
	}
	looseLock := filepath.Join(privDir, "loose.lock")
	if err := os.WriteFile(looseLock, nil, 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(looseLock, 0o644); err != nil {
		t.Fatal(err)
	}
	if _, err := safeio.AcquirePrivateLock(looseLock); err == nil || !strings.Contains(err.Error(), "0600") {
		t.Errorf("loose lock err = %v, want 0600 error", err)
	}
	var nilLock *safeio.Lock
	if err := nilLock.Close(); err != nil {
		t.Errorf("nil Lock.Close() = %v", err)
	}
	if _, ok := safeio.ResolveStateDir("   ", "demo", map[string]string{}); ok {
		t.Error("empty brain should return false")
	}
	goodBrain := filepath.Join(tmp, "good-brain")
	inside := filepath.Join(goodBrain, ".bf", "state", "custom")
	dir, ok := safeio.ResolveStateDir(goodBrain, "demo", map[string]string{"BF_STATE": inside, "BF_LOOP": "other"})
	if !ok || !strings.HasSuffix(dir, "/.bf/state/demo") {
		t.Errorf("BF_LOOP mismatch should fall back to demo, got (%q, %v)", dir, ok)
	}
	if _, err := safeio.ReadConfinedBytes(root, "real", safeio.ReadOptions{}); err == nil || !strings.Contains(err.Error(), "regular file") {
		t.Errorf("directory read err = %v, want regular file error", err)
	}
	if _, err := safeio.ReadConfinedBytes(root, "real/pub.txt", safeio.ReadOptions{Private: true}); err == nil || !strings.Contains(err.Error(), "0600") {
		t.Errorf("private read of 0644 err = %v, want 0600 error", err)
	}
	if _, err := safeio.RunSubprocessBounded(t.Context(), safeio.SubprocessOptions{
		Argv:        []string{"/bin/sh", "-c", "head -c 200 /dev/zero | tr '\\0' 'e' >&2"},
		Timeout:     5 * time.Second,
		StderrLimit: 32,
	}); err == nil || !strings.Contains(err.Error(), "exceeded") {
		t.Errorf("stderr overflow err = %v, want exceeded", err)
	}
	res, err := safeio.RunSubprocessBounded(t.Context(), safeio.SubprocessOptions{
		Argv:               []string{"/bin/sh", "-c", "printf '0123456789ABCDEF' >&2; printf 'done'"},
		Timeout:            5 * time.Second,
		StderrRollingLimit: 6,
	})
	if err != nil || res.ExitCode != 0 || string(res.Stdout) != "done" || string(res.Stderr) != "ABCDEF" {
		t.Errorf("rolling stderr single chunk = (%+v, %v)", res, err)
	}
	res, err = safeio.RunSubprocessBounded(t.Context(), safeio.SubprocessOptions{
		Argv:               []string{"/bin/sh", "-c", "printf 'aaa' >&2; sleep 0.02; printf 'bbb' >&2; printf 'ok'"},
		Timeout:            5 * time.Second,
		StderrRollingLimit: 5,
	})
	if err != nil || string(res.Stdout) != "ok" || string(res.Stderr) != "aabbb" {
		t.Errorf("rolling stderr multi chunk = (%+v, %v)", res, err)
	}
}

func TestSafeIORawTraversalAndCanonicalStateDir(t *testing.T) {
	tmp := t.TempDir()
	brain := filepath.Join(tmp, "brain")
	stateDir := filepath.Join(brain, ".bf", "state", "demo")
	if err := os.MkdirAll(stateDir, 0o700); err != nil {
		t.Fatal(err)
	}
	wantStateDir, err := filepath.EvalSymlinks(stateDir)
	if err != nil {
		t.Fatal(err)
	}
	sym := filepath.Join(tmp, "sym")
	if err := os.Symlink(brain, sym); err != nil {
		t.Fatal(err)
	}
	if _, err := safeio.OpenPrivateDirFD("", safeio.DirOptions{}); err == nil {
		t.Error("expected empty dir rejection")
	}
	if _, err := safeio.OpenPrivateDirFD(sym+"/../brain", safeio.DirOptions{}); err == nil {
		t.Error("expected raw '..' rejection in OpenPrivateDirFD")
	}
	if _, err := safeio.ReadConfinedBytes(brain, sym+"/../brain/.bf/state/demo", safeio.ReadOptions{}); err == nil {
		t.Error("expected raw '..' rejection in ReadConfinedBytes")
	}
	// ResolveStateDir rejects raw '..' traversal in BF_STATE and falls back to loop dir.
	if got, ok := safeio.ResolveStateDir(brain, "demo", map[string]string{"BF_STATE": sym + "/../brain/.bf/state/evil"}); !ok || got != wantStateDir {
		t.Errorf("ResolveStateDir raw '..' = (%q, %v), want %q", got, ok, wantStateDir)
	}
	// ResolveStateDir rejects intermediate symlink in BF_STATE.
	if got, ok := safeio.ResolveStateDir(brain, "demo", map[string]string{"BF_STATE": sym + "/.bf/state/evil"}); !ok || got != wantStateDir {
		t.Errorf("ResolveStateDir intermediate symlink = (%q, %v), want %q", got, ok, wantStateDir)
	}
	// RuntimeDir rejects raw '..'.
	t.Setenv("XDG_RUNTIME_DIR", sym+"/../brain/.bf/state/demo")
	if _, ok := safeio.RuntimeDir(); ok {
		t.Error("expected RuntimeDir to reject raw '..'")
	}
}
