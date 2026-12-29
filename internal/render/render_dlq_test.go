package render_test

import (
	"strings"
	"testing"

	"github.com/fmind/brain-framework/v45/internal/render"
	"github.com/fmind/brain-framework/v45/internal/state"
)

func TestFormatLogsDeadLetterIndicator(t *testing.T) {
	t.Parallel()
	res := state.LogsResult{
		Count: 3,
		Items: []state.LogEntry{
			{
				Time:       "2026-12-28T10:00:00Z",
				Loop:       "sync",
				Run:        "r1",
				Severity:   "ERROR",
				ExitCode:   new(1),
				DurationMs: new(120),
				Message:    "loop.failed",
				Error:      "boom",
			},
			{
				Time:            "2026-12-28T10:01:00Z",
				Loop:            "sync",
				Run:             "r2",
				Severity:        "ERROR",
				ExitCode:        new(1),
				DurationMs:      new(130),
				Message:         "loop.failed",
				Error:           "boom",
				DeadLettered:    true,
				DeadLetterCount: new(3),
				EventSeqs:       []int{10, 12, 15},
			},
			{
				Time:               "2026-12-28T10:02:00Z",
				Loop:               "sync",
				Run:                "r3",
				Severity:           "ERROR",
				ExitCode:           new(1),
				DurationMs:         new(140),
				Message:            "loop.failed",
				Error:              "boom",
				DeadLettered:       true,
				DeadLetterCount:    new(70),
				EventSeqs:          []int{1, 2},
				EventSeqsTruncated: true,
			},
		},
	}

	got := render.FormatLogs(res)
	lines := strings.Split(strings.TrimSpace(got), "\n")
	if len(lines) != 4 {
		t.Fatalf("expected header + 3 rows, got %d:\n%s", len(lines), got)
	}
	if strings.Contains(lines[1], "dead_lettered") {
		t.Fatalf("non-dead-lettered row should stay unchanged: %q", lines[1])
	}
	if !strings.Contains(lines[2], "dead_lettered=3 seqs=10,12,15") {
		t.Fatalf("missing dead-letter indicator on r2: %q", lines[2])
	}
	if strings.Contains(lines[2], "+...") {
		t.Fatalf("untruncated row r2 should not show +...: %q", lines[2])
	}
	if !strings.Contains(lines[3], "dead_lettered=70 seqs=1,2,+...") {
		t.Fatalf("missing truncated dead-letter indicator on r3: %q", lines[3])
	}
}
