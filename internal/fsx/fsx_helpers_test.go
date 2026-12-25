package fsx_test

import (
	"bytes"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/fmind/brain-framework/v41/internal/fsx"
)

func TestFSXAdditionalHelpersAndAbsGuards(t *testing.T) {
	t.Parallel()
	dir := filepath.Join(t.TempDir(), "brain")
	if err := fsx.OpenOrCreatePrivateDir(dir); err != nil {
		t.Fatalf("OpenOrCreatePrivateDir: %v", err)
	}
	if err := fsx.RejectSymlinkAncestors(filepath.Join(dir, "sub/file.txt")); err != nil {
		t.Fatalf("RejectSymlinkAncestors: %v", err)
	}
	st, err := fsx.OpenStore(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = st.Close() }()
	if st.RootPath() != dir || st.Abs("a.txt") != filepath.Join(dir, "a.txt") {
		t.Fatal("Store path helpers mismatch")
	}
	if _, err := fsx.WriteAtomic(st.Root(), "a.jsonl", []byte("{\"k\":1}\n"), fsx.FileModePrivate, true); err != nil {
		t.Fatal(err)
	}
	exists, err := fsx.ExistsRegular(st.Root(), "a.jsonl")
	if err != nil || !exists {
		t.Fatalf("ExistsRegular: %v %v", exists, err)
	}
	f, info, err := fsx.OpenRegularAbsNoFollow(st.Abs("a.jsonl"), true)
	if err != nil {
		t.Fatal(err)
	}
	if err := fsx.CheckOwnerInfo(info, "a.jsonl"); err != nil {
		t.Fatal(err)
	}
	endsNL, err := fsx.EndsWithNewline(f)
	if err != nil || !endsNL {
		t.Fatalf("EndsWithNewline: %v %v", endsNL, err)
	}
	mt, sz, ino := fsx.FileStat(info)
	if sz <= 0 || ino == 0 || mt == 0 {
		t.Fatalf("FileStat: %d %d %d", mt, sz, ino)
	}
	_ = f.Close()
	if got := fsx.CanonicalizeOSPrefix("/tmp/demo"); got == "" {
		t.Fatal("CanonicalizeOSPrefix returned empty string")
	}
	if _, err := fsx.AppendRegular(st.Root(), "append.jsonl", []byte("{\"n\":1}\n"), true); err != nil {
		t.Fatalf("AppendRegular create: %v", err)
	}
	if _, err := fsx.AppendRegular(st.Root(), "append.jsonl", []byte("{\"n\":2}\n"), true); err != nil {
		t.Fatalf("AppendRegular append: %v", err)
	}
	if err := fsx.DeleteRegular(st.Root(), "a.jsonl"); err != nil {
		t.Fatal(err)
	}
	if exists, _ := fsx.ExistsRegular(st.Root(), "a.jsonl"); exists {
		t.Fatal("expected deleted file absent")
	}
	// Symlink ancestor rejection.
	target := t.TempDir()
	link := filepath.Join(dir, "sym")
	if err := os.Symlink(target, link); err != nil {
		t.Fatal(err)
	}
	if err := fsx.RejectSymlinkAncestors(filepath.Join(link, "child")); err == nil {
		t.Fatal("expected symlink ancestor rejection")
	}
	var nilLock *fsx.Lock
	if nilLock.Rel() != "" {
		t.Fatal("expected empty Rel for nil lock")
	}
	lk, err := fsx.AcquireLock(st.Root(), ".bf/locks/test.lock", 0)
	if err != nil {
		t.Fatalf("AcquireLock: %v", err)
	}
	if lk.Rel() != ".bf/locks/test.lock" {
		t.Fatalf("Lock.Rel() = %q", lk.Rel())
	}
	if err := lk.Release(); err != nil {
		t.Fatalf("Lock.Release: %v", err)
	}
	if _, _, err := fsx.OpenRegularAbsNoFollow(link, true); err == nil {
		t.Fatal("expected symlink rejection from OpenRegularAbsNoFollow")
	}
	log := fsx.JSONLLog{Rel: ".bf/state/test.jsonl", LockRel: ".bf/locks/testlog.lock", MaxBytes: 200, MaxLines: 3}
	for range 6 {
		if err := log.Append(st.Root(), [][]byte{[]byte(`{"msg":"hello world payload for compaction test"}`)}, false); err != nil {
			t.Fatalf("JSONLLog.Append: %v", err)
		}
	}
}

func TestFSXTailCompactionSizeGateAndReadDirNoFollow(t *testing.T) {
	t.Parallel()
	dir := filepath.Join(t.TempDir(), "brain")
	if err := fsx.OpenOrCreatePrivateDir(dir); err != nil {
		t.Fatal(err)
	}
	st, err := fsx.OpenStore(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = st.Close() }()

	// Size-gated MaybeCompact does not rewrite when file size <= MaxBytes.
	smallLog := fsx.JSONLLog{Rel: ".bf/state/small.jsonl", LockRel: ".bf/locks/small.lock", MaxBytes: 500, MaxLines: 1}
	smallContent := []byte(`{"n":1}` + "\n" + `{"n":2}` + "\n")
	if _, err := fsx.WriteAtomic(st.Root(), smallLog.Rel, smallContent, fsx.FileModePrivate, true); err != nil {
		t.Fatal(err)
	}
	if err := smallLog.MaybeCompact(st.Root()); err != nil {
		t.Fatal(err)
	}
	gotSmall, err := fsx.ReadRegular(st.Root(), smallLog.Rel, 4096, true)
	if err != nil || !bytes.Equal(gotSmall, smallContent) {
		t.Fatalf("MaybeCompact rewrote file <= MaxBytes: got=%q err=%v", gotSmall, err)
	}

	// File > maxCap (2 * MaxBytes) tail-compacts preserving newest valid lines (never 0 bytes).
	bigLog := fsx.JSONLLog{Rel: ".bf/state/big.jsonl", LockRel: ".bf/locks/big.lock", MaxBytes: 100, CompactBytes: 80, MaxLines: 10}
	var buf strings.Builder
	for i := range 20 {
		fmt.Fprintf(&buf, `{"idx":%d,"pad":"0123456789"}`+"\n", i)
	}
	if _, err := fsx.WriteAtomic(st.Root(), bigLog.Rel, []byte(buf.String()), fsx.FileModePrivate, true); err != nil {
		t.Fatal(err)
	}
	if err := bigLog.MaybeCompact(st.Root()); err != nil {
		t.Fatalf("big MaybeCompact: %v", err)
	}
	gotBig, err := fsx.ReadRegular(st.Root(), bigLog.Rel, 4096, true)
	if err != nil || len(gotBig) == 0 || !strings.Contains(string(gotBig), `"idx":`) {
		t.Fatalf("tail compaction wiped or corrupted file: len=%d err=%v content=%q", len(gotBig), err, gotBig)
	}

	// ReadDirNoFollow rejects symlinked directory inside root.
	outside := t.TempDir()
	if err := os.Symlink(outside, st.Abs("symdir")); err != nil {
		t.Fatal(err)
	}
	if _, err := fsx.ReadDirNoFollow(st.Root(), "symdir", false); err == nil {
		t.Fatal("expected ReadDirNoFollow to reject symlinked directory")
	}
}
