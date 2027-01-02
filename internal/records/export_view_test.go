package records_test

import (
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/fmind/brain-framework/internal/config"
	"github.com/fmind/brain-framework/internal/fsx"
	"github.com/fmind/brain-framework/internal/records"
)

func TestExportViewSourceFiltersAndInvalidation(t *testing.T) {
	t.Parallel()
	ctx := t.Context()
	srcDir := t.TempDir()
	destDir := filepath.Join(t.TempDir(), "exported")

	write := func(rel, body string) {
		t.Helper()
		full := filepath.Join(srcDir, rel)
		if err := os.MkdirAll(filepath.Dir(full), 0o700); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(full, []byte(body), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	write("bf.yaml", `version: "0.45"
name: sfbrain
timezone: UTC
sources:
  cal:
    description: Calendar events
    search: exclude
views:
  family:
    description: Shared family events
    sources: [cal]
    export:
      source_filters:
        cal:
          attributes.calendar:
            in: [family, kids]
loops: {}
`)
	write("memories/cal.jsonl",
		`{"id":"e1","ref":"cal:e1","source":"cal","kind":"memory","title":"Family dinner","created":"2026-12-01T10:00:00Z","updated":"2026-12-01T10:00:00Z","text":"Shared","attributes":{"calendar":"family"}}`+"\n"+
			`{"id":"e2","ref":"cal:e2","source":"cal","kind":"memory","title":"Private appt","created":"2026-12-01T11:00:00Z","updated":"2026-12-01T11:00:00Z","text":"Secret","attributes":{"calendar":"private"}}`+"\n"+
			`{"id":"e3","ref":"cal:e3","source":"cal","kind":"memory","title":"School play","created":"2026-12-01T12:00:00Z","updated":"2026-12-01T12:00:00Z","text":"Kids","attributes":{"calendar":"kids"}}`+"\n",
	)

	store, err := fsx.OpenStore(srcDir)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = store.Close() }()
	cfg, err := config.Load(store)
	if err != nil {
		t.Fatal(err)
	}

	res, err := records.ExportView(ctx, store, cfg, "43.0.0", records.ExportViewOptions{ViewName: "family", Dest: destDir})
	if err != nil {
		t.Fatalf("ExportView: %v", err)
	}
	if res.Reused || res.Sources != 1 {
		t.Fatalf("unexpected export result: %+v", res)
	}
	memRaw, err := os.ReadFile(filepath.Join(destDir, "memories/cal.jsonl"))
	if err != nil {
		t.Fatal(err)
	}
	mem := string(memRaw)
	if !strings.Contains(mem, "Family dinner") || !strings.Contains(mem, "School play") || strings.Contains(mem, "Private appt") {
		t.Fatalf("unexpected filtered calendar export: %q", mem)
	}
	expYAML, err := os.ReadFile(filepath.Join(destDir, "bf.yaml"))
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(expYAML), "source_filters") {
		t.Fatalf("exported bf.yaml must omit source_filters: %s", expYAML)
	}

	// Same filter reuses export.
	reused, err := records.ExportView(ctx, store, cfg, "43.0.0", records.ExportViewOptions{ViewName: "family", Dest: destDir})
	if err != nil || !reused.Reused {
		t.Fatalf("expected reused export, got %+v err=%v", reused, err)
	}

	// Changing source_filters invalidates cache fingerprint.
	write("bf.yaml", strings.ReplaceAll(`version: "0.45"
name: sfbrain
timezone: UTC
sources:
  cal:
    description: Calendar events
    search: exclude
views:
  family:
    description: Shared family events
    sources: [cal]
    export:
      source_filters:
        cal:
          attributes.calendar:
            in: [family]
loops: {}
`, "\r\n", "\n"))
	cfg2, err := config.Load(store)
	if err != nil {
		t.Fatal(err)
	}
	rebuilt, err := records.ExportView(ctx, store, cfg2, "43.0.0", records.ExportViewOptions{ViewName: "family", Dest: destDir})
	if err != nil || rebuilt.Reused {
		t.Fatalf("expected rebuild after source_filters edit, got %+v err=%v", rebuilt, err)
	}
	memRaw2, err := os.ReadFile(filepath.Join(destDir, "memories/cal.jsonl"))
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(memRaw2), "Family dinner") || strings.Contains(string(memRaw2), "School play") {
		t.Fatalf("unexpected re-filtered calendar export: %q", memRaw2)
	}

	// Empty string vs null in source_filters must invalidate export fingerprint.
	write("bf.yaml", "version: \"0.45\"\nname: sfbrain\ntimezone: UTC\nsources:\n  cal:\n    description: cal\n    search: exclude\nviews:\n  family:\n    sources: [cal]\n    export:\n      source_filters:\n        cal:\n          attributes.tag: \"\"\nloops: {}\n")
	cfgEmpty, err := config.Load(store)
	if err != nil {
		t.Fatal(err)
	}
	if r, err := records.ExportView(ctx, store, cfgEmpty, "0.45.0", records.ExportViewOptions{ViewName: "family", Dest: destDir}); err != nil || r.Reused {
		t.Fatalf("expected rebuild for empty string filter, got %+v err=%v", r, err)
	}
	write("bf.yaml", "version: \"0.45\"\nname: sfbrain\ntimezone: UTC\nsources:\n  cal:\n    description: cal\n    search: exclude\nviews:\n  family:\n    sources: [cal]\n    export:\n      source_filters:\n        cal:\n          attributes.tag: null\nloops: {}\n")
	cfgNull, err := config.Load(store)
	if err != nil {
		t.Fatal(err)
	}
	if r, err := records.ExportView(ctx, store, cfgNull, "0.45.0", records.ExportViewOptions{ViewName: "family", Dest: destDir}); err != nil || r.Reused {
		t.Fatalf("expected rebuild for null vs empty-string filter, got %+v err=%v", r, err)
	}
	// Changing cfg.Brains must invalidate export fingerprint.
	write("bf.yaml", "version: \"0.45\"\nname: sfbrain\ntimezone: UTC\nbrains:\n  other: ../other\nsources:\n  cal:\n    description: cal\n    search: exclude\nviews:\n  family:\n    sources: [cal]\n    export:\n      source_filters:\n        cal:\n          attributes.tag: null\nloops: {}\n")
	cfgBrain, err := config.Load(store)
	if err != nil {
		t.Fatal(err)
	}
	if r, err := records.ExportView(ctx, store, cfgBrain, "43.0.0", records.ExportViewOptions{ViewName: "family", Dest: destDir}); err != nil || r.Reused {
		t.Fatalf("expected rebuild after brains change, got %+v err=%v", r, err)
	}
}

func TestExportViewScrubsMemoryLinksMultilineNoteLinksAndSkipLock(t *testing.T) {
	t.Parallel()
	ctx := t.Context()
	srcDir := t.TempDir()
	destDir := filepath.Join(t.TempDir(), "exported")

	write := func(rel, body string) {
		t.Helper()
		full := filepath.Join(srcDir, rel)
		if err := os.MkdirAll(filepath.Dir(full), 0o700); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(full, []byte(body), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	write("bf.yaml", `version: "0.45"
name: scrubbrain
timezone: UTC
sources:
  cal:
    description: Calendar events
  secret:
    description: Private events
views:
  pub:
    description: Public export
    notes: [concepts/pub.md]
    sources: [cal]
    export:
      source_filters:
        cal:
          attributes.calendar:
            in: [public]
loops: {}
`)
	write("concepts/pub.md", `---
type: concept
status: stable
created: 2026-12-01
updated: 2026-12-01
description: Public note.
---

# Public

See [multi
line](private.md), [filtered](cal:priv), [kept](cal:ok), and [q][qref].

> [qref]: private.md
`)
	write("concepts/private.md", "---\ntype: concept\nstatus: stable\ncreated: 2026-12-01\nupdated: 2026-12-01\ndescription: Private.\n---\n\n# Private\n")
	write("memories/cal.jsonl",
		`{"id":"ok","ref":"cal:ok","source":"cal","kind":"memory","title":"Public event","created":"2026-12-01T10:00:00Z","updated":"2026-12-01T10:00:00Z","text":"Open","attributes":{"calendar":"public"},"superseded_by":"concepts/private.md","links":[{"to":"concepts/pub.md","kind":"note"},{"to":"concepts/private.md","kind":"note"},{"to":"cal:priv","kind":"record"},{"to":"secret:s1","kind":"record"},{"to":"https://example.com","kind":"url"}]}`+"\n"+
			`{"id":"priv","ref":"cal:priv","source":"cal","kind":"memory","title":"Private event","created":"2026-12-01T11:00:00Z","updated":"2026-12-01T11:00:00Z","text":"Hidden","attributes":{"calendar":"private"}}`+"\n",
	)

	store, err := fsx.OpenStore(srcDir)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = store.Close() }()
	cfg, err := config.Load(store)
	if err != nil {
		t.Fatal(err)
	}

	// SkipLock must not create .bf/locks in the source brain.
	if _, err := records.ExportView(ctx, store, cfg, "0.45.0", records.ExportViewOptions{
		ViewName: "pub",
		Dest:     destDir,
		SkipLock: true,
	}); err != nil {
		t.Fatalf("ExportView: %v", err)
	}
	if _, err := os.Lstat(filepath.Join(srcDir, ".bf", "locks")); !os.IsNotExist(err) {
		t.Fatalf("SkipLock created .bf/locks in source brain: err=%v", err)
	}

	noteRaw, err := os.ReadFile(filepath.Join(destDir, "concepts/pub.md"))
	if err != nil {
		t.Fatal(err)
	}
	noteText := string(noteRaw)
	for _, bad := range []string{"private.md", "cal:priv", "[qref]:"} {
		if strings.Contains(noteText, bad) {
			t.Fatalf("exported note leaked %q:\n%s", bad, noteText)
		}
	}
	if !strings.Contains(noteText, "[kept](cal:ok)") {
		t.Fatalf("exported note dropped allowed link:\n%s", noteText)
	}

	memRaw, err := os.ReadFile(filepath.Join(destDir, "memories/cal.jsonl"))
	if err != nil {
		t.Fatal(err)
	}
	memText := string(memRaw)
	for _, bad := range []string{"concepts/private.md", "cal:priv", "secret:s1", "superseded_by"} {
		if strings.Contains(memText, bad) {
			t.Fatalf("exported memory JSONL leaked %q:\n%s", bad, memText)
		}
	}
	for _, want := range []string{"concepts/pub.md", "https://example.com"} {
		if !strings.Contains(memText, want) {
			t.Fatalf("exported memory JSONL dropped allowed link %q:\n%s", want, memText)
		}
	}
}
