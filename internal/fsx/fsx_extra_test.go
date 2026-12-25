package fsx_test

import (
	"os"
	"path/filepath"
	"syscall"
	"testing"
	"time"

	"github.com/fmind/brain-framework/v41/internal/fsx"
)

func TestFSXJSONLLogHealCompactLocksAndSwap(t *testing.T) {
	t.Parallel()
	dir := filepath.Join(t.TempDir(), "root")
	if err := os.MkdirAll(dir, 0o700); err != nil {
		t.Fatal(err)
	}
	st, err := fsx.OpenStore(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = st.Close() }()

	lg := fsx.JSONLLog{Rel: "logs/test.jsonl", LockRel: ".bf/locks/log-test.lock", MaxLines: 3, MaxBytes: 120, CompactBytes: 80, LockWait: time.Second}
	lines := [][]byte{[]byte(`{"n":1,"msg":"first"}`), []byte(`{"n":2,"msg":"second"}`), []byte(`{"n":3,"msg":"third"}`), []byte(`{"n":4,"msg":"fourth"}`)}
	if err := lg.Append(st.Root(), lines, false); err != nil {
		t.Fatalf("Append: %v", err)
	}
	issue, err := lg.InspectTail(st.Root())
	if err != nil || issue.HasCorruption {
		t.Fatalf("InspectTail clean: %+v err=%v", issue, err)
	}
	// Inject corrupt tail and confirm Append heals it.
	if _, err := fsx.AppendRegular(st.Root(), "logs/test.jsonl", []byte("{bad"), true); err != nil {
		t.Fatal(err)
	}
	issue, err = lg.InspectTail(st.Root())
	if err != nil || !issue.HasCorruption {
		t.Fatalf("expected corrupt tail detection: %+v err=%v", issue, err)
	}
	if err := lg.Append(st.Root(), [][]byte{[]byte(`{"n":5}`)}, false); err != nil {
		t.Fatalf("Append heal: %v", err)
	}

	// Lock busy check + orphan unlink.
	lk, err := fsx.AcquireLock(st.Root(), ".bf/locks/loop-a.lock", time.Second)
	if err != nil {
		t.Fatal(err)
	}
	held, err := fsx.IsLockHeld(st.Root(), ".bf/locks/loop-a.lock")
	if err != nil || !held {
		t.Fatalf("expected lock held: %v %v", held, err)
	}
	if ok, _ := fsx.TryUnlinkOrphanLock(st.Root(), "loop-a.lock", 0); ok {
		t.Fatal("must not unlink held lock")
	}
	_ = lk.Release()
	if ok, err := fsx.TryUnlinkOrphanLock(st.Root(), "loop-a.lock", 0); err != nil || !ok {
		t.Fatalf("expected orphan unlink: %v %v", ok, err)
	}

	// Atomic dir swap (new dest and existing dest).
	parent := t.TempDir()
	stage1 := filepath.Join(parent, "stage1")
	stage2 := filepath.Join(parent, "stage2")
	_ = os.Mkdir(stage1, 0o700)
	_ = os.Mkdir(stage2, 0o700)
	_ = os.WriteFile(filepath.Join(stage1, "v.txt"), []byte("1"), 0o600)
	_ = os.WriteFile(filepath.Join(stage2, "v.txt"), []byte("2"), 0o600)
	if err := fsx.SwapDirAtomic(parent, "stage1", "live"); err != nil {
		t.Fatalf("SwapDirAtomic create: %v", err)
	}
	if err := fsx.SwapDirAtomic(parent, "stage2", "live"); err != nil {
		t.Fatalf("SwapDirAtomic replace: %v", err)
	}
	raw, err := os.ReadFile(filepath.Join(parent, "live/v.txt"))
	if err != nil || string(raw) != "2" {
		t.Fatalf("unexpected swapped content: %q err=%v", raw, err)
	}

	// ValidateRel negative cases.
	for _, bad := range []string{"", "/abs", "../up", "a/../b", "a\\b", "a\x00b"} {
		if err := fsx.ValidateRel(bad); err == nil {
			t.Fatalf("expected ValidateRel error for %q", bad)
		}
	}

	// AppendRegular must reject a FIFO immediately without blocking.
	fifoPath := filepath.Join(dir, "logs", "pipe.jsonl")
	if err := syscall.Mkfifo(fifoPath, 0o600); err != nil {
		t.Fatalf("mkfifo: %v", err)
	}
	if _, err := fsx.AppendRegular(st.Root(), "logs/pipe.jsonl", []byte("x\n"), true); err == nil {
		t.Fatal("expected AppendRegular to reject FIFO without blocking")
	}
}
