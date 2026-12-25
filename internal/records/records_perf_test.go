package records_test

import (
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/fmind/brain-framework/v41/internal/config"
	"github.com/fmind/brain-framework/v41/internal/fsx"
	"github.com/fmind/brain-framework/v41/internal/index"
	"github.com/fmind/brain-framework/v41/internal/records"
)

func TestUnbuiltNoteRefsStatCacheFastPathAndGuards(t *testing.T) {
	t.Parallel()
	ctx := t.Context()
	dir := filepath.Join(t.TempDir(), "brain")
	if _, err := records.InitBrain(ctx, dir, "statcache", "Stat cache fast path.", "41.0.0"); err != nil {
		t.Fatal(err)
	}
	store, err := fsx.OpenStore(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = store.Close() }()
	cfg, err := config.Load(store)
	if err != nil {
		t.Fatal(err)
	}

	noteRel := "concepts/alpha.md"
	noteContent := "---\ntype: concept\nstatus: stable\n---\n\n# Alpha\n\nBody text A.\n"
	if _, err := fsx.WriteAtomic(store.Root(), noteRel, []byte(noteContent), 0o644, false); err != nil {
		t.Fatal(err)
	}
	// Backdate note mtime so the stat cache fast path skips hashing on read.
	past := time.Now().Add(-5 * time.Second)
	if err := os.Chtimes(store.Abs(noteRel), past, past); err != nil {
		t.Fatal(err)
	}
	if res, err := records.BuildNotes(ctx, store, cfg, "41.0.0", false, nil); err != nil || !res.OK {
		t.Fatalf("BuildNotes: %+v err=%v", res, err)
	}
	cacheAbs := store.Abs(".bf/cache/notes.stat.json")
	if _, err := os.Stat(cacheAbs); err != nil {
		t.Fatalf("expected notes.stat.json to exist: %v", err)
	}
	if unbuilt, err := records.UnbuiltNoteRefs(store); err != nil || len(unbuilt) != 0 {
		t.Fatalf("expected clean fast path: %v err=%v", unbuilt, err)
	}

	// Corrupt cache falls back cleanly to SHA-256 verification.
	if err := os.WriteFile(cacheAbs, []byte("{corrupt"), 0o600); err != nil {
		t.Fatal(err)
	}
	if unbuilt, err := records.UnbuiltNoteRefs(store); err != nil || len(unbuilt) != 0 {
		t.Fatalf("expected clean fallback on corrupt cache: %v err=%v", unbuilt, err)
	}

	// Rebuild cache, then delete it and confirm UnbuiltNoteRefs stays strictly read-only.
	if _, err := records.BuildNotes(ctx, store, cfg, "41.0.0", false, nil); err != nil {
		t.Fatal(err)
	}
	if err := os.Remove(cacheAbs); err != nil {
		t.Fatal(err)
	}
	if unbuilt, err := records.UnbuiltNoteRefs(store); err != nil || len(unbuilt) != 0 {
		t.Fatalf("expected clean read without cache: %v err=%v", unbuilt, err)
	}
	if _, err := os.Stat(cacheAbs); !os.IsNotExist(err) {
		t.Fatalf("UnbuiltNoteRefs must remain read-only, got stat err=%v", err)
	}

	// Rebuild with fresh cache, then overwrite note with identical byte length (racy-git + content check).
	if _, err := records.BuildNotes(ctx, store, cfg, "41.0.0", false, nil); err != nil {
		t.Fatal(err)
	}
	modContent := "---\ntype: concept\nstatus: stable\n---\n\n# Alpha\n\nBody text B.\n"
	if len(modContent) != len(noteContent) {
		t.Fatal("test fixture must preserve byte length")
	}
	if err := os.WriteFile(store.Abs(noteRel), []byte(modContent), 0o644); err != nil {
		t.Fatal(err)
	}
	unbuilt, err := records.UnbuiltNoteRefs(store)
	if err != nil || !slices.Contains(unbuilt, noteRel) {
		t.Fatalf("expected modified note detected: %v err=%v", unbuilt, err)
	}

	// Adding a new note is detected immediately.
	if _, err := records.BuildNotes(ctx, store, cfg, "41.0.0", false, nil); err != nil {
		t.Fatal(err)
	}
	newRel := "concepts/beta.md"
	if _, err := fsx.WriteAtomic(store.Root(), newRel, []byte("---\ntype: concept\n---\n# Beta\n"), 0o644, false); err != nil {
		t.Fatal(err)
	}
	unbuilt, err = records.UnbuiltNoteRefs(store)
	if err != nil || !slices.Contains(unbuilt, newRel) {
		t.Fatalf("expected added note detected: %v err=%v", unbuilt, err)
	}

	// Deleting a note is detected immediately.
	if err := os.Remove(store.Abs(newRel)); err != nil {
		t.Fatal(err)
	}
	if err := os.Remove(store.Abs(noteRel)); err != nil {
		t.Fatal(err)
	}
	unbuilt, err = records.UnbuiltNoteRefs(store)
	if err != nil || !slices.Contains(unbuilt, noteRel) {
		t.Fatalf("expected deleted note detected: %v err=%v", unbuilt, err)
	}
}

func TestBuildNotesRewritesCorruptNotesJSONLAndAddsMissingNewline(t *testing.T) {
	t.Parallel()
	ctx := t.Context()
	dir := filepath.Join(t.TempDir(), "brain")
	if _, err := records.InitBrain(ctx, dir, "corruptnotes", "Corrupt notes jsonl.", "41.0.0"); err != nil {
		t.Fatal(err)
	}
	store, err := fsx.OpenStore(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = store.Close() }()
	cfg, err := config.Load(store)
	if err != nil {
		t.Fatal(err)
	}
	if res, err := records.BuildNotes(ctx, store, cfg, "41.0.0", false, nil); err != nil || !res.OK {
		t.Fatalf("initial BuildNotes: %+v err=%v", res, err)
	}
	// Append a corrupt line while keeping notes.sig untouched; BuildNotes must rewrite and heal.
	notesAbs := store.Abs("memories/_notes.jsonl")
	raw, err := os.ReadFile(notesAbs)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(notesAbs, append(raw, []byte("{corrupt\n")...), 0o600); err != nil {
		t.Fatal(err)
	}
	unbuilt, corrupt, err := records.NotesNeedBuild(store)
	if err != nil || !corrupt || len(unbuilt) != 0 {
		t.Fatalf("NotesNeedBuild expected corrupt=true, unbuilt=0: unbuilt=%v corrupt=%v err=%v", unbuilt, corrupt, err)
	}
	if res, err := records.BuildNotes(ctx, store, cfg, "41.0.0", false, nil); err != nil || !res.OK {
		t.Fatalf("heal BuildNotes: %+v err=%v", res, err)
	}
	healed, err := os.ReadFile(notesAbs)
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(healed), "{corrupt") {
		t.Fatalf("corrupt line survived BuildNotes: %s", healed)
	}

	// Remove trailing newline from _notes.jsonl and add a second note; reused line must gain '\n'.
	trimmed := strings.TrimRight(string(healed), "\n")
	if err := os.WriteFile(notesAbs, []byte(trimmed), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := fsx.WriteAtomic(store.Root(), "concepts/second.md", []byte("---\ntype: concept\n---\n# Second\n"), 0o644, false); err != nil {
		t.Fatal(err)
	}
	if res, err := records.BuildNotes(ctx, store, cfg, "41.0.0", false, nil); err != nil || !res.OK {
		t.Fatalf("newline BuildNotes: %+v err=%v", res, err)
	}
	after, err := os.ReadFile(notesAbs)
	if err != nil {
		t.Fatal(err)
	}
	if strings.Count(string(after), "\n") < 2 {
		t.Fatalf("expected separate JSONL lines after adding note: %q", after)
	}
}

func TestIngestLargeSnapshotDeleteAndShiftKeepSurvivors(t *testing.T) {
	t.Parallel()
	ctx := t.Context()
	dir := filepath.Join(t.TempDir(), "brain")
	if _, err := records.InitBrain(ctx, dir, "ingdelta", "Delta bounds.", "41.0.0"); err != nil {
		t.Fatal(err)
	}
	store, err := fsx.OpenStore(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = store.Close() }()
	cfg, err := config.Load(store)
	if err != nil {
		t.Fatal(err)
	}
	sig := records.BuildSignature(store, cfg, "41.0.0")

	// Seed 1070 records: exceed both MaxDeltaDeletes (500) and MaxDeltaShifts (1000).
	const total = 1070
	const keep = 550
	var seed strings.Builder
	for i := range total {
		fmt.Fprintf(&seed, `{"id":"r%04d","title":"Item %04d","created":"2026-01-01T00:00:00Z"}`+"\n", i, i)
	}
	res, err := records.Ingest(ctx, store, cfg, []byte(seed.String()), records.IngestOptions{
		Source: "items", Mode: "upsert", BuildSig: sig,
	})
	if err != nil || res.Added != total || res.Total != total {
		t.Fatalf("seed ingest: %+v err=%v", res, err)
	}

	// Shift > 1000 lines by changing record 0 to a longer title while keeping all 1070 records.
	shiftPayload := `{"id":"r0000","title":"Item 0000 Expanded Title For Offset Shift","created":"2026-01-01T00:00:00Z"}` + "\n"
	resShift, err := records.Ingest(ctx, store, cfg, []byte(shiftPayload), records.IngestOptions{
		Source: "items", Mode: "upsert", BuildSig: sig,
	})
	if err != nil || resShift.Updated != 1 || resShift.Total != total {
		t.Fatalf("shift ingest: %+v err=%v", resShift, err)
	}

	// Verify tail record survived shift and index synced cleanly.
	rdr := index.OpenReader(ctx, store)
	if fresh, ferr := rdr.IsFresh(cfg.SearchExcl, []string{"items"}); ferr != nil || !fresh {
		_ = rdr.Close()
		t.Fatalf("index stale after shift: fresh=%v err=%v", fresh, ferr)
	}
	if _, _, found, err := rdr.LookupRef(ctx, "items:r1069"); err != nil || !found {
		_ = rdr.Close()
		t.Fatalf("tail record missing after shift: found=%v err=%v", found, err)
	}
	_ = rdr.Close()

	// Snapshot deleting 520 records (> MaxDeltaDeletes=500) while keeping 550 survivors.
	var snap strings.Builder
	for i := range keep {
		fmt.Fprintf(&snap, `{"id":"r%04d","title":"Item %04d","created":"2026-01-01T00:00:00Z"}`+"\n", i, i)
	}
	resSnap, err := records.Ingest(ctx, store, cfg, []byte(snap.String()), records.IngestOptions{
		Source: "items", Mode: "snapshot", AllowRemoval: true, BuildSig: sig,
	})
	if err != nil || resSnap.Removed != total-keep || resSnap.Total != keep {
		t.Fatalf("snapshot delete ingest: %+v err=%v", resSnap, err)
	}

	// Verify all surviving records remain intact and SQLite index matches.
	rdr2 := index.OpenReader(ctx, store)
	defer func() { _ = rdr2.Close() }()
	if fresh, ferr := rdr2.IsFresh(cfg.SearchExcl, []string{"items"}); ferr != nil || !fresh {
		t.Fatalf("index stale after large snapshot delete: fresh=%v err=%v", fresh, ferr)
	}
	cnt, ok, err := rdr2.SourceCount(ctx, "items")
	if err != nil || !ok || cnt != keep {
		t.Fatalf("SourceCount = %d ok=%v err=%v, want %d", cnt, ok, err, keep)
	}
	rec, _, found, err := rdr2.LookupRef(ctx, "items:r0549")
	if err != nil || !found || rec.Title != "Item 0549" {
		t.Fatalf("survivor LookupRef(items:r0549) = %+v found=%v err=%v", rec, found, err)
	}
}
