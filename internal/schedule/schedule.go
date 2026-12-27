// Package schedule evaluates loop cron and interval triggers, active_hours
// windows, DST handling, time windows, exponential backoff, and overdue checks.
package schedule

import (
	"math"
	"math/rand/v2"
	"strconv"
	"strings"
	"time"

	"github.com/fmind/brain-framework/v42/internal/config"
	"github.com/fmind/brain-framework/v42/internal/cronexpr"
	"github.com/fmind/brain-framework/v42/internal/model"
	"github.com/fmind/brain-framework/v42/internal/state"
)

const (
	// BackoffBaseSecs is the base retry delay for schedule/event backoff.
	BackoffBaseSecs = 15.0
	// BackoffMaxSecs caps exponential retry backoff at 1 hour.
	BackoffMaxSecs = 3600.0
	// DeferredEventOverdue is the grace period for an event-only loop in deferred state.
	DeferredEventOverdue = 24 * time.Hour
	// DeferredDaemonOverdue is the grace period for a daemon in deferred state.
	DeferredDaemonOverdue = 6 * time.Hour
)

// InActiveHours reports whether now (in loc) falls inside spec "HH:MM-HH:MM",
// handling overnight wrap-around ranges such as "22:00-06:00".
func InActiveHours(spec string, now time.Time, loc *time.Location) bool {
	if spec == "" {
		return true
	}
	startS, endS, ok := strings.Cut(spec, "-")
	if !ok {
		return true
	}
	startMin, ok1 := parseHHMM(startS)
	endMin, ok2 := parseHHMM(endS)
	if !ok1 || !ok2 {
		return true
	}
	if loc == nil {
		loc = time.UTC
	}
	local := now.In(loc)
	cur := local.Hour()*60 + local.Minute()
	if startMin == endMin {
		return true
	}
	if startMin < endMin {
		return cur >= startMin && cur < endMin
	}
	return cur >= startMin || cur < endMin
}

func parseHHMM(s string) (int, bool) {
	hStr, mStr, ok := strings.Cut(s, ":")
	if !ok {
		return 0, false
	}
	h, err1 := strconv.Atoi(hStr)
	m, err2 := strconv.Atoi(mStr)
	if err1 != nil || err2 != nil || h < 0 || h > 23 || m < 0 || m > 59 {
		return 0, false
	}
	return h*60 + m, true
}

// BackoffCap returns the maximum backoff duration for loop's fastest schedule (capped at 1h).
func BackoffCap(loop config.LoopSpec) time.Duration {
	if len(loop.Schedules) == 0 {
		return time.Duration(BackoffMaxSecs) * time.Second
	}
	minInterval := time.Duration(BackoffMaxSecs) * time.Second
	for _, sc := range loop.Schedules {
		if sc.Every > 0 && sc.Every < minInterval {
			minInterval = sc.Every
		}
	}
	return max(15*time.Second, min(time.Duration(BackoffMaxSecs)*time.Second, minInterval))
}

// BackoffRemaining computes remaining deterministic backoff duration from lastEndISO.
func BackoffRemaining(lastEndISO string, failCount int, capDur time.Duration, now time.Time) time.Duration {
	if failCount <= 0 || lastEndISO == "" {
		return 0
	}
	end, ok := model.ParseISOUTC(lastEndISO)
	if !ok {
		return 0
	}
	capSecs := capDur.Seconds()
	if capSecs <= 0 {
		capSecs = BackoffMaxSecs
	}
	secs := min(capSecs, math.Pow(2, float64(min(failCount-1, 10)))*BackoffBaseSecs)
	rem := end.Add(time.Duration(secs * float64(time.Second))).Sub(now.UTC())
	if rem <= 0 {
		return 0
	}
	return rem
}

// JitteredBackoff applies ±20% jitter to a backoff duration for live watch scheduling.
func JitteredBackoff(base time.Duration) time.Duration {
	if base <= 0 {
		return 0
	}
	factor := 0.8 + rand.Float64()*0.4 //nolint:gosec // non-security retry jitter
	return time.Duration(float64(base) * factor)
}

// ScheduleBackoffRemaining returns remaining backoff duration for scheduled triggers,
// covering both consecutive failures and deferred (exit 75) runs.
func ScheduleBackoffRemaining(loop config.LoopSpec, st *state.LoopState, now time.Time) time.Duration {
	if st == nil {
		return 0
	}
	capDur := BackoffCap(loop)
	failRem := BackoffRemaining(st.LastScheduleEnd, st.ScheduleFailures, capDur, now)
	if st.Status != "deferred" {
		return failRem
	}
	endISO := st.LastScheduleEnd
	if endISO == "" {
		endISO = st.LastEnd
	}
	defRem := BackoffRemaining(endISO, max(1, st.DeferredCount), capDur, now)
	return max(failRem, defRem)
}

// EventBackoffRemaining returns remaining backoff duration for event triggers,
// covering both consecutive failures and deferred (exit 75) runs.
func EventBackoffRemaining(loop config.LoopSpec, st *state.LoopState, now time.Time) time.Duration {
	if st == nil {
		return 0
	}
	capDur := BackoffCap(loop)
	failRem := BackoffRemaining(st.LastEventEnd, st.EventFailures, capDur, now)
	if st.Status != "deferred" {
		return failRem
	}
	endISO := st.LastEventEnd
	if endISO == "" {
		endISO = st.LastEnd
	}
	defRem := BackoffRemaining(endISO, max(1, st.DeferredCount), capDur, now)
	return max(failRem, defRem)
}

// DueSchedules evaluates all schedule triggers on loop at now, honoring active_hours,
// max_delay, schedule_last dedupe keys, and exponential schedule/deferred backoff.
func DueSchedules(loop config.LoopSpec, st *state.LoopState, now time.Time, loc *time.Location) []config.ScheduleTrigger {
	if !loop.Enabled || !loop.HasSchedule() || st.IsPaused(now) {
		return nil
	}
	if ScheduleBackoffRemaining(loop, st, now) > 0 {
		return nil
	}
	return dueSchedulesNoBackoff(loop, st, now, loc)
}

// DueSchedulesIgnoreBackoff evaluates all due schedule triggers on loop at now
// while bypassing failure/deferred backoff (used by SIGUSR1 recovery sweeps).
func DueSchedulesIgnoreBackoff(loop config.LoopSpec, st *state.LoopState, now time.Time, loc *time.Location) []config.ScheduleTrigger {
	if !loop.Enabled || !loop.HasSchedule() || st.IsPaused(now) {
		return nil
	}
	return dueSchedulesNoBackoff(loop, st, now, loc)
}

func dueSchedulesNoBackoff(loop config.LoopSpec, st *state.LoopState, now time.Time, loc *time.Location) []config.ScheduleTrigger {
	var due []config.ScheduleTrigger
	for _, sc := range loop.Schedules {
		if scheduleTriggerDue(sc, st, now, loc) {
			due = append(due, sc)
		}
	}
	return due
}

// ScheduleKey returns the canonical persistence key for sc inside LoopState.ScheduleLast.
func ScheduleKey(sc config.ScheduleTrigger) string {
	if sc.Name != "" {
		return sc.Name
	}
	return sc.Raw
}

// LegacyScheduleKey returns the pre-v41 schedule_last persistence key for migration cleanup.
func LegacyScheduleKey(sc config.ScheduleTrigger) string {
	if sc.Every > 0 {
		return "every:" + strconv.FormatInt(int64(sc.Every/time.Second), 10)
	}
	if sc.Cron != "" {
		return "cron:" + sc.Cron
	}
	return ""
}

func cronForTrigger(sc config.ScheduleTrigger) (*cronexpr.Expr, error) {
	if sc.Parsed != nil {
		return sc.Parsed, nil
	}
	return cronexpr.Parse(sc.Cron)
}

func scheduleTriggerDue(sc config.ScheduleTrigger, st *state.LoopState, now time.Time, loc *time.Location) bool {
	if !InActiveHours(sc.ActiveHours, now, loc) {
		return false
	}
	lastISO := scheduleLastISO(sc, st)
	if sc.Every > 0 {
		if lastISO == "" {
			return true
		}
		last, ok := model.ParseISOUTC(lastISO)
		if !ok {
			return true
		}
		return now.UTC().Sub(last) >= sc.Every
	}
	expr, err := cronForTrigger(sc)
	if err != nil {
		return false
	}
	prev, ok := expr.PrevMatch(now, loc)
	if !ok {
		return false
	}
	if sc.MaxDelay > 0 && now.UTC().Sub(prev) > sc.MaxDelay {
		return false
	}
	if lastISO == "" {
		return true
	}
	last, ok := model.ParseISOUTC(lastISO)
	if !ok {
		return true
	}
	return prev.After(last)
}

// ComputeWindow returns (BF_START, BF_END) UTC RFC3339 strings for a loop run.
func ComputeWindow(loop config.LoopSpec, sched *config.ScheduleTrigger, st *state.LoopState, now time.Time) (startISO, endISO string) {
	end := now.UTC()
	backfill := loop.Window.Backfill
	overlap := loop.Window.Overlap
	if sched != nil {
		if sched.HasBackfill {
			backfill = sched.Backfill
		}
		if sched.HasOverlap {
			overlap = sched.Overlap
		}
	}
	if backfill <= 0 {
		backfill = 24 * time.Hour
	}
	start := end.Add(-backfill)
	if st != nil && st.LastSuccess != "" {
		if ls, ok := model.ParseISOUTC(st.LastSuccess); ok && ls.Before(end) {
			candidate := ls.Add(-overlap)
			if candidate.After(start) {
				start = candidate
			}
		}
	}
	return start.Format(time.RFC3339), end.Format(time.RFC3339)
}

// IsScheduleOverdue reports whether an enabled, unpaused scheduled loop fell
// past max(2*every, every+5m) or past a cron match by max(max_delay, 5m) without succeeding.
func IsScheduleOverdue(loop config.LoopSpec, st *state.LoopState, now time.Time, loc *time.Location) bool {
	if !loop.Enabled || !loop.HasSchedule() || st.IsPaused(now) {
		return false
	}
	for _, sc := range loop.Schedules {
		if scheduleTriggerOverdue(sc, st, now, loc) {
			return true
		}
	}
	return false
}

func scheduleTriggerOverdue(sc config.ScheduleTrigger, st *state.LoopState, now time.Time, loc *time.Location) bool {
	if !InActiveHours(sc.ActiveHours, now, loc) {
		return false
	}
	lastISO := scheduleLastISO(sc, st)
	if sc.Every > 0 {
		if lastISO == "" {
			return false
		}
		last, ok := model.ParseISOUTC(lastISO)
		return ok && now.UTC().Sub(last) > max(2*sc.Every, sc.Every+5*time.Minute)
	}
	expr, err := cronForTrigger(sc)
	if err != nil {
		return false
	}
	prev, ok := expr.PrevMatch(now, loc)
	if !ok || now.UTC().Sub(prev) <= max(sc.MaxDelay, 5*time.Minute) {
		return false
	}
	if lastISO == "" {
		return sc.MaxDelay == 0
	}
	last, ok := model.ParseISOUTC(lastISO)
	return ok && prev.After(last)
}

func scheduleLastISO(sc config.ScheduleTrigger, st *state.LoopState) string {
	if st == nil {
		return ""
	}
	if st.ScheduleLast != nil {
		if v := st.ScheduleLast[ScheduleKey(sc)]; v != "" {
			return v
		}
		if legacy := LegacyScheduleKey(sc); legacy != "" {
			if v := st.ScheduleLast[legacy]; v != "" {
				return v
			}
		}
	}
	if len(st.ScheduleLast) == 0 {
		return st.LastScheduled
	}
	return ""
}

// IsDeferredOverdue reports whether an event-only or daemon loop stayed deferred past grace.
func IsDeferredOverdue(loop config.LoopSpec, st *state.LoopState, now time.Time) bool {
	if st == nil || st.Status != "deferred" || loop.HasSchedule() || st.DeferredSince == "" {
		return false
	}
	since, ok := model.ParseISOUTC(st.DeferredSince)
	if !ok {
		return false
	}
	limit := DeferredEventOverdue
	if loop.Mode == "daemon" {
		limit = DeferredDaemonOverdue
	}
	return now.UTC().Sub(since) >= limit
}
