package cli

import (
	"bytes"
	"context"
	"errors"
	"os"
	"path/filepath"
	"slices"
	"testing"
	"time"

	urfave "github.com/urfave/cli/v3"

	"github.com/fmind/brain-framework/v41/internal/model"
	"github.com/fmind/brain-framework/v41/internal/records"
	"github.com/fmind/brain-framework/v41/internal/retrieve"
)

func TestViewFlagAndInvalidStatusReadArgsFailClosed(t *testing.T) {
	t.Parallel()
	dir := filepath.Join(t.TempDir(), "brain")
	if _, err := records.InitBrain(t.Context(), dir, "hardcli", "CLI hardening.", "41.0.0"); err != nil {
		t.Fatal(err)
	}
	bfYAML := "version: 24\nname: hardcli\ntimezone: UTC\nviews:\n  pub:\n    notes:\n      - concepts/welcome.md\nloops: {}\n"
	if err := os.WriteFile(filepath.Join(dir, "bf.yaml"), []byte(bfYAML), 0o600); err != nil {
		t.Fatal(err)
	}

	if got := rewriteBareWatchFlag([]string{"--watch", "--json"}); !slices.Equal(got, []string{"--watch=2", "--json"}) {
		t.Fatalf("rewriteBareWatchFlag bare = %v, want [--watch=2 --json]", got)
	}
	if got := rewriteBareWatchFlag([]string{"--watch", "foo"}); !slices.Equal(got, []string{"--watch", "foo"}) {
		t.Fatalf("rewriteBareWatchFlag invalid = %v, want [--watch foo]", got)
	}
	if got := rewriteBareWatchFlag([]string{"--watch", "-1"}); !slices.Equal(got, []string{"--watch", "-1"}) {
		t.Fatalf("rewriteBareWatchFlag negative = %v, want [--watch -1]", got)
	}

	blocked := [][]string{
		{"--view", "pub", "logs", "--brain", dir},
		{"--view", "pub", "events", "--brain", dir},
		{"--view", "pub", "check", "--brain", dir},
		{"--view", "pub", "run", "--all", "--brain", dir},
		{"--view", "pub", "build", "--brain", dir},
		{"status", "--brain", dir, "--view", "pub", "--group", "core"},
		{"status", "--brain", dir, "--watch", "foo"},
		{"status", "--brain", dir, "--watch", "0"},
		{"status", "--brain", dir, "--watch", "-1"},
		{"status", "--brain", dir, "--watch", "--check"},
		{"status", "--brain", dir, "unexpected-arg"},
		{"read", "concepts/welcome.md", "--brain", dir, "--max-bytes", "-1"},
		{"read", "concepts/welcome.md", "--brain", dir, "--budget", "-1"},
	}
	for _, argv := range blocked {
		var out, errBuf bytes.Buffer
		code := Run(t.Context(), append([]string{"bf"}, argv...), &out, &errBuf, "41.0.0")
		if code != model.ExitUsage {
			t.Errorf("argv=%v: got exit %d (stderr=%q), want %d", argv, code, errBuf.String(), model.ExitUsage)
		}
	}
}

func TestSignalExitCodesOnRunAndPollStatus(t *testing.T) {
	t.Parallel()
	dir := filepath.Join(t.TempDir(), "brain")
	if _, err := records.InitBrain(t.Context(), dir, "sigcli", "Signal exit.", "41.0.0"); err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct {
		name  string
		cause error
		want  int
	}{
		{"sigint", ErrSIGINT, model.ExitSIGINT},
		{"sigterm", ErrSIGTERM, model.ExitSIGTERM},
	} {
		ctx, cancel := context.WithCancelCause(t.Context())
		cancel(tc.cause)
		var out, errBuf bytes.Buffer
		if got := Run(ctx, []string{"bf", "--version"}, &out, &errBuf, "41.0.0"); got != tc.want {
			t.Errorf("Run %s = %d, want %d", tc.name, got, tc.want)
		}

		env := &runtimeEnv{version: "41.0.0", stdout: &out, stderr: &errBuf}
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
		err := app.Run(ctx, []string{"bf", "--brain", dir, "--json"})
		if err == nil {
			t.Errorf("pollStatusReadOnly %s returned nil, want exit %d", tc.name, tc.want)
			continue
		}
		if !mapSignalErrorCode(err, tc.want) {
			t.Errorf("pollStatusReadOnly %s err = %v, want exit %d", tc.name, err, tc.want)
		}
	}
}

func mapSignalErrorCode(err error, want int) bool {
	got, ok := errors.AsType[exitCodeError](err)
	if !ok {
		return false
	}
	return got.code == want
}
