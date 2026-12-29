package main

import (
	"bytes"
	"context"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"syscall"
	"testing"
	"time"
)

func TestEffectiveVersionFallback(t *testing.T) {
	t.Parallel()
	if got := effectiveVersionFrom("v45.0.0"); got != "45.0.0" {
		t.Fatalf("effectiveVersionFrom(v45.0.0) = %q, want 45.0.0", got)
	}
	if got := effectiveVersionFrom(""); got == "" {
		t.Fatal("expected non-empty fallback version")
	}
}

func TestBinaryEPIPEAndSignalExitCodes(t *testing.T) {
	t.Parallel()
	bin := filepath.Join(t.TempDir(), "bf")
	build := exec.CommandContext(t.Context(), "go", "build", "-ldflags=-X main.version=45.0.0", "-o", bin, ".")
	if out, err := build.CombinedOutput(); err != nil {
		t.Fatalf("build bf: %v\n%s", err, out)
	}

	// Verify --version and exit 2 on unknown command.
	verOut, err := exec.CommandContext(t.Context(), bin, "--version").CombinedOutput()
	if err != nil || strings.TrimSpace(string(verOut)) != "bf 45.0.0" {
		t.Fatalf("--version = %q err=%v", string(verOut), err)
	}
	badCmd := exec.CommandContext(t.Context(), bin, "no-such-command")
	if err := badCmd.Run(); err == nil {
		t.Fatal("expected usage error for unknown command")
	} else if ee, ok := errors.AsType[*exec.ExitError](err); !ok || ee.ExitCode() != 2 {
		t.Fatalf("unknown command exit = %v, want 2", err)
	}

	// Verify closed stdout pipe (EPIPE) exits 0 silently.
	rPipe, wPipe, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	_ = rPipe.Close()
	defer func() { _ = wPipe.Close() }()

	var stderr bytes.Buffer
	epipeCmd := exec.CommandContext(t.Context(), bin, "schema", "bf")
	epipeCmd.Stdout = wPipe
	epipeCmd.Stderr = &stderr
	if err := epipeCmd.Run(); err != nil {
		t.Fatalf("EPIPE expected exit 0, got err=%v stderr=%q", err, stderr.String())
	}
	if stderr.Len() != 0 {
		t.Fatalf("EPIPE expected silent stderr, got %q", stderr.String())
	}

	// Verify headless bf watch --jsonl exits 0 cleanly when piped to a closed consumer.
	brainDir := filepath.Join(t.TempDir(), "brain")
	if out, err := exec.CommandContext(t.Context(), bin, "init", brainDir, "--name", "epipebrain").CombinedOutput(); err != nil {
		t.Fatalf("init brain: %v\n%s", err, out)
	}
	ctx, cancel := context.WithTimeout(t.Context(), 10*time.Second)
	defer cancel()
	rWatch, wWatch, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	_ = rWatch.Close()
	defer func() { _ = wWatch.Close() }()

	var watchErr bytes.Buffer
	watchCmd := exec.CommandContext(ctx, bin, "watch", "--jsonl", "--brain", brainDir)
	watchCmd.Stdout = wWatch
	watchCmd.Stderr = &watchErr
	if err := watchCmd.Run(); err != nil {
		t.Fatalf("watch --jsonl EPIPE expected exit 0, got err=%v stderr=%q", err, watchErr.String())
	}
	if watchErr.Len() != 0 {
		t.Fatalf("watch --jsonl EPIPE expected silent stderr, got %q", watchErr.String())
	}

	// Verify SIGINT exits 130 cleanly.
	rSig, wSig, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = rSig.Close() }()
	sigCmd := exec.CommandContext(ctx, bin, "watch", "--jsonl", "--brain", brainDir)
	sigCmd.Stdout = wSig
	if err := sigCmd.Start(); err != nil {
		_ = wSig.Close()
		t.Fatal(err)
	}
	_ = wSig.Close()
	// Wait for the initial snapshot byte before interrupting.
	oneByte := make([]byte, 1)
	if _, err := rSig.Read(oneByte); err != nil {
		_ = sigCmd.Process.Kill()
		t.Fatalf("wait for watch startup snapshot: %v", err)
	}
	if err := sigCmd.Process.Signal(syscall.SIGINT); err != nil {
		t.Fatal(err)
	}
	waitErr := sigCmd.Wait()
	if ee, ok := errors.AsType[*exec.ExitError](waitErr); !ok || ee.ExitCode() != 130 {
		t.Fatalf("SIGINT exit = %v, want 130", waitErr)
	}
}
