package records_test

import (
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/fmind/brain-framework/v44/internal/config"
	"github.com/fmind/brain-framework/v44/internal/fsx"
	"github.com/fmind/brain-framework/v44/internal/records"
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
	write("bf.yaml", `version: 26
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
	write("bf.yaml", strings.ReplaceAll(`version: 26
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
	write("bf.yaml", "version: 26\nname: sfbrain\ntimezone: UTC\nsources:\n  cal:\n    description: cal\n    search: exclude\nviews:\n  family:\n    sources: [cal]\n    source_filters:\n      cal:\n        attributes.tag: \"\"\nloops: {}\n")
	cfgEmpty, err := config.Load(store)
	if err != nil {
		t.Fatal(err)
	}
	if r, err := records.ExportView(ctx, store, cfgEmpty, "43.0.0", records.ExportViewOptions{ViewName: "family", Dest: destDir}); err != nil || r.Reused {
		t.Fatalf("expected rebuild for empty string filter, got %+v err=%v", r, err)
	}
	write("bf.yaml", "version: 26\nname: sfbrain\ntimezone: UTC\nsources:\n  cal:\n    description: cal\n    search: exclude\nviews:\n  family:\n    sources: [cal]\n    source_filters:\n      cal:\n        attributes.tag: null\nloops: {}\n")
	cfgNull, err := config.Load(store)
	if err != nil {
		t.Fatal(err)
	}
	if r, err := records.ExportView(ctx, store, cfgNull, "43.0.0", records.ExportViewOptions{ViewName: "family", Dest: destDir}); err != nil || r.Reused {
		t.Fatalf("expected rebuild for null vs empty-string filter, got %+v err=%v", r, err)
	}
	// Changing cfg.Brains must invalidate export fingerprint.
	write("bf.yaml", "version: 26\nname: sfbrain\ntimezone: UTC\nbrains:\n  other: ../other\nsources:\n  cal:\n    description: cal\n    search: exclude\nviews:\n  family:\n    sources: [cal]\n    source_filters:\n      cal:\n        attributes.tag: null\nloops: {}\n")
	cfgBrain, err := config.Load(store)
	if err != nil {
		t.Fatal(err)
	}
	if r, err := records.ExportView(ctx, store, cfgBrain, "43.0.0", records.ExportViewOptions{ViewName: "family", Dest: destDir}); err != nil || r.Reused {
		t.Fatalf("expected rebuild after brains change, got %+v err=%v", r, err)
	}
}
