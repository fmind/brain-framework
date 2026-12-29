package cli

import (
	"bytes"
	"context"
	"errors"
	"os"
	"path/filepath"
	"testing"
	"time"

	urfave "github.com/urfave/cli/v3"

	"github.com/fmind/brain-framework/v45/internal/health"
	"github.com/fmind/brain-framework/v45/internal/model"
	"github.com/fmind/brain-framework/v45/internal/records"
)

func TestViewFlagAndInvalidStatusReadArgsFailClosed(t *testing.T) {
	t.Parallel()
	dir := filepath.Join(t.TempDir(), "brain")
	if _, err := records.InitBrain(t.Context(), dir, "hardcli", "CLI hardening.", "45.0.0"); err != nil {
		t.Fatal(err)
	}
	bfYAML := "version: 27\nname: hardcli\ntimezone: UTC\nviews:\n  pub:\n    notes:\n      - concepts/welcome.md\nloops:\n  job:\n    run: [/bin/true]\n"
	if err := os.WriteFile(filepath.Join(dir, "bf.yaml"), []byte(bfYAML), 0o600); err != nil {
		t.Fatal(err)
	}

	blocked := [][]string{
		{"--view", "pub", "logs", "--brain", dir},
		{"--view", "pub", "events", "--brain", dir},
		{"--view", "pub", "check", "--brain", dir},
		{"--view", "pub", "run", "--all", "--brain", dir},
		{"--view", "pub", "build", "--brain", dir},
		{"--view", "pub", "ingest", "items", "--file", filepath.Join(t.TempDir(), "missing.jsonl"), "--brain", dir},
		{"--view", "pub", "export", "pub", filepath.Join(t.TempDir(), "out"), "--brain", dir},
		{"--view", "pub", "track", "seen", "job", "--brain", dir},
		{"track", "seen", "job", "--check", "", "--brain", dir},
		{"track", "seen", "job", "--check", "urn:hit", "--hash", "", "--brain", dir},
		{"track", "seen", "job", "--add", "urn:hit", "--hash", "", "--brain", dir},
		{"track", "seen", "job", "--check", "urn:hit", "--ttl", "", "--brain", dir},
		{"track", "seen", "job", "--add", "", "--brain", dir},
		{"track", "decide", "job", "--check", "", "--brain", dir},
		{"track", "decide", "job", "--action", "", "--brain", dir},
		{"track", "decide", "job", "--action", "ignore", "--key", "", "--brain", dir},
		{"track", "cooldown", "job", "--check", "", "--window", "1h", "--brain", dir},
		{"track", "cooldown", "job", "--check", "k", "--window", "", "--brain", dir},
		{"track", "cooldown", "job", "--set", "", "--brain", dir},
		{"status", "--brain", dir, "--view", "pub", "--group", "core"},
		{"status", "--brain", dir, "--view", "pub", "--every", "2s"},
		{"status", "--brain", dir, "--every", "foo"},
		{"status", "--brain", dir, "--every", "0s"},
		{"status", "--brain", dir, "--every", "2"},
		{"status", "--brain", dir, "--check"},
		{"status", "--brain", dir, "--watch", "2"},
		{"status", "--brain", dir, "unexpected-arg"},
		{"eval", "--file", "evals/cases.yaml", "--brain", dir},
		{"review", "--ref", "concepts/welcome.md", "--brain", dir},
		{"read", "concepts/welcome.md", "--brain", dir, "--max-bytes", "-1"},
		{"read", "concepts/welcome.md", "--brain", dir, "--budget", "-1"},
	}
	for _, argv := range blocked {
		var out, errBuf bytes.Buffer
		code := Run(t.Context(), append([]string{"bf"}, argv...), &out, &errBuf, "45.0.0")
		if code != model.ExitUsage {
			t.Errorf("argv=%v: got exit %d (stderr=%q), want %d", argv, code, errBuf.String(), model.ExitUsage)
		}
	}

	// bf track --check distinguishes clean miss (exit 3) from hit (0) and corrupt file (1).
	var out, errBuf bytes.Buffer
	if code := Run(t.Context(), []string{"bf", "track", "seen", "job", "--check", "urn:miss", "--brain", dir}, &out, &errBuf, "45.0.0"); code != model.ExitMiss {
		t.Fatalf("track seen miss = %d (stderr=%q), want %d", code, errBuf.String(), model.ExitMiss)
	}
	out.Reset()
	errBuf.Reset()
	if code := Run(t.Context(), []string{"bf", "track", "seen", "job", "--add", "urn:hit", "--brain", dir}, &out, &errBuf, "45.0.0"); code != model.ExitOK {
		t.Fatalf("track seen add = %d (stderr=%q), want 0", code, errBuf.String())
	}
	out.Reset()
	errBuf.Reset()
	if code := Run(t.Context(), []string{"bf", "track", "seen", "job", "--check", "urn:hit", "--brain", dir}, &out, &errBuf, "45.0.0"); code != model.ExitOK {
		t.Fatalf("track seen hit = %d (stderr=%q), want 0", code, errBuf.String())
	}
	if err := os.WriteFile(filepath.Join(dir, ".bf/state/job/seen.json"), []byte("{corrupt"), 0o600); err != nil {
		t.Fatal(err)
	}
	out.Reset()
	errBuf.Reset()
	if code := Run(t.Context(), []string{"bf", "track", "seen", "job", "--check", "urn:hit", "--brain", dir}, &out, &errBuf, "45.0.0"); code != model.ExitFail {
		t.Fatalf("track seen corrupt = %d (stderr=%q), want %d", code, errBuf.String(), model.ExitFail)
	}
	// Bare --due before a positional note ref rewrites cleanly to --due=30d.
	out.Reset()
	errBuf.Reset()
	if code := Run(t.Context(), []string{"bf", "review", "--due", "concepts/welcome.md", "--brain", dir}, &out, &errBuf, "45.0.0"); code != model.ExitOK {
		t.Fatalf("review --due concepts/welcome.md = %d (stderr=%q), want 0", code, errBuf.String())
	}
}

func TestSignalExitCodesOnRunAndPollStatus(t *testing.T) {
	t.Parallel()
	dir := filepath.Join(t.TempDir(), "brain")
	if _, err := records.InitBrain(t.Context(), dir, "sigcli", "Signal exit.", "45.0.0"); err != nil {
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
		if got := Run(ctx, []string{"bf", "--version"}, &out, &errBuf, "45.0.0"); got != tc.want {
			t.Errorf("Run %s = %d, want %d", tc.name, got, tc.want)
		}

		env := &runtimeEnv{version: "45.0.0", stdout: &out, stderr: &errBuf}
		app := &urfave.Command{
			Flags: []urfave.Flag{
				&urfave.StringFlag{Name: "brain"},
				&urfave.BoolFlag{Name: "json"},
				&urfave.StringFlag{Name: "view"},
				&urfave.StringFlag{Name: "color"},
				&urfave.BoolFlag{Name: "no-color"},
			},
			Action: func(cctx context.Context, cmd *urfave.Command) error {
				return env.pollStatusReadOnly(cctx, cmd, health.StatusOptions{Loops: true}, 50*time.Millisecond)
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
