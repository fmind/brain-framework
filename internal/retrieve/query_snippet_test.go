package retrieve

import (
	"strings"
	"testing"
	"time"
	"unicode/utf8"

	"github.com/fmind/brain-framework/v44/internal/index"
	"github.com/fmind/brain-framework/v44/internal/model"
)

func snippetFor(text, rawQuery string) string {
	clauses, err := index.ParseQueryClauses(rawQuery)
	if err != nil {
		panic(err)
	}
	return buildScanSnippet(model.Record{Kind: "memory", Text: text}, clauses, 240)
}

func TestSnippetDensityWindowing(t *testing.T) {
	t.Parallel()

	t.Run("prefers_dense_multi_term_cluster", func(t *testing.T) {
		t.Parallel()
		head := strings.Repeat("padding ", 12) + "alpha "
		gap := strings.Repeat("spacer ", 160) // > 1100 bytes
		cluster := "alpha context words here beta"
		tail := " " + strings.Repeat("ending ", 40)
		text := head + gap + cluster + tail

		got := snippetFor(text, "alpha beta")
		if !strings.Contains(got, "alpha") || !strings.Contains(got, "beta") {
			t.Fatalf("expected snippet covering both alpha and beta, got %q", got)
		}
		if len([]rune(got)) > 240 {
			t.Fatalf("snippet exceeded width 240: %d runes", len([]rune(got)))
		}
	})

	t.Run("prefix_query_cluster", func(t *testing.T) {
		t.Parallel()
		head := strings.Repeat("padding ", 12) + "alpha "
		gap := strings.Repeat("spacer ", 80)
		cluster := "alpha bridge words betatesting"
		tail := " " + strings.Repeat("ending ", 30)
		text := head + gap + cluster + tail

		got := snippetFor(text, "alpha beta*")
		if !strings.Contains(got, "alpha") || !strings.Contains(got, "betatesting") {
			t.Fatalf("expected prefix cluster covering alpha and betatesting, got %q", got)
		}
	})

	t.Run("paths_snake_case_and_no_midword_false_positive", func(t *testing.T) {
		t.Parallel()
		// Early "architecture" must not hijack whole-word query "arc".
		text := "architecture overview " + strings.Repeat("filler ", 60) + "target arc node " + strings.Repeat("tail ", 30)
		got := snippetFor(text, "arc")
		if !strings.Contains(got, "target arc node") {
			t.Fatalf("whole-word query 'arc' hijacked by substring: %q", got)
		}

		pathText := strings.Repeat("intro ", 50) + "see internal/retrieve and foo_bar now " + strings.Repeat("end ", 30)
		pathGot := snippetFor(pathText, "internal/retrieve foo_bar")
		if !strings.Contains(pathGot, "internal/retrieve") || !strings.Contains(pathGot, "foo_bar") {
			t.Fatalf("expected path and snake_case tokens in snippet, got %q", pathGot)
		}
	})

	t.Run("explicit_phrase_beats_scattered_and_mixed_query", func(t *testing.T) {
		t.Parallel()
		// Unquoted alpha + gamma scattered early, explicit "alpha beta" later.
		text := "alpha " + strings.Repeat("mid ", 20) + "gamma " + strings.Repeat("gap ", 120) + "exact alpha beta marker " + strings.Repeat("tail ", 40)
		got := snippetFor(text, `"alpha beta" gamma`)
		if !strings.Contains(got, "alpha beta") {
			t.Fatalf("expected explicit quoted phrase 'alpha beta' to win, got %q", got)
		}

		// Punctuation-separated phrase still matches tokens cleanly.
		punctText := strings.Repeat("lead ", 80) + "alpha, beta here " + strings.Repeat("end ", 30)
		punctGot := snippetFor(punctText, `"alpha beta"`)
		if !strings.Contains(punctGot, "alpha, beta") {
			t.Fatalf("expected punctuation-separated phrase match, got %q", punctGot)
		}
	})

	t.Run("exact_phrase_fast_path_wins_over_earlier_single_term", func(t *testing.T) {
		t.Parallel()
		text := strings.Repeat("pad ", 10) + "alpha " + strings.Repeat("gap ", 120) + "alpha beta " + strings.Repeat("tail ", 40)
		got := snippetFor(text, `"alpha beta"`)
		if !strings.Contains(got, "alpha beta") {
			t.Fatalf("expected exact phrase snippet, got %q", got)
		}
	})

	t.Run("unicode_diacritics_nfd_ellipsis_and_vs16", func(t *testing.T) {
		t.Parallel()
		// Include café, résumé, U+2026 (… -> ...), and U+FE0F (VS16 -> empty), plus an early
		// decoy "beta", before the dense NFD cafe\u0301s + beta cluster.
		prefix := "café… résumé\uFE0F beta " + strings.Repeat("café… résumé ", 18)
		gap := strings.Repeat("sécurité\uFE0F ", 45)
		cluster := "cafe\u0301s résumé alpha beta"
		tail := " " + strings.Repeat("suite ", 30)
		text := prefix + gap + cluster + tail

		got := snippetFor(text, "cafes beta")
		if !utf8.ValidString(got) {
			t.Fatalf("snippet contains invalid UTF-8: %q", got)
		}
		if !strings.Contains(got, "cafe\u0301s") || !strings.Contains(got, "beta") {
			t.Fatalf("expected NFD cafe\\u0301s and beta in snippet, got %q", got)
		}
		if len([]rune(got)) > 240 {
			t.Fatalf("snippet exceeded width 240: %d runes", len([]rune(got)))
		}
	})

	t.Run("wide_cluster_keeps_both_terms_within_width", func(t *testing.T) {
		t.Parallel()
		head := strings.Repeat("lead ", 40)
		// Cluster span ~195 runes (leaves ~45 runes slack, smaller than 2*(width/3)=160).
		cluster := "alpha " + strings.Repeat("x", 185) + " beta"
		tail := " " + strings.Repeat("end ", 40)
		text := head + cluster + tail

		got := snippetFor(text, "alpha beta")
		if !strings.Contains(got, "alpha") || !strings.Contains(got, "beta") {
			t.Fatalf("wide cluster lost a term: %q", got)
		}
		if len([]rune(got)) > 240 {
			t.Fatalf("snippet exceeded width 240: %d runes", len([]rune(got)))
		}
	})

	t.Run("oversized_token_greater_than_width", func(t *testing.T) {
		t.Parallel()
		huge := "alpha" + strings.Repeat("z", 300)
		text := strings.Repeat("lead ", 30) + " " + huge + " " + strings.Repeat("tail ", 30)
		got := snippetFor(text, "alpha*")
		if !utf8.ValidString(got) || !strings.HasPrefix(strings.TrimSpace(got), "alpha") {
			t.Fatalf("oversized token snippet malformed: %q", got)
		}
		if len([]rune(got)) != 240 {
			t.Fatalf("expected 240-rune slice for oversized token, got %d runes", len([]rune(got)))
		}
	})

	t.Run("preserves_short_text_and_empty_query", func(t *testing.T) {
		t.Parallel()
		short := "short alpha beta note"
		if got := snippetFor(short, "alpha beta"); got != short {
			t.Fatalf("short text changed: %q", got)
		}
		long := strings.Repeat("word ", 80)
		got := snippetFor(long, "!!!")
		if !strings.HasSuffix(got, "...") {
			t.Fatalf("expected truncated fallback for empty terms, got %q", got)
		}
	})

	t.Run("single_pass_4mib_note_linear_time", func(t *testing.T) {
		t.Parallel()
		const unit = "alpha "
		buildFixture := func(targetBytes int) string {
			repeats := (targetBytes / len(unit)) - 1
			return strings.Repeat(unit, repeats) + "tail"
		}
		small := buildFixture(model.MaxNote / 16) // 256 KiB
		large := buildFixture(model.MaxNote)      // 4 MiB (16x small)
		if len(large) > model.MaxNote {
			t.Fatalf("test fixture exceeded MaxNote: %d", len(large))
		}
		startSmall := time.Now()
		_ = snippetFor(small, "alpha absentterm")
		smallElapsed := time.Since(startSmall)

		startLarge := time.Now()
		got := snippetFor(large, "alpha absentterm")
		largeElapsed := time.Since(startLarge)

		// 16x input scales ~16x for O(N) vs ~256x for O(N^2); 64x tolerates -race -cover jitter.
		ratio := float64(largeElapsed) / float64(max(smallElapsed, time.Millisecond))
		t.Logf("256 KiB=%s 4 MiB=%s ratio=%.1fx", smallElapsed, largeElapsed, ratio)
		if !utf8.ValidString(got) || !strings.Contains(got, "alpha") || len([]rune(got)) > 240 {
			t.Fatalf("invalid 4 MiB snippet: len=%d", len([]rune(got)))
		}
		if largeElapsed > max(smallElapsed*64, 500*time.Millisecond) {
			t.Fatalf("4 MiB scaling looks super-linear: 256 KiB=%s 4 MiB=%s ratio=%.1fx", smallElapsed, largeElapsed, ratio)
		}
	})
}

func TestBuildScanSnippetTaskVsBody(t *testing.T) {
	t.Parallel()

	mustClauses := func(t *testing.T, raw string) []index.QueryClause {
		t.Helper()
		clauses, err := index.ParseQueryClauses(raw)
		if err != nil {
			t.Fatalf("ParseQueryClauses(%q): %v", raw, err)
		}
		return clauses
	}

	t.Run("task_substring_does_not_preempt_body_word_match", func(t *testing.T) {
		t.Parallel()
		rec := model.Record{
			Kind:  "note",
			Tasks: []model.Task{{Text: "architecture review"}},
			Text:  "body details with arc beta target",
		}
		got := buildScanSnippet(rec, mustClauses(t, "arc beta"), 240)
		if !strings.Contains(got, "arc beta") {
			t.Fatalf("expected body match 'arc beta', got %q", got)
		}
	})

	t.Run("task_one_term_does_not_preempt_body_two_terms", func(t *testing.T) {
		t.Parallel()
		rec := model.Record{
			Kind:  "note",
			Tasks: []model.Task{{Text: "alpha follow-up"}},
			Text:  strings.Repeat("padding ", 40) + "alpha bridge beta cluster " + strings.Repeat("tail ", 20),
		}
		got := buildScanSnippet(rec, mustClauses(t, "alpha beta"), 240)
		if !strings.Contains(got, "alpha") || !strings.Contains(got, "beta") {
			t.Fatalf("expected body cluster with alpha and beta, got %q", got)
		}
	})

	t.Run("task_two_terms_beats_earlier_task_one_term", func(t *testing.T) {
		t.Parallel()
		rec := model.Record{
			Kind: "note",
			Tasks: []model.Task{
				{Text: "alpha single task"},
				{Text: "alpha and beta task"},
			},
			Text: "body alpha beta text",
		}
		got := buildScanSnippet(rec, mustClauses(t, "alpha beta"), 240)
		if got != "alpha and beta task" {
			t.Fatalf("expected task 2 'alpha and beta task', got %q", got)
		}
	})

	t.Run("task_all_terms_wins_on_tie_with_body", func(t *testing.T) {
		t.Parallel()
		rec := model.Record{
			Kind:  "note",
			Tasks: []model.Task{{Text: "task alpha beta"}},
			Text:  "body alpha beta",
		}
		got := buildScanSnippet(rec, mustClauses(t, "alpha beta"), 240)
		if got != "task alpha beta" {
			t.Fatalf("expected task tie-break 'task alpha beta', got %q", got)
		}
	})

	t.Run("prefix_query_matches_task", func(t *testing.T) {
		t.Parallel()
		rec := model.Record{
			Kind:  "note",
			Tasks: []model.Task{{Text: "check foobar status"}},
			Text:  "unrelated body text",
		}
		got := buildScanSnippet(rec, mustClauses(t, "foo*"), 240)
		if got != "check foobar status" {
			t.Fatalf("expected prefix task hit 'check foobar status', got %q", got)
		}
	})

	t.Run("explicit_phrase_in_body_beats_non_phrase_task", func(t *testing.T) {
		t.Parallel()
		rec := model.Record{
			Kind:  "note",
			Tasks: []model.Task{{Text: "alpha and gamma task"}},
			Text:  strings.Repeat("intro ", 30) + "exact alpha beta phrase " + strings.Repeat("tail ", 20),
		}
		got := buildScanSnippet(rec, mustClauses(t, `"alpha beta" gamma`), 240)
		if !strings.Contains(got, "alpha beta") {
			t.Fatalf("expected explicit phrase in body, got %q", got)
		}
	})
}
