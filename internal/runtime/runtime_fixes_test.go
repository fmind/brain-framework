package runtime_test

import (
	"context"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/fmind/brain-framework/v41/internal/config"
	"github.com/fmind/brain-framework/v41/internal/fsx"
	"github.com/fmind/brain-framework/v41/internal/runtime"
	"github.com/fmind/brain-framework/v41/internal/state"
)

func TestFreshEventLoopDoesNotStarveAndBusyFailsClosed(t *testing.T) {
	t.Parallel()
	dir := t.TempDir()
	outPath := filepath.Join(dir, "args.txt")
	script := filepath.Join(dir, "sensors/ev.sh")
	if err := os.MkdirAll(filepath.Dir(script), 0o700); err != nil {
		t.Fatal(err)
	}
	body := "#!/bin/sh\nprintf '%s' \"$*\" > \"" + outPath + "\"\n"
	if err := os.WriteFile(script, []byte(body), 0o700); err != nil {
		t.Fatal(err)
	}
	bfYAML := "version: 24\nname: evtest\ntimezone: UTC\nloops:\n  ev:\n    enabled: true\n    run: [\"" + script + "\"]\n    when:\n      - event:\n          kind: item.added\n"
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
	bus := state.NewEventBus(store)
	if _, _, err := bus.EmitBatch("feed", []state.EventEntry{{Kind: "item.added", Data: map[string]any{"id": "1"}}}, state.EmitOptions{}); err != nil {
		t.Fatal(err)
	}
	// Never-run loop (no .bf/state/loops/ev.json) must process pre-existing event under --due.
	res, err := runtime.RunLoops(context.Background(), store, cfg, runtime.RunOptions{Due: true, Version: "41.0.0"})
	if err != nil || !res.OK || res.Ran != 1 {
		t.Fatalf("expected fresh event loop to run once: res=%+v err=%v", res, err)
	}
	// ExtraArgs must NOT undergo {{brain}} expansion.
	res2, err := runtime.RunLoops(context.Background(), store, cfg, runtime.RunOptions{
		Loops:     []string{"ev"},
		ExtraArgs: []string{"literal-{{brain}}"},
		Version:   "41.0.0",
	})
	if err != nil || !res2.OK {
		t.Fatalf("extra args run failed: %+v err=%v", res2, err)
	}
	got, _ := os.ReadFile(outPath)
	if string(got) != "literal-{{brain}}" {
		t.Fatalf("ExtraArgs expanded unexpectedly: %q", string(got))
	}
	// Busy loop lock must fail closed (OK: false, Status: "busy").
	lk, err := fsx.AcquireLock(store.Root(), state.LoopLockRel("ev"), time.Second)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = lk.Release() }()
	busyRes := runtime.ExecuteLoop(context.Background(), store, cfg, cfg.Loops["ev"], runtime.ExecOptions{Trigger: "manual", Version: "41.0.0"})
	if busyRes.OK || busyRes.Status != "busy" || !strings.Contains(busyRes.Error, "already running") {
		t.Fatalf("expected fail-closed busy result, got %+v", busyRes)
	}
}
