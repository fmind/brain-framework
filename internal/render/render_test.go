package render_test

import (
	"strings"
	"testing"

	"github.com/fmind/brain-framework/v45/internal/health"
	"github.com/fmind/brain-framework/v45/internal/render"
	"github.com/fmind/brain-framework/v45/internal/retrieve"
)

func TestResolveColorProfilePrecedence(t *testing.T) {
	t.Setenv("NO_COLOR", "1")
	t.Setenv("FORCE_COLOR", "")
	t.Setenv("CLICOLOR_FORCE", "")
	if got := render.ResolveColorProfile("auto", false, true); got != render.ColorNone {
		t.Fatalf("NO_COLOR auto = %v, want ColorNone", got)
	}
	if got := render.ResolveColorProfile("always", false, false); got != render.ColorANSI {
		t.Fatalf("--color=always = %v, want ColorANSI", got)
	}
	if got := render.ResolveColorProfile("always", true, true); got != render.ColorNone {
		t.Fatalf("--no-color must override --color=always: got %v", got)
	}
}

func TestDisplayWidthTableAndSanitization(t *testing.T) {
	t.Parallel()
	out := render.FormatTable(
		[]string{"NAME", "VALUE"},
		[][]string{
			{"café", "1"},
			{"日本語", "2"},
			{"ab\x1b[31m!", "3"},
		},
	)
	if strings.Contains(out, "\x1b[31m") {
		t.Fatalf("table leaked raw ANSI escape: %q", out)
	}
	lines := strings.Split(strings.TrimSuffix(out, "\n"), "\n")
	if len(lines) != 4 {
		t.Fatalf("expected 4 lines, got %d", len(lines))
	}
	// Display column of VALUE ("VALUE", "1", "2", "3") must align cleanly.
	idx0 := strings.Index(lines[0], "VALUE")
	idx1 := strings.Index(lines[1], "1")
	if idx0 <= 0 || idx1 <= 0 {
		t.Fatalf("unexpected table lines: %q", lines)
	}
	// CJK row has 3 wide runes (6 cols); "café" (4 cols) + 2 spaces must match before "  ".
	if !strings.Contains(lines[1], "café  ") || !strings.Contains(lines[2], "日本語  ") {
		t.Fatalf("CJK/Latin alignment mismatch: %q", lines)
	}
}

func TestFormatQueryAndReviewColorizeAfterSanitize(t *testing.T) {
	t.Parallel()
	qout := render.FormatQuery(retrieve.QueryResult{
		Brain:  "b",
		Engine: "fts5",
		Count:  1,
		Total:  1,
		Items: []retrieve.QueryItem{
			{Ref: "concepts/a.md", Kind: "note", Title: "Evil\x1b[31mTitle"},
		},
	}, render.ColorANSI)
	if !strings.Contains(qout, "\x1b[36mconcepts/a.md\x1b[0m") || strings.Contains(qout, `\x1b[36m`) {
		t.Fatalf("expected real ANSI cyan ref, got %q", qout)
	}
	if strings.Contains(qout, "\x1b[31mTitle") {
		t.Fatalf("expected untrusted title ANSI escaped, got %q", qout)
	}

	dout := render.FormatDoctor(health.DoctorResult{
		OK:           false,
		Brain:        "b",
		ErrorCount:   1,
		WarningCount: 1,
		Findings: []health.DoctorFinding{
			{Severity: "error", Category: "loop", Ref: "job", Message: "failed", Hint: "check logs"},
			{Severity: "warning", Category: "orphans", Message: "1 orphan"},
		},
	}, render.ColorNone)
	if !strings.Contains(dout, "doctor failed:") || !strings.Contains(dout, "error [loop] job: failed") || !strings.Contains(dout, "warning [orphans] 1 orphan") {
		t.Fatalf("unexpected FormatDoctor output: %q", dout)
	}
}

func TestSanitizeTextAndLineEscapesOSCC1AndTagRunes(t *testing.T) {
	t.Parallel()
	cases := []struct {
		name      string
		in        string
		forbidden []string
	}{
		{"OSC BEL", "hi\x1b]0;spoof\x07end", []string{"\x1b", "\x07"}},
		{"OSC ST", "hi\x1b]52;c;AAAA\x1b\\end", []string{"\x1b"}},
		{"C1 CSI", "hi\u009b31mred", []string{"\u009b"}},
		{"Unicode tag", "hi\U000e0041\U000e0042end", []string{"\U000e0041", "\U000e0042"}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			txt := render.SanitizeText(tc.in)
			line := render.SanitizeLine(tc.in)
			for _, bad := range tc.forbidden {
				if strings.Contains(txt, bad) {
					t.Errorf("SanitizeText leaked %q: %q", bad, txt)
				}
				if strings.Contains(line, bad) {
					t.Errorf("SanitizeLine leaked %q: %q", bad, line)
				}
			}
		})
	}
}

func TestStrictBatchBudgetNeverOverflows(t *testing.T) {
	t.Parallel()
	batch := retrieve.BatchReadResult{
		OK:    true,
		Count: 4,
		Results: []retrieve.ReadEnvelope{
			{OK: true, Ref: "concepts/a.md", Text: "short"},
			{OK: true, Ref: "concepts/b.md", Text: strings.Repeat("alpha ", 120)},
			{OK: true, Ref: "concepts/c.md", Text: strings.Repeat("beta ", 120)},
			{OK: true, Ref: "concepts/d.md", Text: strings.Repeat("gamma ", 120)},
		},
	}
	for _, budget := range []int{256, 320, 512, 1024} {
		out := render.FormatBatchRead(batch, budget)
		if len(out) > budget {
			t.Fatalf("budget=%d overflowed: len=%d out=%q", budget, len(out), out)
		}
	}
}
