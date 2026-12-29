package main

import (
	"bytes"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
)

func TestCollectCovDirs(t *testing.T) {
	t.Parallel()

	root := t.TempDir()
	dirs, err := collectCovDirs(root)
	if err != nil || len(dirs) != 0 {
		t.Fatalf("collectCovDirs(empty) = (%v, %v), want empty", dirs, err)
	}

	subA := filepath.Join(root, "run-a")
	subB := filepath.Join(root, "nested", "main-b")
	for _, dir := range []string{subA, subB} {
		if err := os.MkdirAll(dir, 0o750); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(dir, "covmeta.1"), []byte("x"), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.MkdirAll(filepath.Join(root, "empty-dir"), 0o750); err != nil {
		t.Fatal(err)
	}

	got, err := collectCovDirs(root)
	want := []string{subB, subA}
	slices.Sort(want)
	if err != nil || !slices.Equal(got, want) {
		t.Fatalf("collectCovDirs() = (%v, %v), want (%v, nil)", got, err, want)
	}
	if _, err := collectCovDirs(filepath.Join(root, "missing")); err == nil {
		t.Fatal("collectCovDirs(missing) expected error")
	}
}

func TestParseCovdataOutputs(t *testing.T) {
	t.Parallel()

	pctRaw := "github.com/fmind/brain-framework/v45/cmd/bf\tcoverage: 72.7% of statements\n\ngithub.com/fmind/brain-framework/v45/internal/cli\tcoverage: 91.5% of statements\n"
	pkgs, err := parseCovdataPercent(pctRaw)
	if err != nil || len(pkgs) != 2 || pkgs[0].percent != 72.7 || pkgs[1].percent != 91.5 {
		t.Fatalf("parseCovdataPercent() = (%+v, %v)", pkgs, err)
	}
	for _, bad := range []string{"", "   \n", "not a valid line\n"} {
		if _, err := parseCovdataPercent(bad); err == nil {
			t.Errorf("parseCovdataPercent(%q) expected error", bad)
		}
	}

	funcRaw := "pkg/a.go:1:\tfoo\t100.0%\ntotal\t(statements)\t91.0%\n"
	total, err := parseCovdataTotal(funcRaw)
	if err != nil || total != 91.0 {
		t.Fatalf("parseCovdataTotal() = (%v, %v), want (91.0, nil)", total, err)
	}
	for _, bad := range []string{"", "   \n", "invalid total\n"} {
		if _, err := parseCovdataTotal(bad); err == nil {
			t.Errorf("parseCovdataTotal(%q) expected error", bad)
		}
	}
}

func TestCheckFloors(t *testing.T) {
	t.Parallel()

	const modPrefix = "github.com/fmind/brain-framework/v45/"
	prod := []string{
		modPrefix + "cmd/bf",
		modPrefix + "internal/cli",
	}

	t.Run("passes when all floors met", func(t *testing.T) {
		t.Parallel()
		var out, errBuf bytes.Buffer
		pkgs := []packageCoverage{
			{pkg: prod[0], percent: 72.7},
			{pkg: prod[1], percent: 91.5},
		}
		if err := checkFloors(modPrefix, prod, pkgs, 85.0, &out, &errBuf); err != nil {
			t.Fatalf("unexpected error: %v", err)
		}
		if !strings.Contains(out.String(), "Coverage: 85.0% total") || !strings.Contains(out.String(), "lowest: cmd/bf 72.7%") || errBuf.Len() != 0 {
			t.Fatalf("out=%q err=%q", out.String(), errBuf.String())
		}
	})

	t.Run("fails on missing package", func(t *testing.T) {
		t.Parallel()
		var out, errBuf bytes.Buffer
		pkgs := []packageCoverage{{pkg: prod[0], percent: 90.0}}
		if err := checkFloors(modPrefix, prod, pkgs, 90.0, &out, &errBuf); err == nil {
			t.Fatal("expected coverage gate failure")
		}
		if !strings.Contains(errBuf.String(), "missing for package: internal/cli") {
			t.Fatalf("stderr = %q, want missing internal/cli", errBuf.String())
		}
	})

	t.Run("fails below package and total floors", func(t *testing.T) {
		t.Parallel()
		var out, errBuf bytes.Buffer
		pkgs := []packageCoverage{
			{pkg: prod[0], percent: 65.0},
			{pkg: prod[1], percent: 75.0},
		}
		if err := checkFloors(modPrefix, prod, pkgs, 70.0, &out, &errBuf); err == nil {
			t.Fatal("expected coverage gate failure")
		}
		for _, want := range []string{"below floor: cmd/bf is 65.0%", "below floor: total is 70.0%"} {
			if !strings.Contains(errBuf.String(), want) {
				t.Errorf("stderr missing %q: %s", want, errBuf.String())
			}
		}
	})

	t.Run("fails on empty package list", func(t *testing.T) {
		t.Parallel()
		var out, errBuf bytes.Buffer
		if err := checkFloors(modPrefix, prod, nil, 0, &out, &errBuf); err == nil {
			t.Fatal("expected error for empty package list")
		}
	})
}
