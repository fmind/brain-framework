package cronexpr_test

import (
	"testing"
	"time"

	"github.com/fmind/brain-framework/v41/internal/cronexpr"
)

func TestCronParseAndValidation(t *testing.T) {
	t.Parallel()
	valid := []string{"@hourly", "@daily", "@weekly", "@monthly", "@yearly", "0 8 * * 1-5", "*/15 9-17 * jan,jun mon,fri", "0 0 * * 7"}
	for _, raw := range valid {
		if _, err := cronexpr.Parse(raw); err != nil {
			t.Errorf("Parse(%q) unexpected error: %v", raw, err)
		}
	}
	invalid := []string{"", "@dayly", "0 25 * * *", "60 * * * *", "0 0 0 * *", "0 0 1 13 *", "0 0 * * 8", "*/0 * * * *", "5-2 * * * *"}
	for _, raw := range invalid {
		if _, err := cronexpr.Parse(raw); err == nil {
			t.Errorf("Parse(%q) expected error", raw)
		}
	}
}

func TestCronPrevMatchDSTAndHalfHourTZ(t *testing.T) {
	t.Parallel()
	paris, err := time.LoadLocation("Europe/Paris")
	if err != nil {
		t.Fatal(err)
	}
	// Spring-forward: 2026-03-29 02:00 CET -> 03:00 CEST (02:30 does not exist).
	expr, err := cronexpr.Parse("30 2 * * *")
	if err != nil {
		t.Fatal(err)
	}
	now := time.Date(2026, 3, 29, 8, 0, 0, 0, paris).UTC()
	prev, ok := expr.PrevMatch(now, paris)
	if !ok {
		t.Fatal("expected spring-forward PrevMatch")
	}
	wantPrevDay := time.Date(2026, 3, 28, 2, 30, 0, 0, paris).UTC()
	if !prev.Equal(wantPrevDay) {
		t.Fatalf("spring-forward PrevMatch = %s, want %s", prev, wantPrevDay)
	}

	// Fall-back: 2026-10-25 03:00 CEST -> 02:00 CET (02:30 occurs twice; return most recent <= now).
	afterFallback := time.Date(2026, 10, 25, 4, 0, 0, 0, paris).UTC()
	prev, ok = expr.PrevMatch(afterFallback, paris)
	if !ok {
		t.Fatal("expected fall-back PrevMatch")
	}
	localPrev := prev.In(paris)
	if localPrev.Day() != 25 || localPrev.Hour() != 2 || localPrev.Minute() != 30 {
		t.Fatalf("fall-back local = %s, want 2026-10-25 02:30", localPrev)
	}
	// Confirm second occurrence (CET, +01:00 -> 01:30Z).
	wantSecond := time.Date(2026, 10, 25, 1, 30, 0, 0, time.UTC)
	if !prev.Equal(wantSecond) {
		t.Fatalf("fall-back PrevMatch = %s, want second occurrence %s", prev, wantSecond)
	}

	// Half-hour timezone: Asia/Kolkata (UTC+05:30).
	kolkata, err := time.LoadLocation("Asia/Kolkata")
	if err != nil {
		t.Fatal(err)
	}
	hourly, err := cronexpr.Parse("15 * * * *")
	if err != nil {
		t.Fatal(err)
	}
	kNow := time.Date(2026, 5, 10, 12, 10, 0, 0, kolkata).UTC()
	kPrev, ok := hourly.PrevMatch(kNow, kolkata)
	if !ok {
		t.Fatal("expected Kolkata PrevMatch")
	}
	kWant := time.Date(2026, 5, 10, 11, 15, 0, 0, kolkata).UTC()
	if !kPrev.Equal(kWant) {
		t.Fatalf("Kolkata PrevMatch = %s, want %s", kPrev, kWant)
	}
}

func TestCronPrevMatchSparseYearlyJump(t *testing.T) {
	t.Parallel()
	expr, err := cronexpr.Parse("0 0 29 2 *")
	if err != nil {
		t.Fatal(err)
	}
	now := time.Date(2027, 6, 1, 12, 0, 0, 0, time.UTC)
	prev, ok := expr.PrevMatch(now, time.UTC)
	if !ok {
		t.Fatal("expected leap-day PrevMatch")
	}
	want := time.Date(2024, 2, 29, 0, 0, 0, 0, time.UTC)
	if !prev.Equal(want) {
		t.Fatalf("leap-day PrevMatch = %s, want %s", prev, want)
	}
}
