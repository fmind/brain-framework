package cli

import (
	"bytes"
	"context"
	"errors"
	"path/filepath"
	"strings"
	"testing"
	"time"

	urfave "github.com/urfave/cli/v3"

	"github.com/fmind/brain-framework/v41/internal/fsx"
	"github.com/fmind/brain-framework/v41/internal/model"
	"github.com/fmind/brain-framework/v41/internal/records"
	"github.com/fmind/brain-framework/v41/internal/retrieve"
	"github.com/fmind/brain-framework/v41/internal/runtime"
)

func TestResolveWatchModeAndExitCodeError(t *testing.T) {
	t.Parallel()
	if got, err := resolveWatchMode(false, false, false, true); err != nil || got != "tui" {
		t.Fatalf("tty default = %q err=%v", got, err)
	}
	if got, err := resolveWatchMode(false, false, false, false); err != nil || got != "text" {
		t.Fatalf("piped default = %q err=%v", got, err)
	}
	if got, err := resolveWatchMode(false, false, true, true); err != nil || got != "text" {
		t.Fatalf("--no-tui = %q err=%v", got, err)
	}
	if got, err := resolveWatchMode(false, true, false, true); err != nil || got != "jsonl" {
		t.Fatalf("--jsonl = %q err=%v", got, err)
	}
	if _, err := resolveWatchMode(true, false, false, false); err == nil {
		t.Fatal("expected error when --json passed to watch")
	}

	inner := errors.New("boom")
	ece := exitCodeError{code: model.ExitFail, err: inner}
	if ece.Error() != "boom" || !errors.Is(ece.Unwrap(), inner) {
		t.Fatalf("exitCodeError with err mismatch: %v", ece)
	}
	eceNoErr := exitCodeError{code: model.ExitFail}
	if eceNoErr.Error() != "exit 1" || eceNoErr.Unwrap() != nil {
		t.Fatalf("exitCodeError empty mismatch: %v", eceNoErr)
	}
}

func TestPollStatusReadOnlyStopsOnContextCancel(t *testing.T) {
	t.Parallel()
	dir := filepath.Join(t.TempDir(), "brain")
	if _, err := records.InitBrain(t.Context(), dir, "stattest", "Status test", "41.0.0"); err != nil {
		t.Fatal(err)
	}
	var out, errBuf bytes.Buffer
	env := &runtimeEnv{version: "41.0.0", stdout: &out, stderr: &errBuf}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	app := &urfave.Command{
		Flags: []urfave.Flag{
			&urfave.StringFlag{Name: "brain"},
			&urfave.BoolFlag{Name: "json"},
			&urfave.StringFlag{Name: "view"},
			&urfave.StringFlag{Name: "color"},
			&urfave.BoolFlag{Name: "no-color"},
		},
		Action: func(cctx context.Context, cmd *urfave.Command) error {
			return env.pollStatusReadOnly(cctx, cmd, retrieve.StatusOptions{Loops: true}, 50*time.Millisecond)
		},
	}
	if err := app.Run(ctx, []string{"bf", "--brain", dir, "--json"}); err != nil {
		t.Fatalf("pollStatusReadOnly: %v", err)
	}
	if !strings.Contains(out.String(), `"brain":"stattest"`) {
		t.Fatalf("expected status JSON output, got %q", out.String())
	}
}

func TestRunWatchCommandTextAndJSONLStopOnCancel(t *testing.T) {
	t.Parallel()
	dir := filepath.Join(t.TempDir(), "brain")
	if _, err := records.InitBrain(t.Context(), dir, "watchcmd", "Watch cmd", "41.0.0"); err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct {
		name  string
		flags []string
		want  string
	}{
		{"text", []string{"--no-tui"}, "watchcmd"},
		{"jsonl", []string{"--jsonl"}, `"brain":"watchcmd"`},
	} {
		var out, errBuf bytes.Buffer
		env := &runtimeEnv{version: "41.0.0", stdout: &out, stderr: &errBuf}
		ctx, cancel := context.WithTimeout(t.Context(), 150*time.Millisecond)
		app := &urfave.Command{
			Flags: []urfave.Flag{
				&urfave.StringFlag{Name: "brain"},
				&urfave.BoolFlag{Name: "json"},
				&urfave.StringFlag{Name: "view"},
				&urfave.BoolFlag{Name: "no-tui"},
				&urfave.BoolFlag{Name: "jsonl"},
			},
			Action: func(cctx context.Context, cmd *urfave.Command) error {
				return env.runWatchCommand(cctx, cmd)
			},
		}
		argv := append([]string{"bf", "--brain", dir}, tc.flags...)
		err := app.Run(ctx, argv)
		cancel()
		if err != nil {
			t.Fatalf("runWatchCommand %s: %v", tc.name, err)
		}
		if !strings.Contains(out.String(), tc.want) {
			t.Fatalf("runWatchCommand %s: got %q want %q", tc.name, out.String(), tc.want)
		}
	}
}

func TestRunWatchTUICleanQuitBusyAndStatusTUI(t *testing.T) {
	t.Parallel()
	dir := filepath.Join(t.TempDir(), "brain")
	if _, err := records.InitBrain(t.Context(), dir, "watchtui", "Watch TUI", "41.0.0"); err != nil {
		t.Fatal(err)
	}
	// Clean start + 'q' quits cleanly and releases watch.lock.
	var out, errBuf bytes.Buffer
	env := &runtimeEnv{
		version: "41.0.0",
		stdin:   strings.NewReader("q"),
		stdout:  &out,
		stderr:  &errBuf,
	}
	app := &urfave.Command{
		Flags: []urfave.Flag{
			&urfave.StringFlag{Name: "brain"},
			&urfave.StringFlag{Name: "color"},
			&urfave.BoolFlag{Name: "no-color"},
		},
		Action: func(cctx context.Context, cmd *urfave.Command) error {
			store, cfg, inside, err := openBrain(cmd)
			if err != nil {
				return err
			}
			defer func() { _ = store.Close() }()
			return env.runWatchTUI(cctx, cmd, store, cfg, inside)
		},
	}
	if err := app.Run(t.Context(), []string{"bf", "--brain", dir, "--no-color"}); err != nil {
		t.Fatalf("runWatchTUI clean quit: %v", err)
	}
	store, err := fsx.OpenStore(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = store.Close() }()
	if held, _ := fsx.IsLockHeld(store.Root(), runtime.WatchLockRel); held {
		t.Fatal("watch.lock still held after runWatchTUI quit")
	}

	// Lock contention fails immediately without launching the TUI.
	lk, err := fsx.AcquireLock(store.Root(), runtime.WatchLockRel, 0)
	if err != nil {
		t.Fatal(err)
	}
	out.Reset()
	busyErr := app.Run(t.Context(), []string{"bf", "--brain", dir, "--no-color"})
	_ = lk.Release()
	if busyErr == nil || !strings.Contains(busyErr.Error(), "already running") {
		t.Fatalf("expected watch_busy error, got %v", busyErr)
	}
	if out.Len() != 0 {
		t.Fatalf("expected empty stdout on watch_busy, got %q", out.String())
	}

	// Read-only status --watch TUI exits cleanly on 'q'.
	out.Reset()
	env.stdin = strings.NewReader("q")
	statusApp := &urfave.Command{
		Flags: []urfave.Flag{
			&urfave.StringFlag{Name: "brain"},
			&urfave.StringFlag{Name: "view"},
			&urfave.StringFlag{Name: "color"},
			&urfave.BoolFlag{Name: "no-color"},
		},
		Action: func(cctx context.Context, cmd *urfave.Command) error {
			return env.runStatusWatchTUI(cctx, cmd, retrieve.StatusOptions{FailedOnly: true}, time.Second)
		},
	}
	if err := statusApp.Run(t.Context(), []string{"bf", "--brain", dir, "--no-color"}); err != nil {
		t.Fatalf("runStatusWatchTUI clean quit: %v", err)
	}
}
