package schedule_test

import (
	"testing"
	"time"

	"github.com/fmind/brain-framework/v43/internal/config"
	"github.com/fmind/brain-framework/v43/internal/schedule"
	"github.com/fmind/brain-framework/v43/internal/state"
)

func TestScheduleDueOverdueActiveHoursAndBackoff(t *testing.T) {
	t.Parallel()
	now := time.Date(2026, 5, 1, 10, 0, 0, 0, time.UTC)

	cronLP := config.LoopSpec{
		Name: "cr", Enabled: true, Mode: "cycle",
		Schedules: []config.ScheduleTrigger{{Name: "hourly", Raw: "0 * * * *", Cron: "0 * * * *", MaxDelay: 10 * time.Minute}},
	}
	oldSt := &state.LoopState{Name: "cr", ScheduleLast: map[string]string{"hourly": now.Add(-3 * time.Hour).Format(time.RFC3339)}}
	if !schedule.IsScheduleOverdue(cronLP, oldSt, now.Add(15*time.Minute), time.UTC) {
		t.Fatal("expected cron overdue")
	}
	if due := schedule.DueSchedules(cronLP, oldSt, now.Add(5*time.Minute), time.UTC); len(due) != 1 {
		t.Fatalf("expected cron due: %+v", due)
	}
	if due := schedule.DueSchedules(cronLP, oldSt, now.Add(20*time.Minute), time.UTC); len(due) != 0 {
		t.Fatalf("expected cron skipped beyond max_delay: %+v", due)
	}

	// Active hours wrap-around and degenerate cases.
	if !schedule.InActiveHours("", now, nil) {
		t.Fatal("empty active_hours should allow")
	}
	if !schedule.InActiveHours("09:00-09:00", now, time.UTC) {
		t.Fatal("equal start/end active_hours should allow")
	}
	if !schedule.InActiveHours("09:00-11:00", now, time.UTC) {
		t.Fatal("expected 10:00 inside 09:00-11:00")
	}
	if schedule.InActiveHours("11:00-13:00", now, time.UTC) {
		t.Fatal("expected 10:00 outside 11:00-13:00")
	}
	if !schedule.InActiveHours("22:00-06:00", time.Date(2026, 1, 1, 23, 30, 0, 0, time.UTC), time.UTC) {
		t.Fatal("expected 23:30 inside 22:00-06:00")
	}
	if schedule.InActiveHours("22:00-06:00", time.Date(2026, 1, 1, 12, 0, 0, 0, time.UTC), time.UTC) {
		t.Fatal("expected 12:00 outside 22:00-06:00")
	}
	if !schedule.InActiveHours("22:00-06:00", time.Date(2026, 1, 2, 5, 59, 0, 0, time.UTC), time.UTC) {
		t.Fatal("expected 05:59 inside 22:00-06:00")
	}

	// Backoff and jitter.
	everyLP := config.LoopSpec{
		Name: "sync", Enabled: true, Mode: "cycle",
		Window:    config.WindowSpec{Backfill: 24 * time.Hour, Overlap: time.Hour},
		Schedules: []config.ScheduleTrigger{{Raw: "10m", Every: 10 * time.Minute, HasBackfill: true, Backfill: 6 * time.Hour, HasOverlap: true, Overlap: 30 * time.Minute}},
	}
	st := &state.LoopState{Name: "sync", LastSuccess: now.Add(-2 * time.Hour).Format(time.RFC3339), ScheduleLast: map[string]string{"10m": now.Add(-time.Hour).Format(time.RFC3339)}}
	if !schedule.IsScheduleOverdue(everyLP, st, now, time.UTC) {
		t.Fatal("expected every schedule overdue")
	}
	if due := schedule.DueSchedules(everyLP, st, now, time.UTC); len(due) != 1 {
		t.Fatalf("expected 1 due schedule, got %+v", due)
	}
	start, end := schedule.ComputeWindow(everyLP, &everyLP.Schedules[0], st, now)
	wantStart := now.Add(-2*time.Hour - 30*time.Minute).Format(time.RFC3339)
	wantEnd := now.Format(time.RFC3339)
	if start != wantStart || end != wantEnd {
		t.Fatalf("ComputeWindow = (%q, %q), want (%q, %q)", start, end, wantStart, wantEnd)
	}
	zeroOverlap := config.ScheduleTrigger{Raw: "10m", Every: 10 * time.Minute, HasOverlap: true, Overlap: 0}
	start0, _ := schedule.ComputeWindow(everyLP, &zeroOverlap, st, now)
	if want0 := now.Add(-2 * time.Hour).Format(time.RFC3339); start0 != want0 {
		t.Fatalf("ComputeWindow overlap=0 start = %q, want %q", start0, want0)
	}
	firstStart, _ := schedule.ComputeWindow(everyLP, &everyLP.Schedules[0], &state.LoopState{}, now)
	if wantFirst := now.Add(-6 * time.Hour).Format(time.RFC3339); firstStart != wantFirst {
		t.Fatalf("ComputeWindow backfill start = %q, want %q", firstStart, wantFirst)
	}
	capDur := schedule.BackoffCap(everyLP)
	if capDur != 10*time.Minute {
		t.Fatalf("BackoffCap = %v, want 10m", capDur)
	}
	if schedule.BackoffRemaining(now.Add(-5*time.Second).Format(time.RFC3339), 2, capDur, now) <= 0 {
		t.Fatal("expected active backoff")
	}
	if schedule.BackoffRemaining(now.Add(-15*time.Minute).Format(time.RFC3339), 2, capDur, now) != 0 {
		t.Fatal("expected expired backoff")
	}
	if schedule.JitteredBackoff(0) != 0 {
		t.Fatal("expected zero jittered backoff for 0 input")
	}
	for range 20 {
		j := schedule.JitteredBackoff(time.Second)
		if j < 800*time.Millisecond || j > 1200*time.Millisecond {
			t.Fatalf("JitteredBackoff(1s) = %v outside [800ms, 1200ms]", j)
		}
	}
	paris, perr := time.LoadLocation("Europe/Paris")
	if perr != nil {
		t.Fatal(perr)
	}
	// Summer CEST (UTC+2): 07:30Z is 09:30 local (inside 09:00-10:00), winter CET (UTC+1): 07:30Z is 08:30 local (outside).
	if !schedule.InActiveHours("09:00-10:00", time.Date(2026, 7, 1, 7, 30, 0, 0, time.UTC), paris) {
		t.Fatal("expected CEST 07:30Z inside 09:00-10:00 Europe/Paris")
	}
	if schedule.InActiveHours("09:00-10:00", time.Date(2026, 1, 1, 7, 30, 0, 0, time.UTC), paris) {
		t.Fatal("expected CET 07:30Z outside 09:00-10:00 Europe/Paris")
	}
	defLP := config.LoopSpec{Name: "ev", Mode: "cycle", Enabled: true}
	defSt := &state.LoopState{Status: "deferred", DeferredSince: now.Add(-25 * time.Hour).Format(time.RFC3339)}
	if !schedule.IsDeferredOverdue(defLP, defSt, now) {
		t.Fatal("expected event deferred overdue")
	}
	daemonLP := config.LoopSpec{Name: "dm", Mode: "daemon", Enabled: true}
	daemonSt := &state.LoopState{Status: "deferred", DeferredSince: now.Add(-7 * time.Hour).Format(time.RFC3339)}
	if !schedule.IsDeferredOverdue(daemonLP, daemonSt, now) {
		t.Fatal("expected daemon deferred overdue")
	}
}

func TestLegacyV40ScheduleLastKeys(t *testing.T) {
	t.Parallel()
	paris, err := time.LoadLocation("Europe/Paris")
	if err != nil {
		t.Fatal(err)
	}
	everyLP := config.LoopSpec{
		Name: "ev", Enabled: true, Mode: "cycle",
		Schedules: []config.ScheduleTrigger{{Raw: "1h", Every: time.Hour}},
	}
	now := time.Date(2026, 12, 25, 7, 0, 0, 0, time.UTC)
	recentSt := &state.LoopState{Name: "ev", ScheduleLast: map[string]string{"every:3600": now.Add(-15 * time.Minute).Format(time.RFC3339)}}
	if due := schedule.DueSchedules(everyLP, recentSt, now, time.UTC); len(due) != 0 {
		t.Fatalf("expected legacy every:3600 recent not due: %+v", due)
	}
	if schedule.IsScheduleOverdue(everyLP, recentSt, now, time.UTC) {
		t.Fatal("expected legacy every:3600 recent not overdue")
	}
	staleSt := &state.LoopState{Name: "ev", ScheduleLast: map[string]string{"every:3600": now.Add(-3 * time.Hour).Format(time.RFC3339)}}
	if !schedule.IsScheduleOverdue(everyLP, staleSt, now, time.UTC) {
		t.Fatal("expected legacy every:3600 stale overdue")
	}

	weeklyLP := config.LoopSpec{
		Name: "weekly-review", Enabled: true, Mode: "cycle",
		Schedules: []config.ScheduleTrigger{{Raw: "0 8 * * 0", Cron: "0 8 * * 0"}},
	}
	weeklySt := &state.LoopState{
		Name:         "weekly-review",
		ScheduleLast: map[string]string{"cron:0 8 * * 0": "2026-12-20T07:00:42Z"},
	}
	if due := schedule.DueSchedules(weeklyLP, weeklySt, now, paris); len(due) != 0 {
		t.Fatalf("expected legacy cron:0 8 * * 0 not due: %+v", due)
	}
	if schedule.IsScheduleOverdue(weeklyLP, weeklySt, now, paris) {
		t.Fatal("expected legacy cron:0 8 * * 0 not overdue")
	}

	namedLP := config.LoopSpec{
		Name: "digest", Enabled: true, Mode: "cycle",
		Schedules: []config.ScheduleTrigger{{Name: "morning", Raw: "0 8 * * *", Cron: "0 8 * * *"}},
	}
	namedSt := &state.LoopState{
		Name:         "digest",
		ScheduleLast: map[string]string{"cron:0 8 * * *": "2026-12-25T07:00:05Z"},
	}
	if due := schedule.DueSchedules(namedLP, namedSt, now.Add(5*time.Minute), paris); len(due) != 0 {
		t.Fatalf("expected named cron trigger with legacy key not due: %+v", due)
	}
	if schedule.IsScheduleOverdue(namedLP, namedSt, now.Add(15*time.Minute), paris) {
		t.Fatal("expected named cron trigger with legacy key not overdue")
	}
	if schedule.LegacyScheduleKey(everyLP.Schedules[0]) != "every:3600" || schedule.LegacyScheduleKey(namedLP.Schedules[0]) != "cron:0 8 * * *" {
		t.Fatal("unexpected LegacyScheduleKey")
	}
	if schedule.ScheduleKey(namedLP.Schedules[0]) != "morning" || schedule.ScheduleKey(everyLP.Schedules[0]) != "1h" {
		t.Fatal("unexpected ScheduleKey")
	}
}

func TestDeferredBackoffAndIgnoreBackoff(t *testing.T) {
	t.Parallel()
	now := time.Date(2026, 12, 27, 8, 0, 0, 0, time.UTC)
	lp := config.LoopSpec{
		Name: "flaky", Enabled: true, Mode: "cycle",
		Schedules: []config.ScheduleTrigger{{Raw: "1h", Every: time.Hour}},
		Events:    []config.EventTrigger{{Kind: "item.added"}},
	}
	st := &state.LoopState{
		Name:          "flaky",
		Status:        "deferred",
		DeferredCount: 2,
		DeferredSince: now.Add(-2 * time.Minute).Format(time.RFC3339),
		LastEnd:       now.Add(-10 * time.Second).Format(time.RFC3339),
		ScheduleLast:  map[string]string{"1h": now.Add(-2 * time.Hour).Format(time.RFC3339)},
	}
	if rem := schedule.ScheduleBackoffRemaining(lp, st, now); rem <= 0 {
		t.Fatalf("expected active deferred schedule backoff, got %v", rem)
	}
	if rem := schedule.EventBackoffRemaining(lp, st, now); rem <= 0 {
		t.Fatalf("expected active deferred event backoff, got %v", rem)
	}
	if due := schedule.DueSchedules(lp, st, now, time.UTC); len(due) != 0 {
		t.Fatalf("expected deferred loop held by backoff, got %+v", due)
	}
	if due := schedule.DueSchedulesIgnoreBackoff(lp, st, now, time.UTC); len(due) != 1 {
		t.Fatalf("expected recovery sweep to ignore backoff, got %+v", due)
	}
	// Backoff expires after 30s (2^(2-1) * 15s).
	if rem := schedule.ScheduleBackoffRemaining(lp, st, now.Add(25*time.Second)); rem != 0 {
		t.Fatalf("expected expired deferred schedule backoff, got %v", rem)
	}
}

func TestNextActiveHoursOpenAndNextScheduleFire(t *testing.T) {
	t.Parallel()
	paris, err := time.LoadLocation("Europe/Paris")
	if err != nil {
		t.Fatal(err)
	}
	early := time.Date(2026, 7, 1, 4, 0, 0, 0, time.UTC) // 06:00 CEST
	open, ok := schedule.NextActiveHoursOpen("07:00-22:00", early, paris)
	if !ok {
		t.Fatal("expected NextActiveHoursOpen")
	}
	wantOpen := time.Date(2026, 7, 1, 5, 0, 0, 0, time.UTC) // 07:00 CEST
	if !open.Equal(wantOpen) {
		t.Fatalf("NextActiveHoursOpen = %s, want %s", open, wantOpen)
	}
	already, ok := schedule.NextActiveHoursOpen("07:00-22:00", wantOpen, paris)
	if !ok || !already.Equal(wantOpen) {
		t.Fatalf("expected already-open instant, got %s ok=%v", already, ok)
	}

	lp := config.LoopSpec{
		Name: "hourly", Enabled: true, Mode: "cycle",
		Schedules: []config.ScheduleTrigger{{Raw: "1h", Every: time.Hour, ActiveHours: "07:00-22:00"}},
	}
	st := &state.LoopState{Name: "hourly", ScheduleLast: map[string]string{"1h": early.Format(time.RFC3339)}}
	fire, ok := schedule.NextScheduleFire(lp, st, early.Add(10*time.Minute), paris)
	if !ok || !fire.Equal(wantOpen) {
		t.Fatalf("NextScheduleFire = %s ok=%v, want %s", fire, ok, wantOpen)
	}

	// DST spring-forward: Europe/Paris 2026-03-29 02:30-10:00 opens at 03:00 CEST (01:00Z).
	sfNow := time.Date(2026, 3, 29, 0, 50, 0, 0, time.UTC) // 01:50 CET
	sfOpen, ok := schedule.NextActiveHoursOpen("02:30-10:00", sfNow, paris)
	wantSF := time.Date(2026, 3, 29, 1, 0, 0, 0, time.UTC)
	if !ok || !sfOpen.Equal(wantSF) {
		t.Fatalf("DST spring-forward NextActiveHoursOpen = %s ok=%v, want %s", sfOpen, ok, wantSF)
	}

	// DST fall-back: Europe/Paris 2026-10-25 02:30-10:00 at 02:15 CET (01:15Z) opens at 02:30 CET (01:30Z).
	fbNow := time.Date(2026, 10, 25, 1, 15, 0, 0, time.UTC)
	fbOpen, ok := schedule.NextActiveHoursOpen("02:30-10:00", fbNow, paris)
	wantFB := time.Date(2026, 10, 25, 1, 30, 0, 0, time.UTC)
	if !ok || !fbOpen.Equal(wantFB) {
		t.Fatalf("DST fall-back NextActiveHoursOpen = %s ok=%v, want %s", fbOpen, ok, wantFB)
	}

	// Cron outside active_hours holds until window open.
	dailyLP := config.LoopSpec{
		Name: "daily", Enabled: true, Mode: "cycle",
		Schedules: []config.ScheduleTrigger{{Raw: "0 0 * * *", Cron: "0 0 * * *", ActiveHours: "07:00-21:00"}},
	}
	dailySt := &state.LoopState{Name: "daily"}
	preOpen := time.Date(2026, 7, 1, 4, 55, 0, 0, time.UTC) // 06:55 CEST
	dailyFire, ok := schedule.NextScheduleFire(dailyLP, dailySt, preOpen, paris)
	if !ok || !dailyFire.Equal(wantOpen) {
		t.Fatalf("cron+active_hours NextScheduleFire = %s ok=%v, want %s", dailyFire, ok, wantOpen)
	}

	// Indefinite pause yields no next fire.
	indefSt := &state.LoopState{Name: "daily", Paused: true}
	if f, ok := schedule.NextScheduleFire(dailyLP, indefSt, preOpen, paris); ok || !f.IsZero() {
		t.Fatalf("indefinite pause NextScheduleFire = (%s, %v), want zero, false", f, ok)
	}
}
