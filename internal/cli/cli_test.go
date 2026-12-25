package cli_test

import (
	"bytes"
	"context"
	"encoding/json/v2"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/fmind/brain-framework/v41/internal/cli"
)

func runBF(t *testing.T, args ...string) (code int, stdout, stderr string) {
	t.Helper()
	var out, errBuf bytes.Buffer
	code = cli.Run(context.Background(), append([]string{"bf"}, args...), &out, &errBuf, "41.0.0-test")
	return code, out.String(), errBuf.String()
}

func TestCLIAllCommandsEndToEndAndErrorEnvelopes(t *testing.T) {
	t.Parallel()
	dir := filepath.Join(t.TempDir(), "brain")

	// init defaults to plain text; --json returns structured envelope.
	code, out, errOut := runBF(t, "init", dir, "--name", "demo", "--description", "Demo brain.", "--json")
	if code != 0 || errOut != "" || !strings.Contains(out, `"ok":true`) {
		t.Fatalf("init --json: code=%d out=%q err=%q", code, out, errOut)
	}

	// Pre-report error in --json mode leaves stdout empty and writes JSON to stderr.
	code, out, errOut = runBF(t, "--brain", dir, "--json", "query")
	if code != 2 || out != "" || !strings.Contains(errOut, `"error_code"`) {
		t.Fatalf("query error envelope: code=%d out=%q err=%q", code, out, errOut)
	}
	// Default plain text mode writes single-line bf: message + optional hint to stderr.
	code, out, errOut = runBF(t, "--brain", dir, "query")
	if code != 2 || out != "" || !strings.HasPrefix(errOut, "bf: ") {
		t.Fatalf("query text error: code=%d out=%q err=%q", code, out, errOut)
	}

	// Write a note, test interleaved flags after positional arg.
	if err := os.WriteFile(filepath.Join(dir, "concepts/go.md"), []byte("# Go Rewrite\n\nStatic binary.\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	code, out, errOut = runBF(t, "build", "--brain", dir, "--json")
	if code != 0 || errOut != "" || !strings.Contains(out, `"built":1`) {
		t.Fatalf("build: code=%d out=%q err=%q", code, out, errOut)
	}

	// query with flag after positional query text.
	code, out, errOut = runBF(t, "query", "Static", "--brain", dir, "--limit", "5", "--json")
	if code != 0 || errOut != "" || !strings.Contains(out, `"concepts/go.md"`) {
		t.Fatalf("query: code=%d out=%q err=%q", code, out, errOut)
	}

	// read single and outline projection with --json.
	code, out, errOut = runBF(t, "read", "concepts/go.md", "--brain", dir, "--outline", "--json")
	if code != 0 || errOut != "" || !strings.Contains(out, `"outline"`) {
		t.Fatalf("read outline: code=%d out=%q err=%q", code, out, errOut)
	}

	// check, status (-v works!), review (bare --due works!), emit, events, schema.
	for _, cmdArgs := range [][]string{
		{"check", "--brain", dir},
		{"status", "--brain", dir, "--check", "-v"},
		{"review", "--brain", dir, "--due"},
		{"emit", "note.ping", "--brain", dir, "--data", `{"id":"p1"}`},
		{"events", "--brain", dir},
		{"schema", "bf"},
		{"schema", "record"},
	} {
		c, o, e := runBF(t, cmdArgs...)
		if c != 0 || e != "" || o == "" {
			t.Fatalf("%v: code=%d out=%q err=%q", cmdArgs, c, o, e)
		}
	}

	// Cut v40 commands must NOT exist.
	for _, cut := range []string{"timers", "intent"} {
		c, _, _ := runBF(t, cut, "--brain", dir)
		if c == 0 {
			t.Fatalf("cut command %q should not succeed", cut)
		}
	}

	// Confirm valid compact JSON on piped status --json.
	code, out, _ = runBF(t, "status", "--brain", dir, "--json")
	var doc map[string]any
	if code != 0 || json.Unmarshal([]byte(out), &doc) != nil || doc["brain"] != "demo" || doc["root"] == "" {
		t.Fatalf("status json: code=%d out=%q", code, out)
	}
	if strings.Count(out, "\n") != 1 {
		t.Fatalf("expected compact single-line JSON when piped, got %q", out)
	}
}

func TestCLIInitExpandsHome(t *testing.T) {
	fakeHome := t.TempDir()
	t.Setenv("HOME", fakeHome)
	code, out, errOut := runBF(t, "init", "~/mybrain", "--json")
	if code != 0 || errOut != "" || !strings.Contains(out, filepath.Join(fakeHome, "mybrain")) {
		t.Fatalf("init ~/mybrain: code=%d out=%q err=%q", code, out, errOut)
	}
	if _, err := os.Stat(filepath.Join(fakeHome, "mybrain", "bf.yaml")); err != nil {
		t.Fatalf("expected bf.yaml under fake HOME: %v", err)
	}
}
