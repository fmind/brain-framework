//go:build unix

package fsx_test

import (
	"bytes"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"testing"
	"time"

	"github.com/fmind/brain-framework/v41/internal/fsx"
)

func TestValidateRel(t *testing.T) {
	t.Parallel()
	valid := []string{"a.txt", "concepts/welcome.md", ".bf/state/events.jsonl"}
	for _, rel := range valid {
		if err := fsx.ValidateRel(rel); err != nil {
			t.Errorf("ValidateRel(%q) unexpected error: %v", rel, err)
		}
	}
	invalid := []string{"", "/abs", "a/../b", "../up", "a/./b", "a//b", "a\\b", "a\x00b", ".", ".."}
	for _, rel := range invalid {
		if err := fsx.ValidateRel(rel); !errors.Is(err, fsx.ErrInvalidPath) {
			t.Errorf("ValidateRel(%q) = %v, want ErrInvalidPath", rel, err)
		}
	}
}

func TestOpenStoreAndConfinement(t *testing.T) {
	t.Parallel()
	dir := t.TempDir()
	outside := filepath.Join(t.TempDir(), "secret.txt")
	if err := os.WriteFile(outside, []byte("top-secret"), 0o600); err != nil {
		t.Fatal(err)
	}
	linkPath := filepath.Join(dir, "link.txt")
	if err := os.Symlink(outside, linkPath); err != nil {
		t.Fatal(err)
	}
	fifoPath := filepath.Join(dir, "pipe")
	if err := syscall.Mkfifo(fifoPath, 0o600); err != nil {
		t.Fatal(err)
	}

	store, err := fsx.OpenStore(dir)
	if err != nil {
		t.Fatalf("OpenStore: %v", err)
	}
	defer func() { _ = store.Close() }()

	if _, err := fsx.ReadRegular(store.Root(), "link.txt", 1024, false); !errors.Is(err, fsx.ErrSymlink) {
		t.Errorf("symlink read = %v, want ErrSymlink", err)
	}
	if _, err := fsx.ReadRegular(store.Root(), "pipe", 1024, false); !errors.Is(err, fsx.ErrNonRegular) {
		t.Errorf("fifo read = %v, want ErrNonRegular", err)
	}
	if _, err := fsx.WriteAtomic(store.Root(), "link.txt", []byte("x"), 0o600, true); !errors.Is(err, fsx.ErrSymlink) {
		t.Errorf("symlink write = %v, want ErrSymlink", err)
	}
	if _, err := fsx.WriteAtomic(store.Root(), "pipe", []byte("x"), 0o600, true); !errors.Is(err, fsx.ErrNonRegular) {
		t.Errorf("fifo write = %v, want ErrNonRegular", err)
	}
	if err := fsx.DeleteRegular(store.Root(), "link.txt"); !errors.Is(err, fsx.ErrSymlink) {
		t.Errorf("symlink delete = %v, want ErrSymlink", err)
	}
	// Symlink as brain root must fail.
	rootLink := filepath.Join(t.TempDir(), "root-link")
	if err := os.Symlink(dir, rootLink); err != nil {
		t.Fatal(err)
	}
	if _, err := fsx.OpenStore(rootLink); !errors.Is(err, fsx.ErrSymlink) {
		t.Errorf("symlink root = %v, want ErrSymlink", err)
	}
}

func TestWriteAtomicAndPrivateModes(t *testing.T) {
	t.Parallel()
	dir := t.TempDir()
	store, err := fsx.OpenStore(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = store.Close() }()

	if _, err := fsx.WriteAtomic(store.Root(), ".bf/secret.json", []byte(`{"ok":true}`), 0o644, true); !errors.Is(err, fsx.ErrMode) {
		t.Errorf("wide private write = %v, want ErrMode", err)
	}
	sum, err := fsx.WriteAtomic(store.Root(), ".bf/state/loop.json", []byte(`{"ok":true}`), fsx.FileModePrivate, true)
	if err != nil || len(sum) != 64 {
		t.Fatalf("WriteAtomic failed: sum=%q err=%v", sum, err)
	}
	info, err := os.Lstat(filepath.Join(dir, ".bf/state/loop.json"))
	if err != nil {
		t.Fatal(err)
	}
	if info.Mode().Perm() != 0o600 {
		t.Errorf("file mode = %04o, want 0600", info.Mode().Perm())
	}
	dinfo, err := os.Lstat(filepath.Join(dir, ".bf/state"))
	if err != nil {
		t.Fatal(err)
	}
	if dinfo.Mode().Perm() != 0o700 {
		t.Errorf("dir mode = %04o, want 0700", dinfo.Mode().Perm())
	}
	// Widen mode and confirm private read fails closed.
	if err := os.Chmod(filepath.Join(dir, ".bf/state/loop.json"), 0o644); err != nil {
		t.Fatal(err)
	}
	if _, err := fsx.ReadRegular(store.Root(), ".bf/state/loop.json", 1024, true); !errors.Is(err, fsx.ErrMode) {
		t.Errorf("wide private read = %v, want ErrMode", err)
	}
}

func TestAppendHardlinkAndScanAndReverse(t *testing.T) {
	t.Parallel()
	dir := t.TempDir()
	store, err := fsx.OpenStore(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = store.Close() }()

	off1, err := fsx.AppendRegular(store.Root(), "memories/src.jsonl", []byte("{\"id\":\"1\"}\n"), true)
	if err != nil || off1 != 0 {
		t.Fatalf("first append: off=%d err=%v", off1, err)
	}
	off2, err := fsx.AppendRegular(store.Root(), "memories/src.jsonl", []byte("{\"id\":\"2\"}\n"), true)
	if err != nil || off2 != int64(len("{\"id\":\"1\"}\n")) {
		t.Fatalf("second append: off=%d err=%v", off2, err)
	}
	// Reject hardlink append.
	hard := filepath.Join(dir, "hard.jsonl")
	if err := os.Link(filepath.Join(dir, "memories/src.jsonl"), hard); err != nil {
		t.Fatal(err)
	}
	if _, err := fsx.AppendRegular(store.Root(), "memories/src.jsonl", []byte("{\"id\":\"3\"}\n"), true); !errors.Is(err, fsx.ErrHardlink) {
		t.Errorf("hardlink append = %v, want ErrHardlink", err)
	}
	if err := os.Remove(hard); err != nil {
		t.Fatal(err)
	}

	f, _, err := fsx.OpenRegularNoFollow(store.Root(), "memories/src.jsonl", true)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = f.Close() }()

	var offsets []int64
	var lines []string
	if err := fsx.ScanJSONLLines(f, 1024, func(off int64, line []byte) error {
		offsets = append(offsets, off)
		lines = append(lines, string(line))
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	if len(lines) != 2 || offsets[0] != 0 || offsets[1] != off2 {
		t.Fatalf("unexpected scan: offsets=%v lines=%v", offsets, lines)
	}
	raw, err := fsx.PreadExact(f, offsets[1], int64(len(lines[1])))
	if err != nil || string(raw) != lines[1] {
		t.Fatalf("PreadExact: %q err=%v", raw, err)
	}
	rev, trunc, err := fsx.ReadLinesReverse(f, 1024, 1, nil)
	if err != nil || !trunc || len(rev) != 1 || string(rev[0]) != `{"id":"2"}` {
		t.Fatalf("ReadLinesReverse: rev=%q trunc=%v err=%v", rev, trunc, err)
	}
}

func TestLockContentionAndOrphanCleanup(t *testing.T) {
	t.Parallel()
	dir := t.TempDir()
	store, err := fsx.OpenStore(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = store.Close() }()

	lk, err := fsx.AcquireLock(store.Root(), ".bf/locks/loop-demo.lock", 100*time.Millisecond)
	if err != nil {
		t.Fatalf("AcquireLock: %v", err)
	}
	held, err := fsx.IsLockHeld(store.Root(), ".bf/locks/loop-demo.lock")
	if err != nil || !held {
		t.Fatalf("IsLockHeld = %v, %v, want true", held, err)
	}
	if _, err := fsx.AcquireLock(store.Root(), ".bf/locks/loop-demo.lock", 0); !errors.Is(err, fsx.ErrBusy) {
		t.Errorf("second lock = %v, want ErrBusy", err)
	}
	if removed, err := fsx.TryUnlinkOrphanLock(store.Root(), "loop-demo.lock", 0); err != nil || removed {
		t.Errorf("held orphan unlink = %v, %v, want false", removed, err)
	}
	if err := lk.Release(); err != nil {
		t.Fatal(err)
	}
	if removed, err := fsx.TryUnlinkOrphanLock(store.Root(), "loop-demo.lock", 50*time.Millisecond); err != nil || !removed {
		t.Errorf("free orphan unlink = %v, %v, want true", removed, err)
	}
	if removed, err := fsx.TryUnlinkOrphanLock(store.Root(), "watch.lock", 0); err != nil || removed {
		t.Errorf("non-orphan prefix unlink = %v, %v, want false", removed, err)
	}
}

func TestJSONLLogHealAndCompact(t *testing.T) {
	t.Parallel()
	dir := t.TempDir()
	store, err := fsx.OpenStore(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = store.Close() }()

	log := fsx.JSONLLog{
		Rel:          "logs/demo.jsonl",
		LockRel:      ".bf/locks/log-demo.lock",
		MaxLines:     3,
		MaxBytes:     28,
		CompactBytes: 28,
	}
	// Seed corrupt tail without newline.
	if _, err := fsx.WriteAtomic(store.Root(), log.Rel, []byte(`{"n":1}`+"\n"+`{"broken":`), fsx.FileModePrivate, true); err != nil {
		t.Fatal(err)
	}
	issue, err := log.InspectTail(store.Root())
	if err != nil || !issue.HasCorruption || !issue.MissingLF {
		t.Fatalf("InspectTail = %+v err=%v", issue, err)
	}
	if err := log.Append(store.Root(), [][]byte{
		[]byte(`{"n":2}`),
		[]byte(`{"n":3}`),
		[]byte(`{"n":4}`),
	}, false); err != nil {
		t.Fatal(err)
	}
	data, err := fsx.ReadRegular(store.Root(), log.Rel, 4096, true)
	if err != nil {
		t.Fatal(err)
	}
	lines := strings.Split(strings.TrimSuffix(string(data), "\n"), "\n")
	if len(lines) != 3 || !strings.Contains(string(data), `"n":4`) || strings.Contains(string(data), "broken") {
		t.Fatalf("unexpected healed/compacted log:\n%s", data)
	}
}

func TestSwapDirAtomic(t *testing.T) {
	t.Parallel()
	parent := t.TempDir()
	stage := filepath.Join(parent, ".stage")
	dest := filepath.Join(parent, "view")
	if err := os.MkdirAll(stage, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(stage, "marker.txt"), []byte("v1"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := fsx.SwapDirAtomic(parent, ".stage", "view"); err != nil {
		t.Fatalf("initial swap: %v", err)
	}
	got, err := os.ReadFile(filepath.Join(dest, "marker.txt"))
	if err != nil || !bytes.Equal(got, []byte("v1")) {
		t.Fatalf("after v1 swap: %q err=%v", got, err)
	}
	if err := os.MkdirAll(stage, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(stage, "marker.txt"), []byte("v2"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := fsx.SwapDirAtomic(parent, ".stage", "view"); err != nil {
		t.Fatalf("replace swap: %v", err)
	}
	got, err = os.ReadFile(filepath.Join(dest, "marker.txt"))
	if err != nil || !bytes.Equal(got, []byte("v2")) {
		t.Fatalf("after v2 swap: %q err=%v", got, err)
	}
	if _, err := os.Lstat(stage); !errors.Is(err, os.ErrNotExist) {
		t.Errorf("stage dir still exists: %v", err)
	}
}
