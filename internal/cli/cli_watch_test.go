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

	"github.com/fmind/brain-framework/v41/internal/model"
	"github.com/fmind/brain-framework/v41/internal/records"
	"github.com/fmind/brain-framework/v41/internal/retrieve"
)

func TestResolveWatchModeAndExitCodeError(t *testing.T) {
	t.Parallel()
	if got, err := resolveWatchMode(false, false, false, true); err != nil || got != "ansi" {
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
	if _, err := records.InitBrain(context.Background(), dir, "stattest", "Status test", "41.0.0"); err != nil {
		t.Fatal(err)
	}
	var out, errBuf bytes.Buffer
	env := &runtimeEnv{version: "41.0.0", stdout: &out, stderr: &errBuf}
	ctx, cancel := context.WithCancel(context.Background())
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
	if _, err := records.InitBrain(context.Background(), dir, "watchcmd", "Watch cmd", "41.0.0"); err != nil {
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
		ctx, cancel := context.WithTimeout(context.Background(), 150*time.Millisecond)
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
	var out, errBuf bytes.Buffer
	env := &runtimeEnv{version: "41.0.0", stdout: &out, stderr: &errBuf}
	ctx, cancel := context.WithTimeout(context.Background(), 150*time.Millisecond)
	defer cancel()
	app := &urfave.Command{
		Flags: []urfave.Flag{
			&urfave.StringFlag{Name: "brain"},
			&urfave.StringFlag{Name: "color"},
			&urfave.BoolFlag{Name: "no-color"},
		},
		Action: func(cctx context.Context, cmd *urfave.Command) error {
			store, cfg, _, err := openBrain(cmd)
			if err != nil {
				return err
			}
			defer func() { _ = store.Close() }()
			return env.runWatchANSI(cctx, cmd, store, cfg)
		},
	}
	if err := app.Run(ctx, []string{"bf", "--brain", dir, "--no-color"}); err != nil {
		t.Fatalf("runWatchANSI: %v", err)
	}
	if !strings.Contains(out.String(), "bf watch") || !strings.Contains(out.String(), "watchcmd") {
		t.Fatalf("runWatchANSI unexpected output: %q", out.String())
	}
}
