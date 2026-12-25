package state

import (
	"errors"
	"os"
	"path/filepath"
	"testing"

	"github.com/fmind/brain-framework/v41/internal/fsx"
)

func TestEventsScanPropagatesPreadExactErrors(t *testing.T) {
	t.Parallel()
	p := filepath.Join(t.TempDir(), "events.jsonl")
	line := []byte(`{"seq":1,"id":"evt-1-abcd","time":"2026-12-25T00:00:00Z","kind":"demo.ping","source":"demo","data":{}}` + "\n")
	if err := os.WriteFile(p, line, 0o600); err != nil {
		t.Fatal(err)
	}
	f, err := os.Open(p)
	if err != nil {
		t.Fatal(err)
	}
	badSize := int64(len(line)) + 64

	if _, err := latestSeqFD(f, badSize); err == nil {
		t.Error("expected latestSeqFD error on short read")
	}
	if _, err := firstSeqFD(f, badSize); err == nil {
		t.Error("expected firstSeqFD error on short read")
	}
	if _, _, err := boundsFD(f, badSize); err == nil {
		t.Error("expected boundsFD error on short read")
	}
	if err := iterBackwardSegments(f, badSize, func([]byte) bool { return true }); err == nil {
		t.Error("expected iterBackwardSegments error on short read")
	}
	if _, _, err := scanEventsBackward(f, badSize, 0); err == nil {
		t.Error("expected scanEventsBackward error on short read")
	}

	if err := f.Close(); err != nil {
		t.Fatal(err)
	}
	actualSize := int64(len(line))
	if _, err := latestSeqFD(f, actualSize); err == nil {
		t.Error("expected latestSeqFD error on closed file")
	}
	if _, err := firstSeqFD(f, actualSize); err == nil {
		t.Error("expected firstSeqFD error on closed file")
	}
	if _, _, err := boundsFD(f, actualSize); err == nil {
		t.Error("expected boundsFD error on closed file")
	}
	if err := iterBackwardSegments(f, actualSize, func([]byte) bool { return true }); err == nil {
		t.Error("expected iterBackwardSegments error on closed file")
	}
	if _, _, err := scanEventsBackward(f, actualSize, 0); err == nil {
		t.Error("expected scanEventsBackward error on closed file")
	}
}

func TestEventsReadWrappersFailClosedOnSymlink(t *testing.T) {
	t.Parallel()
	dir := filepath.Join(t.TempDir(), "brain")
	if err := os.MkdirAll(filepath.Join(dir, ".bf", "state"), 0o700); err != nil {
		t.Fatal(err)
	}
	target := filepath.Join(t.TempDir(), "outside.jsonl")
	if err := os.WriteFile(target, []byte(`{"seq":1,"id":"evt-1-abcd","time":"2026-12-25T00:00:00Z","kind":"demo.ping","source":"demo","data":{"id":"x"}}`+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(target, filepath.Join(dir, EventsRel)); err != nil {
		t.Fatal(err)
	}
	store, err := fsx.OpenStore(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = store.Close() }()

	if _, _, err := EventBounds(store); !errors.Is(err, fsx.ErrSymlink) {
		t.Errorf("EventBounds err = %v, want ErrSymlink", err)
	}
	if _, err := LatestEventSeq(store); !errors.Is(err, fsx.ErrSymlink) {
		t.Errorf("LatestEventSeq err = %v, want ErrSymlink", err)
	}
	if _, _, _, _, err := ReadEventsWindow(store, 0, true); !errors.Is(err, fsx.ErrSymlink) {
		t.Errorf("ReadEventsWindow err = %v, want ErrSymlink", err)
	}
	wanted := map[dedupeKey]bool{{source: "demo", kind: "demo.ping", id: "x"}: true}
	if _, err := scanDedupeHitsBackward(store, wanted); !errors.Is(err, fsx.ErrSymlink) {
		t.Errorf("scanDedupeHitsBackward err = %v, want ErrSymlink", err)
	}
	if _, err := scanFilteredEvents(store, 0, ListEventsOptions{Limit: 10}, nil); !errors.Is(err, fsx.ErrSymlink) {
		t.Errorf("scanFilteredEvents err = %v, want ErrSymlink", err)
	}
}

func TestEventBusDedupeCacheNotPoisonedByUnvalidatedEmit(t *testing.T) {
	t.Parallel()
	dir := filepath.Join(t.TempDir(), "brain")
	if err := os.MkdirAll(filepath.Join(dir, ".bf", "state"), 0o700); err != nil {
		t.Fatal(err)
	}
	store, err := fsx.OpenStore(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = store.Close() }()

	watchBus := NewEventBus(store)
	watchBus.EnableDedupeCache()
	extBus := NewEventBus(store)

	// 1. Seed dedupe cache on watchBus.
	if _, _, err := watchBus.EmitBatch("demo", []EventEntry{{Kind: "demo.tick", Data: map[string]any{"id": "init"}}}, EmitOptions{Dedupe: true}); err != nil {
		t.Fatal(err)
	}
	// 2. External process appends an event with id "ext-1".
	if _, _, err := extBus.EmitBatch("demo", []EventEntry{{Kind: "demo.tick", Data: map[string]any{"id": "ext-1"}}}, EmitOptions{Dedupe: true}); err != nil {
		t.Fatal(err)
	}
	// 3. watchBus emits a non-deduped event (e.g. notes.built), which must invalidate cache rather than stamp post-append stat.
	if _, _, err := watchBus.EmitBatch("bf", []EventEntry{{Kind: "notes.built", Data: map[string]any{"built": 1}}}, EmitOptions{}); err != nil {
		t.Fatal(err)
	}
	// 4. Subsequent deduped emit of "ext-1" must reload from disk and deduplicate.
	written, deduped, err := watchBus.EmitBatch("demo", []EventEntry{{Kind: "demo.tick", Data: map[string]any{"id": "ext-1"}}}, EmitOptions{Dedupe: true})
	if err != nil || !deduped || len(written) != 0 {
		t.Fatalf("expected external event ext-1 deduped after non-deduped emit: written=%+v deduped=%v err=%v", written, deduped, err)
	}
}
