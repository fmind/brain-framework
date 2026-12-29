package cronexpr_test

import (
	"testing"
	"time"

	"github.com/fmind/brain-framework/v45/internal/cronexpr"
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

func TestCronNextMatchDSTAndLeapYear(t *testing.T) {
	t.Parallel()
	paris, err := time.LoadLocation("Europe/Paris")
	if err != nil {
		t.Fatal(err)
	}
	expr, err := cronexpr.Parse("30 2 * * *")
	if err != nil {
		t.Fatal(err)
	}
	// Spring-forward: 2026-03-29 02:30 does not exist -> next match is 2026-03-30 02:30 CEST.
	beforeSpring := time.Date(2026, 3, 29, 1, 0, 0, 0, paris).UTC()
	next, ok := expr.NextMatch(beforeSpring, paris)
	if !ok {
		t.Fatal("expected spring-forward NextMatch")
	}
	wantSpring := time.Date(2026, 3, 30, 2, 30, 0, 0, paris).UTC()
	if !next.Equal(wantSpring) {
		t.Fatalf("spring-forward NextMatch = %s, want %s", next, wantSpring)
	}

	// Leap day jump.
	leap, err := cronexpr.Parse("0 0 29 2 *")
	if err != nil {
		t.Fatal(err)
	}
	start := time.Date(2026, 3, 1, 0, 0, 0, 0, time.UTC)
	nextLeap, ok := leap.NextMatch(start, time.UTC)
	if !ok {
		t.Fatal("expected leap-day NextMatch")
	}
	wantLeap := time.Date(2028, 2, 29, 0, 0, 0, 0, time.UTC)
	if !nextLeap.Equal(wantLeap) {
		t.Fatalf("leap-day NextMatch = %s, want %s", nextLeap, wantLeap)
	}

	// Sub-hour DST shift (Pacific/Chatham transitions at 02:45 <-> 03:45).
	chatham, err := time.LoadLocation("Pacific/Chatham")
	if err != nil {
		t.Fatal(err)
	}
	e350, err := cronexpr.Parse("50 3 * * *")
	if err != nil {
		t.Fatal(err)
	}
	beforeChatham := time.Date(2026, 9, 27, 2, 0, 0, 0, chatham).UTC()
	nextCh, ok := e350.NextMatch(beforeChatham, chatham)
	wantCh := time.Date(2026, 9, 26, 14, 5, 0, 0, time.UTC) // 2026-09-27 03:50 CHADT (UTC+13:45)
	if !ok || !nextCh.Equal(wantCh) {
		t.Fatalf("Chatham NextMatch = %s ok=%v, want %s", nextCh, ok, wantCh)
	}
	e240, err := cronexpr.Parse("40 2 * * *")
	if err != nil {
		t.Fatal(err)
	}
	afterChatham := time.Date(2026, 9, 26, 14, 5, 0, 0, time.UTC) // 2026-09-27 03:50 CHADT
	prevCh, ok := e240.PrevMatch(afterChatham, chatham)
	wantPrevCh := time.Date(2026, 9, 26, 13, 55, 0, 0, time.UTC) // 2026-09-27 02:40 CHAST (UTC+12:45)
	if !ok || !prevCh.Equal(wantPrevCh) {
		t.Fatalf("Chatham PrevMatch = %s ok=%v, want %s", prevCh, ok, wantPrevCh)
	}

	// Half-hour spring-forward DST (Australia/Lord_Howe skips 02:00..02:29 on 2026-10-04).
	lordHowe, err := time.LoadLocation("Australia/Lord_Howe")
	if err != nil {
		t.Fatal(err)
	}
	eLH, err := cronexpr.Parse("15,45 2 * * *")
	if err != nil {
		t.Fatal(err)
	}
	beforeLH := time.Date(2026, 10, 4, 1, 50, 0, 0, lordHowe).UTC()
	nextLH, ok := eLH.NextMatch(beforeLH, lordHowe)
	wantLH := time.Date(2026, 10, 4, 2, 45, 0, 0, lordHowe).UTC()
	if !ok || !nextLH.Equal(wantLH) {
		t.Fatalf("Lord_Howe NextMatch = %s ok=%v, want %s", nextLH, ok, wantLH)
	}

	// Half-hour fall-back DST (Australia/Lord_Howe shifts 02:00+11:00 -> 01:30+10:30 at 2026-04-04T15:00:00Z).
	afterFall := time.Date(2026, 4, 4, 15, 5, 0, 0, time.UTC) // 01:35+10:30
	wantFall := time.Date(2026, 4, 4, 14, 55, 0, 0, time.UTC) // 01:55+11:00
	for _, spec := range []string{"15,20,45,55 1 * * *", "15,45,55 1 * * *"} {
		expr, err := cronexpr.Parse(spec)
		if err != nil {
			t.Fatal(err)
		}
		prev, ok := expr.PrevMatch(afterFall, lordHowe)
		if !ok || !prev.Equal(wantFall) {
			t.Fatalf("Lord_Howe fall-back PrevMatch(%q) = %s ok=%v, want %s", spec, prev, ok, wantFall)
		}
	}
}
