package index_test

import (
	"context"
	"os"
	"path/filepath"
	"testing"

	"github.com/fmind/brain-framework/v41/internal/config"
	"github.com/fmind/brain-framework/v41/internal/fsx"
	"github.com/fmind/brain-framework/v41/internal/index"
	"github.com/fmind/brain-framework/v41/internal/records"
)

func TestIndexDeltaSyncAndCorruptionRecovery(t *testing.T) {
	t.Parallel()
	ctx := context.Background()
	dir := filepath.Join(t.TempDir(), "brain")
	if _, err := records.InitBrain(ctx, dir, "idxd", "Delta test.", "41.0.0"); err != nil {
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
	if _, err := records.Ingest(ctx, store, cfg, []byte(`{"id":"1","title":"One","text":"first"}`+"\n"+`{"id":"2","title":"Two","text":"second"}`+"\n"), records.IngestOptions{Source: "items", Mode: "upsert", BuildSig: sig}); err != nil {
		t.Fatal(err)
	}
	if _, err := records.Ingest(ctx, store, cfg, []byte(`{"id":"1","title":"OneUpdated","text":"updated"}`+"\n"), records.IngestOptions{Source: "items", Mode: "upsert", BuildSig: sig}); err != nil {
		t.Fatal(err)
	}
	// Pure append after index exists exercises SyncSourceDelta AppendOnly branch.
	if _, err := records.Ingest(ctx, store, cfg, []byte(`{"id":"3","title":"Three","text":"third"}`+"\n"), records.IngestOptions{Source: "items", Mode: "upsert", BuildSig: sig}); err != nil {
		t.Fatal(err)
	}
	// Corrupt SQLite file triggers auto-recovery on SyncAll.
	if err := os.WriteFile(store.Abs(index.CacheRel), []byte("not a sqlite database"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := index.SyncAll(ctx, store, cfg.Name, sig, cfg.SearchExcl, nil, false); err != nil {
		t.Fatalf("SyncAll corruption recovery failed: %v", err)
	}
	rdr := index.OpenReader(ctx, store)
	defer func() { _ = rdr.Close() }()
	if !rdr.Available() {
		t.Fatalf("expected recovered index available: %s", rdr.Warning())
	}
	if _, _, ok, err := rdr.LookupRef(ctx, "items:3"); err != nil || !ok {
		t.Fatalf("expected items:3 indexed after recovery: ok=%v err=%v", ok, err)
	}
}
