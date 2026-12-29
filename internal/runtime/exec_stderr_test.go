package runtime

import (
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/fmind/brain-framework/v45/internal/fsx"
	"github.com/fmind/brain-framework/v45/internal/model"
	"github.com/fmind/brain-framework/v45/internal/state"
)

func TestDrainStderrRedactsLongJWTStraddlingTruncationBoundary(t *testing.T) {
	t.Parallel()
	dir := filepath.Join(t.TempDir(), "brain")
	if err := os.MkdirAll(dir, 0o700); err != nil {
		t.Fatal(err)
	}
	store, err := fsx.OpenStore(dir)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = store.Close() })

	// Build a 200-byte unregistered JWT whose header.payload (>128B) straddles MaxStderrLineBytes.
	header := "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"
	payload := "eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IlN5bnRoZXRpYyBVc2VyIiwic2NvcGUiOiJhZG1pbiB3cml0ZSByZWFkIiwiZXhwIjoxOTk5OTk5OTk5LCJpYXQiOjE3MDAwMDAwMDB9"
	sig := "sig_abcdefghij"
	jwt := header + "." + payload + "." + sig
	if len(jwt) < 190 || len(header)+1+len(payload) <= 128 {
		t.Fatalf("unexpected synthetic jwt dimensions: total=%d hp=%d", len(jwt), len(header)+1+len(payload))
	}

	// Place jwt start 150 bytes before MaxStderrLineBytes so header.payload runs past 16 KiB.
	// Inspect stderrDrainer.batch directly (before AppendLoopStderrBatch's 4096B message cap)
	// so minSecretMargin=128 genuinely fails red by leaking bytes 16234..16256.
	oversized := strings.Repeat("a", MaxStderrLineBytes-150) + jwt + " trailing\n"
	d := &stderrDrainer{pem: model.NewPemFilter(), red: model.NewRedactor(nil)}
	d.flushLine([]byte(oversized[:MaxStderrLineBytes]), true)
	if len(d.batch) != 1 {
		t.Fatalf("expected 1 buffered stderr line, got %d", len(d.batch))
	}
	if strings.Contains(string(d.batch[0]), "eyJhbGci") || strings.Contains(string(d.batch[0]), "eyJzdWI") {
		t.Fatalf("flushLine leaked JWT prefix across 16 KiB boundary (minSecretMargin=%d)", minSecretMargin)
	}
	tail := drainStderr(strings.NewReader(oversized), store, "jwt-lp", "r-jwt", nil)
	if strings.Contains(tail, "eyJhbGci") || strings.Contains(tail, "eyJzdWI") {
		t.Fatalf("stderr tail leaked JWT prefix: tail len=%d", len(tail))
	}
	logRaw, err := os.ReadFile(store.Abs(state.LogRel("jwt-lp")))
	if err != nil {
		t.Fatalf("read loop log: %v", err)
	}
	if strings.Contains(string(logRaw), "eyJhbGci") || strings.Contains(string(logRaw), "eyJzdWI") {
		t.Fatalf("logs/jwt-lp.jsonl leaked JWT prefix")
	}

	// Verify rotated Slack token straddling 16 KiB leaves zero xoxe. prefix in batch and log.
	xoxe := "xoxe." + "xoxb-" + strings.Repeat("7", 190)
	oversizedSlack := strings.Repeat("b", MaxStderrLineBytes-100) + xoxe + " trailing\n"
	ds := &stderrDrainer{pem: model.NewPemFilter(), red: model.NewRedactor(nil)}
	ds.flushLine([]byte(oversizedSlack[:MaxStderrLineBytes]), true)
	if len(ds.batch) != 1 {
		t.Fatalf("expected 1 buffered slack line, got %d", len(ds.batch))
	}
	if strings.Contains(string(ds.batch[0]), "xoxe.") || strings.Contains(string(ds.batch[0]), "xoxb-") {
		t.Fatalf("flushLine leaked Slack prefix across 16 KiB boundary")
	}
	slackTail := drainStderr(strings.NewReader(oversizedSlack), store, "slack-lp", "r-slack", nil)
	if strings.Contains(slackTail, "xoxe.") || strings.Contains(slackTail, "xoxb-") {
		t.Fatalf("stderr tail leaked Slack prefix: tail len=%d", len(slackTail))
	}
	slackLog, err := os.ReadFile(store.Abs(state.LogRel("slack-lp")))
	if err != nil {
		t.Fatalf("read slack loop log: %v", err)
	}
	if strings.Contains(string(slackLog), "xoxe.") || strings.Contains(string(slackLog), "xoxb-") {
		t.Fatalf("logs/slack-lp.jsonl leaked Slack prefix")
	}
}

func TestDrainStderrRedactsOversizedPEMHeaderBeforeMarginTruncation(t *testing.T) {
	t.Parallel()
	dir := filepath.Join(t.TempDir(), "brain")
	if err := os.MkdirAll(dir, 0o700); err != nil {
		t.Fatal(err)
	}
	store, err := fsx.OpenStore(dir)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = store.Close() })

	pemHeader := "-----BEGIN " + "PRIVATE KEY-----"
	pemFooter := "-----END " + "PRIVATE KEY-----"
	bodyLine := "SYNTHETIC_PEM_BODY_LINE_MUST_NOT_LEAK"

	cases := []struct {
		name   string
		offset int
	}{
		{"offset-0", 0},
		{"offset-in-secret-margin", MaxStderrLineBytes - 300},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			line1 := strings.Repeat("p", tc.offset) + pemHeader + strings.Repeat("q", MaxStderrLineBytes) + "\n"
			stream := line1 + bodyLine + "\n" + pemFooter + "\nafter-key-ok\n"
			loopName := "pem-" + tc.name
			tail := drainStderr(strings.NewReader(stream), store, loopName, "r-pem", nil)
			if strings.Contains(tail, bodyLine) {
				t.Fatalf("%s: stderr tail leaked PEM body: %q", tc.name, tail)
			}
			if !strings.Contains(tail, "after-key-ok") {
				t.Fatalf("%s: expected post-PEM line preserved, got %q", tc.name, tail)
			}
			logRaw, err := os.ReadFile(store.Abs(state.LogRel(loopName)))
			if err != nil {
				t.Fatalf("read loop log: %v", err)
			}
			if strings.Contains(string(logRaw), bodyLine) {
				t.Fatalf("%s: logs/%s.jsonl leaked PEM body", tc.name, loopName)
			}
		})
	}
}
