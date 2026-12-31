package runtime

import (
	"io"
	"os"
	"path/filepath"
	"syscall"
	"testing"
	"time"

	"github.com/fmind/brain-framework/v45/internal/config"
	"github.com/fmind/brain-framework/v45/internal/fsx"
	"github.com/fmind/brain-framework/v45/internal/records"
	"github.com/fmind/brain-framework/v45/internal/state"
)

func TestRunSubprocessTimeoutAndDaemonStopWithClosedPipes(t *testing.T) {
	t.Parallel()
	ctx := t.Context()
	dir := filepath.Join(t.TempDir(), "brain")
	if _, err := records.InitBrain(ctx, dir, "hangbrain", "Hang regression.", "41.0.0"); err != nil {
		t.Fatal(err)
	}
	store, err := fsx.OpenStore(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = store.Close() }()

	// Script ignores SIGTERM, closes stdout/stderr immediately, optionally signals a ready FIFO, and sleeps.
	script := "#!/bin/sh\ntrap '' TERM\nexec >/dev/null 2>&1\nif [ -n \"${1:-}\" ]; then printf ok > \"$1\"; fi\nsleep 30\n"
	scriptPath := filepath.Join(dir, "sensors", "hang.sh")
	if err := os.MkdirAll(filepath.Dir(scriptPath), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(scriptPath, []byte(script), 0o755); err != nil {
		t.Fatal(err)
	}

	start := time.Now()
	_, stderrTail, exitCode, err := runSubprocess(ctx, dir, scriptPath, []string{scriptPath}, os.Environ(), nil, 150*time.Millisecond, store, "hang", "r1", nil)
	if err == nil {
		t.Fatalf("expected timeout error from runSubprocess (exit=%d stderr=%q)", exitCode, stderrTail)
	}
	if elapsed := time.Since(start); elapsed > 5*time.Second {
		t.Fatalf("runSubprocess hung past grace window: %v", elapsed)
	}

	readyFIFO := filepath.Join(dir, "ready.fifo")
	if err := syscall.Mkfifo(readyFIFO, 0o600); err != nil {
		t.Fatal(err)
	}
	fifo, err := os.OpenFile(readyFIFO, os.O_RDWR, 0)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = fifo.Close() }()

	cfg := &config.Config{
		Version:  24,
		Name:     "hangbrain",
		Timezone: "UTC",
		Pools:    map[string]int{"default": 2},
		Loops: map[string]config.LoopSpec{
			"hangd": {
				Name:    "hangd",
				Enabled: true,
				Mode:    "daemon",
				Run:     []string{scriptPath, readyFIFO},
				Pool:    "default",
			},
		},
	}
	sup := NewDaemonSupervisor(store, state.NewEventBus(store), nil)
	sup.Reconcile(ctx, cfg, time.Now().UTC())
	readDone := make(chan error, 1)
	go func() {
		var ready [2]byte
		_, rerr := io.ReadFull(fifo, ready[:])
		readDone <- rerr
	}()
	waitTimer := time.NewTimer(3 * time.Second)
	defer waitTimer.Stop()
	select {
	case rerr := <-readDone:
		if rerr != nil {
			sup.StopAll()
			t.Fatalf("daemon never signaled ready after closing pipes: %v", rerr)
		}
	case <-waitTimer.C:
		_ = fifo.Close()
		sup.StopAll()
		t.Fatal("daemon never signaled ready after closing pipes: timed out waiting for fifo")
	}

	stopStart := time.Now()
	sup.StopAll()
	if elapsed := time.Since(stopStart); elapsed > 5*time.Second {
		t.Fatalf("DaemonSupervisor.StopAll hung past grace window: %v", elapsed)
	}
}

func TestRecordExecStoppedReportsNotOK(t *testing.T) {
	t.Parallel()
	ctx := t.Context()
	dir := filepath.Join(t.TempDir(), "brain")
	if _, err := records.InitBrain(ctx, dir, "stopbrain", "Stop regression.", "41.0.0"); err != nil {
		t.Fatal(err)
	}
	store, err := fsx.OpenStore(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = store.Close() }()

	res := recordExecStopped(store, config.LoopSpec{Name: "demo"}, ExecOptions{Trigger: "manual"}, "run-1", 10, 130, nil)
	if res.OK || res.Status != "stopped" || res.ExitCode != 130 {
		t.Fatalf("unexpected stopped ExecResult: %+v", res)
	}
}
