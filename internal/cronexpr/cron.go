// Package cronexpr parses 5-field POSIX cron expressions and @macros and
// computes the most recent UTC matching instant in an IANA location.
package cronexpr

import (
	"fmt"
	"strconv"
	"strings"
	"time"
)

const cronSearchMaxYears = 8

var cronMacros = map[string]string{
	"@yearly":   "0 0 1 1 *",
	"@annually": "0 0 1 1 *",
	"@monthly":  "0 0 1 * *",
	"@weekly":   "0 0 * * 0",
	"@daily":    "0 0 * * *",
	"@midnight": "0 0 * * *",
	"@hourly":   "0 * * * *",
}

var (
	cronMonthNames = map[string]int{
		"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
		"jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
	}
	cronDowNames = map[string]int{
		"sun": 0, "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6,
	}
)

// Expr holds parsed 5-field POSIX cron bitsets.
type Expr struct {
	mins   [60]bool
	hours  [24]bool
	doms   [32]bool
	months [13]bool
	dows   [7]bool
	domAny bool
	dowAny bool
}

// Parse parses a 5-field POSIX cron expression or @macro.
func Parse(raw string) (*Expr, error) {
	expr := strings.TrimSpace(strings.ToLower(raw))
	if macro, ok := cronMacros[expr]; ok {
		expr = macro
	}
	fields := strings.Fields(expr)
	if len(fields) != 5 {
		return nil, fmt.Errorf("invalid cron expression %q: expected 5 fields", raw)
	}
	mins, _, err := parseField(fields[0], 0, 59, nil)
	if err != nil {
		return nil, fmt.Errorf("cron minute %q: %w", fields[0], err)
	}
	hours, _, err := parseField(fields[1], 0, 23, nil)
	if err != nil {
		return nil, fmt.Errorf("cron hour %q: %w", fields[1], err)
	}
	doms, domAny, err := parseField(fields[2], 1, 31, nil)
	if err != nil {
		return nil, fmt.Errorf("cron dom %q: %w", fields[2], err)
	}
	months, _, err := parseField(fields[3], 1, 12, cronMonthNames)
	if err != nil {
		return nil, fmt.Errorf("cron month %q: %w", fields[3], err)
	}
	dows, dowAny, err := parseField(fields[4], 0, 7, cronDowNames)
	if err != nil {
		return nil, fmt.Errorf("cron dow %q: %w", fields[4], err)
	}
	if dows[7] {
		dows[0] = true
		delete(dows, 7)
	}
	out := &Expr{domAny: domAny, dowAny: dowAny}
	for v := range mins {
		out.mins[v] = true
	}
	for v := range hours {
		out.hours[v] = true
	}
	for v := range doms {
		out.doms[v] = true
	}
	for v := range months {
		out.months[v] = true
	}
	for v := range dows {
		out.dows[v] = true
	}
	return out, nil
}

func parseField(field string, lo, hi int, names map[string]int) (values map[int]bool, isAny bool, err error) {
	values = map[int]bool{}
	if field == "*" {
		for i := lo; i <= hi; i++ {
			values[i] = true
		}
		return values, true, nil
	}
	for part := range strings.SplitSeq(field, ",") {
		if err := addPart(part, lo, hi, names, values); err != nil {
			return nil, false, err
		}
	}
	if len(values) == 0 {
		return nil, false, fmt.Errorf("empty field %q", field)
	}
	return values, false, nil
}

func addPart(part string, lo, hi int, names map[string]int, out map[int]bool) error {
	base, stepStr, hasStep := strings.Cut(part, "/")
	step := 1
	if hasStep {
		n, err := strconv.Atoi(stepStr)
		if err != nil || n <= 0 {
			return fmt.Errorf("invalid step %q", stepStr)
		}
		step = n
	}
	start, end, err := parseBounds(base, lo, hi, names, hasStep)
	if err != nil {
		return err
	}
	for v := start; v <= end; v += step {
		out[v] = true
	}
	return nil
}

func parseBounds(base string, lo, hi int, names map[string]int, hasStep bool) (start, end int, err error) {
	if base == "*" {
		return lo, hi, nil
	}
	if a, b, isRange := strings.Cut(base, "-"); isRange {
		start, err = parseAtom(a, lo, hi, names)
		if err != nil {
			return 0, 0, err
		}
		end, err = parseAtom(b, lo, hi, names)
		if err != nil || start > end {
			return 0, 0, fmt.Errorf("invalid range %q", base)
		}
		return start, end, nil
	}
	start, err = parseAtom(base, lo, hi, names)
	if err != nil {
		return 0, 0, err
	}
	if hasStep {
		return start, hi, nil
	}
	return start, start, nil
}

func parseAtom(tok string, lo, hi int, names map[string]int) (int, error) {
	if names != nil {
		if v, ok := names[tok]; ok {
			return v, nil
		}
	}
	n, err := strconv.Atoi(tok)
	if err != nil || n < lo || n > hi {
		return 0, fmt.Errorf("value %q out of bounds [%d..%d]", tok, lo, hi)
	}
	return n, nil
}

// Matches reports whether t (evaluated in its own Location) matches the cron expression.
func (c *Expr) Matches(t time.Time) bool {
	if !c.months[int(t.Month())] || !c.hours[t.Hour()] || !c.mins[t.Minute()] {
		return false
	}
	return c.dayMatches(t.Day(), int(t.Weekday()))
}

// PrevMatch returns the most recent UTC instant <= now matching the cron expression in loc.
// Jumps backward across non-matching months, days, hours, and minutes while remaining
// accurate across DST fall-back and spring-forward transitions.
func (c *Expr) PrevMatch(now time.Time, loc *time.Location) (time.Time, bool) {
	if loc == nil {
		loc = time.UTC
	}
	cur := now.UTC().Truncate(time.Minute)
	minTime := cur.AddDate(-cronSearchMaxYears, 0, 0)

	for !cur.Before(minTime) {
		local := cur.In(loc)
		if next, jumped := c.jumpBackwardUnit(cur, local, loc); jumped {
			cur = next
			continue
		}
		if c.mins[local.Minute()] {
			return cur, true
		}
		if cand, ok := c.prevMatchingMinute(cur, local, loc); ok {
			return cand, true
		}
		cur = rewindHour(cur, local, loc)
	}
	return time.Time{}, false
}

// NextMatch returns the earliest UTC instant strictly after the given time matching the cron expression in loc.
// Jumps forward across non-matching months, days, hours, and minutes while remaining
// accurate across DST spring-forward and fall-back transitions.
func (c *Expr) NextMatch(after time.Time, loc *time.Location) (time.Time, bool) {
	if loc == nil {
		loc = time.UTC
	}
	cur := after.UTC().Truncate(time.Minute).Add(time.Minute)
	maxTime := cur.AddDate(cronSearchMaxYears, 0, 0)

	for !cur.After(maxTime) {
		local := cur.In(loc)
		if next, jumped := c.jumpForwardUnit(cur, local, loc); jumped {
			cur = next
			continue
		}
		if c.mins[local.Minute()] {
			return cur, true
		}
		if cand, ok := c.nextMatchingMinute(cur, local, loc); ok {
			return cand, true
		}
		cur = advanceHour(cur, local, loc)
	}
	return time.Time{}, false
}

func (c *Expr) dayMatches(dom, dow int) bool {
	domOK := c.doms[dom]
	dowOK := c.dows[dow]
	if c.domAny && c.dowAny {
		return true
	}
	if c.domAny {
		return dowOK
	}
	if c.dowAny {
		return domOK
	}
	return domOK || dowOK
}

func (c *Expr) jumpBackwardUnit(cur, local time.Time, loc *time.Location) (time.Time, bool) {
	if !c.months[int(local.Month())] {
		firstOfMonth := time.Date(local.Year(), local.Month(), 1, 0, 0, 0, 0, loc)
		return stepBackBefore(cur, firstOfMonth), true
	}
	if !c.dayMatches(local.Day(), int(local.Weekday())) {
		startOfDay := time.Date(local.Year(), local.Month(), local.Day(), 0, 0, 0, 0, loc)
		return stepBackBefore(cur, startOfDay), true
	}
	if !c.hours[local.Hour()] {
		return rewindHour(cur, local, loc), true
	}
	return time.Time{}, false
}

func rewindHour(cur, local time.Time, loc *time.Location) time.Time {
	step := time.Duration(local.Minute()+1) * time.Minute
	cand := cur.Add(-step)
	_, o1 := local.Zone()
	if _, o2 := cand.In(loc).Zone(); o1 != o2 {
		short := min(step, 15*time.Minute)
		cand = cur.Add(-short)
		if _, o3 := cand.In(loc).Zone(); o1 != o3 {
			return cur.Add(-time.Minute)
		}
		return cand
	}
	return cand
}

func stepBackBefore(cur, boundary time.Time) time.Time {
	next := boundary.Add(-time.Minute).UTC().Truncate(time.Minute)
	if !next.Before(cur) {
		return cur.Add(-time.Hour)
	}
	return next
}

func (c *Expr) jumpForwardUnit(cur, local time.Time, loc *time.Location) (time.Time, bool) {
	if !c.months[int(local.Month())] {
		firstNextMonth := time.Date(local.Year(), local.Month()+1, 1, 0, 0, 0, 0, loc)
		return stepForwardAfter(cur, firstNextMonth), true
	}
	if !c.dayMatches(local.Day(), int(local.Weekday())) {
		startNextDay := time.Date(local.Year(), local.Month(), local.Day()+1, 0, 0, 0, 0, loc)
		return stepForwardAfter(cur, startNextDay), true
	}
	if !c.hours[local.Hour()] {
		return advanceHour(cur, local, loc), true
	}
	return time.Time{}, false
}

func advanceHour(cur, local time.Time, loc *time.Location) time.Time {
	step := time.Duration(60-local.Minute()) * time.Minute
	cand := cur.Add(step)
	_, o1 := local.Zone()
	if _, o2 := cand.In(loc).Zone(); o1 != o2 {
		short := min(step, 15*time.Minute)
		cand = cur.Add(short)
		if _, o3 := cand.In(loc).Zone(); o1 != o3 {
			return cur.Add(time.Minute)
		}
		return cand
	}
	return cand
}

func stepForwardAfter(cur, boundary time.Time) time.Time {
	next := boundary.UTC().Truncate(time.Minute)
	if !next.After(cur) {
		return cur.Add(time.Hour)
	}
	return next
}

func (c *Expr) nextMatchingMinute(cur, local time.Time, loc *time.Location) (time.Time, bool) {
	_, o1 := local.Zone()
	for m := local.Minute() + 1; m < 60; m++ {
		if !c.mins[m] {
			continue
		}
		cand := cur.Add(time.Duration(m-local.Minute()) * time.Minute)
		candLocal := cand.In(loc)
		if _, o2 := candLocal.Zone(); o1 != o2 {
			return time.Time{}, false
		}
		if c.Matches(candLocal) {
			return cand, true
		}
	}
	return time.Time{}, false
}

func (c *Expr) prevMatchingMinute(cur, local time.Time, loc *time.Location) (time.Time, bool) {
	_, o1 := local.Zone()
	for m := local.Minute() - 1; m >= 0; m-- {
		if !c.mins[m] {
			continue
		}
		cand := cur.Add(-time.Duration(local.Minute()-m) * time.Minute)
		candLocal := cand.In(loc)
		if _, o2 := candLocal.Zone(); o1 != o2 {
			return time.Time{}, false
		}
		if c.Matches(candLocal) {
			return cand, true
		}
	}
	return time.Time{}, false
}
