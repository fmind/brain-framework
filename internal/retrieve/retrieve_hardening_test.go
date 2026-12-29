package retrieve_test

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/fmind/brain-framework/v45/internal/config"
	"github.com/fmind/brain-framework/v45/internal/fsx"
	"github.com/fmind/brain-framework/v45/internal/health"
	"github.com/fmind/brain-framework/v45/internal/records"
	"github.com/fmind/brain-framework/v45/internal/retrieve"
	"github.com/fmind/brain-framework/v45/internal/state"
)

func TestReadLogsFailsClosedOnSymlinkAndSortsByInstant(t *testing.T) {
	t.Parallel()
	ctx := t.Context()
	dir := filepath.Join(t.TempDir(), "brain")
	if _, err := records.InitBrain(ctx, dir, "loghard", "Log hardening.", "41.0.0"); err != nil {
		t.Fatal(err)
	}
	bfYAML := "version: 27\nname: loghard\ntimezone: UTC\nloops:\n  a:\n    run: [echo, a]\n  b:\n    run: [echo, b]\n"
	if err := os.WriteFile(filepath.Join(dir, "bf.yaml"), []byte(bfYAML), 0o600); err != nil {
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
	if err := os.MkdirAll(filepath.Join(dir, "logs"), 0o700); err != nil {
		t.Fatal(err)
	}
	// +02:00 instant is 08:00Z (older), 09:00Z is newer.
	if err := os.WriteFile(filepath.Join(dir, "logs", "a.jsonl"), []byte(`{"time":"2026-12-25T10:00:00+02:00","run":"r-old","message":"old"}`+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "logs", "b.jsonl"), []byte(`{"time":"2026-12-25T09:00:00Z","run":"r-new","message":"new"}`+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	res, err := state.ReadLogs(store, cfg.Name, state.LogsOptions{Limit: 10})
	if err != nil {
		t.Fatalf("ReadLogs: %v", err)
	}
	if len(res.Items) != 2 || res.Items[0].Run != "r-old" || res.Items[1].Run != "r-new" {
		t.Fatalf("ReadLogs did not sort mixed-offset timestamps chronologically: %+v", res.Items)
	}

	// Replace logs/a.jsonl with a symlink and ensure ReadLogs fails closed.
	target := filepath.Join(t.TempDir(), "outside.jsonl")
	if err := os.WriteFile(target, []byte(`{"time":"2026-12-25T09:00:00Z","message":"x"}`+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	_ = os.Remove(filepath.Join(dir, "logs", "a.jsonl"))
	if err := os.Symlink(target, filepath.Join(dir, "logs", "a.jsonl")); err != nil {
		t.Fatal(err)
	}
	if _, err := state.ReadLogs(store, cfg.Name, state.LogsOptions{Loop: "a"}); !errors.Is(err, fsx.ErrSymlink) {
		t.Fatalf("expected ReadLogs symlink error, got %v", err)
	}
	if _, err := state.ReadLogs(store, cfg.Name, state.LogsOptions{}); !errors.Is(err, fsx.ErrSymlink) {
		t.Fatalf("expected ReadLogs (all) symlink error, got %v", err)
	}
}

func TestEntityAliasParityAndActionIODepthGuard(t *testing.T) {
	t.Parallel()
	ctx := t.Context()
	dir := filepath.Join(t.TempDir(), "brain")
	if _, err := records.InitBrain(ctx, dir, "entbrain", "Entity alias.", "41.0.0"); err != nil {
		t.Fatal(err)
	}
	bfYAML := "version: 27\nname: entbrain\ntimezone: UTC\nsources:\n  crm:\n    description: CRM\nloops: {}\n"
	if err := os.WriteFile(filepath.Join(dir, "bf.yaml"), []byte(bfYAML), 0o600); err != nil {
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
	if _, err := records.Ingest(ctx, store, cfg, []byte(`{"id":"1","title":"Acme","text":"Acme customer","entity":"org:acme","created":"2026-06-01T00:00:00Z"}`), records.IngestOptions{Source: "crm", Mode: "upsert", BuildSig: sig}); err != nil {
		t.Fatal(err)
	}
	note := "---\ntype: concept\nstatus: stable\n---\n\n# Note\n\nSee [Acme](org:acme).\n"
	if _, err := fsx.WriteAtomic(store.Root(), "concepts/link.md", []byte(note), 0o644, false); err != nil {
		t.Fatal(err)
	}
	if _, err := records.BuildNotes(ctx, store, cfg, "41.0.0", false, nil); err != nil {
		t.Fatal(err)
	}
	// Force stale-index scan fallback by removing index cache.
	_ = os.Remove(filepath.Join(dir, ".bf", "cache", "index.sqlite3"))
	qres, err := retrieve.Query(ctx, store, cfg, retrieve.QueryOptions{LinksTo: "org:acme"})
	if err != nil || qres.Total != 1 {
		t.Fatalf("stale-index query --links-to entity alias failed: total=%d err=%v", qres.Total, err)
	}
	cres, err := health.Check(ctx, store, cfg, health.CheckOptions{Only: []string{"notes", "memories"}})
	if err != nil || !cres.OK {
		t.Fatalf("check failed to recognize memory entity alias: ok=%v err=%v errors=%+v", cres.OK, err, cres.Errors)
	}

	// Build an excessively deep actions/<slug>/inputs/... directory tree and ensure check errors safely.
	deep := filepath.Join(dir, "actions", "job", "inputs")
	for i := range 70 {
		deep = filepath.Join(deep, fmt.Sprintf("d%d", i))
	}
	if err := os.MkdirAll(deep, 0o700); err != nil {
		t.Fatal(err)
	}
	dres, err := health.Check(ctx, store, cfg, health.CheckOptions{Only: []string{"config"}})
	if err != nil {
		t.Fatalf("Check deep tree: %v", err)
	}
	foundDepth := false
	for _, iss := range dres.Errors {
		if iss.Kind == "config" && strings.Contains(iss.Message, "depth exceeds limit") {
			foundDepth = true
			break
		}
	}
	if !foundDepth {
		t.Fatalf("expected depth limit error from auditPrivateDirRecursive, got %+v", dres.Errors)
	}

	// Loose-mode dotfile inside actions/job/inputs must be audited.
	dotEnvPath := filepath.Join(dir, "actions", "job", "inputs", ".env")
	if err := os.WriteFile(dotEnvPath, []byte("SECRET=1\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	dotRes, err := health.Check(ctx, store, cfg, health.CheckOptions{Only: []string{"config"}})
	if err != nil {
		t.Fatalf("Check dotfile: %v", err)
	}
	foundDotWarn := false
	for _, iss := range append(dotRes.Errors, dotRes.Warnings...) {
		if strings.Contains(iss.Ref, "actions/job/inputs/.env") {
			foundDotWarn = true
			break
		}
	}
	if !foundDotWarn {
		t.Fatalf("expected check to audit actions/job/inputs/.env, errors=%+v warnings=%+v", dotRes.Errors, dotRes.Warnings)
	}

	// Symlinked actions/ and schemas/ must fail closed in bf check.
	symDir := filepath.Join(t.TempDir(), "symbrain")
	if _, err := records.InitBrain(ctx, symDir, "symbrain", "Symlink check.", "41.0.0"); err != nil {
		t.Fatal(err)
	}
	extDir := t.TempDir()
	_ = os.RemoveAll(filepath.Join(symDir, "actions"))
	_ = os.RemoveAll(filepath.Join(symDir, "schemas"))
	if err := os.Symlink(extDir, filepath.Join(symDir, "actions")); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(extDir, filepath.Join(symDir, "schemas")); err != nil {
		t.Fatal(err)
	}
	symStore, err := fsx.OpenStore(symDir)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = symStore.Close() }()
	symCfg, err := config.Load(symStore)
	if err != nil {
		t.Fatal(err)
	}
	symRes, err := health.Check(ctx, symStore, symCfg, health.CheckOptions{Only: []string{"config"}})
	if err != nil {
		t.Fatalf("Check symlinked dirs: %v", err)
	}
	var sawActions, sawSchemas bool
	for _, iss := range symRes.Errors {
		if iss.Ref == "actions" {
			sawActions = true
		}
		if iss.Ref == "schemas" {
			sawSchemas = true
		}
	}
	if !sawActions || !sawSchemas {
		t.Fatalf("expected symlink errors for both actions and schemas, got %+v", symRes.Errors)
	}
}

func TestAuditActionIOReportsNonNotExistLstatError(t *testing.T) {
	t.Parallel()
	if os.Geteuid() == 0 {
		t.Skip("root bypasses mode 0400 directory traversal checks")
	}
	ctx := t.Context()
	dir := filepath.Join(t.TempDir(), "brain")
	if _, err := records.InitBrain(ctx, dir, "lstatcheck", "Lstat error propagation.", "41.0.0"); err != nil {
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

	sub1 := filepath.Join(dir, "actions", "demo", "sub")
	sub2 := filepath.Join(dir, "actions", "demo", "inputs", "sub")
	for _, sub := range []string{sub1, sub2} {
		if err := os.MkdirAll(sub, 0o700); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(sub, "file.txt"), []byte("x"), 0o600); err != nil {
			t.Fatal(err)
		}
		if err := os.Chmod(sub, 0o400); err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { _ = os.Chmod(sub, 0o700) })
	}

	res, err := health.Check(ctx, store, cfg, health.CheckOptions{Only: []string{"config"}})
	if err != nil {
		t.Fatalf("Check: %v", err)
	}
	var sawSub1, sawSub2 bool
	for _, iss := range res.Errors {
		if iss.Kind == "config" && strings.Contains(iss.Message, "actions/demo/sub/file.txt") && strings.Contains(iss.Message, "permission denied") {
			sawSub1 = true
		}
		if iss.Kind == "config" && strings.Contains(iss.Message, "actions/demo/inputs/sub/file.txt") && strings.Contains(iss.Message, "permission denied") {
			sawSub2 = true
		}
	}
	if !sawSub1 || !sawSub2 {
		t.Fatalf("expected EACCES config errors for both children, got %+v", res.Errors)
	}
}
