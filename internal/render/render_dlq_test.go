package render_test

import (
	"strings"
	"testing"

	"github.com/fmind/brain-framework/v44/internal/render"
	"github.com/fmind/brain-framework/v44/internal/retrieve"
)

func TestFormatLogsDeadLetterIndicator(t *testing.T) {
	t.Parallel()
	res := retrieve.LogsResult{
		Count: 3,
		Items: []map[string]any{
			{
				"time":        "2026-12-28T10:00:00Z",
				"loop":        "sync",
				"run":         "r1",
				"severity":    "ERROR",
				"exit_code":   int64(1),
				"duration_ms": int64(120),
				"message":     "loop.failed",
				"error":       "boom",
			},
			{
				"time":              "2026-12-28T10:01:00Z",
				"loop":              "sync",
				"run":               "r2",
				"severity":          "ERROR",
				"exit_code":         int64(1),
				"duration_ms":       int64(130),
				"message":           "loop.failed",
				"error":             "boom",
				"dead_lettered":     true,
				"dead_letter_count": int64(3),
				"event_seqs":        []any{float64(10), float64(12), float64(15)},
			},
			{
				"time":                 "2026-12-28T10:02:00Z",
				"loop":                 "sync",
				"run":                  "r3",
				"severity":             "ERROR",
				"exit_code":            int64(1),
				"duration_ms":          int64(140),
				"message":              "loop.failed",
				"error":                "boom",
				"dead_lettered":        true,
				"dead_letter_count":    float64(70),
				"event_seqs":           []int{1, 2},
				"event_seqs_truncated": true,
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
