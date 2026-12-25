package model

import (
	"fmt"
	"math"
	"regexp"
	"strconv"
	"strings"
	"time"
)

var (
	// DurationRe validates explicit positive duration strings (e.g. "30s", "1h30m", "7d").
	DurationRe     = regexp.MustCompile(`^(?:[0-9]+(?:s|m|h|d|w|y))+$`)
	durationPartRe = regexp.MustCompile(`([0-9]+)(s|m|h|d|w|y)`)
)

var durationUnits = map[string]int64{
	"s": 1,
	"m": 60,
	"h": 3600,
	"d": 86400,
	"w": 604800,
	"y": 31_557_600,
}

const maxDurationSecs = math.MaxInt64 / int64(time.Second)

// ParseDurationSeconds parses an explicit duration string into whole seconds.
// Bare "0" or "0s" is permitted only when allowZero is true.
func ParseDurationSeconds(raw, label string, allowZero bool) (int64, error) {
	if raw == "" || len(raw) > 32 {
		return 0, NewUsageError(label + " requires an explicit duration (e.g. 30s, 5m, 1h, 7d)")
	}
	if raw == "0" {
		if allowZero {
			return 0, nil
		}
		return 0, NewUsageError(label + " must be greater than 0")
	}
	if !DurationRe.MatchString(raw) {
		return 0, NewUsageError(fmt.Sprintf("%s requires explicit duration units (s, m, h, d, w, y): %q", label, raw))
	}
	var total int64
	for _, m := range durationPartRe.FindAllStringSubmatch(raw, -1) {
		n, err := strconv.ParseInt(m[1], 10, 64)
		if err != nil {
			return 0, NewUsageError(fmt.Sprintf("%s duration overflow: %q", label, raw))
		}
		unit := durationUnits[m[2]]
		if unit > 0 && n > maxDurationSecs/unit {
			return 0, NewUsageError(fmt.Sprintf("%s duration overflow: %q", label, raw))
		}
		part := n * unit
		if part > maxDurationSecs-total {
			return 0, NewUsageError(fmt.Sprintf("%s duration overflow: %q", label, raw))
		}
		total += part
	}
	if total == 0 && !allowZero {
		return 0, NewUsageError(label + " must be greater than 0")
	}
	return total, nil
}

// ParseDuration wraps ParseDurationSeconds returning a non-overflowing time.Duration.
func ParseDuration(raw, label string, allowZero bool) (time.Duration, error) {
	secs, err := ParseDurationSeconds(raw, label, allowZero)
	if err != nil {
		return 0, err
	}
	if secs < 0 || secs > maxDurationSecs {
		return 0, NewUsageError(fmt.Sprintf("%s duration overflow: %q", label, raw))
	}
	return time.Duration(secs) * time.Second, nil
}

// FormatCoarseDuration renders a compact human duration (e.g. "5s", "12m", "3h", "4d").
func FormatCoarseDuration(d time.Duration) string {
	secs := max(int64(d/time.Second), 0)
	switch {
	case secs < 60:
		return fmt.Sprintf("%ds", secs)
	case secs < 3600:
		return fmt.Sprintf("%dm", secs/60)
	case secs < 86400:
		return fmt.Sprintf("%dh", secs/3600)
	default:
		return fmt.Sprintf("%dd", secs/86400)
	}
}

// NormalizeDate validates a calendar YYYY-MM-DD date (excluding sentinel 0001-01-01 / 9999-12-31).
func NormalizeDate(value, label string) (string, error) {
	if len(value) != 10 {
		return "", NewRuntimeError("invalid_date", label+" requires YYYY-MM-DD", nil)
	}
	t, err := time.Parse("2006-01-02", value)
	if err != nil || t.Format("2006-01-02") != value || value == "0001-01-01" || value == "9999-12-31" {
		return "", NewRuntimeError("invalid_date", label+" requires YYYY-MM-DD", err)
	}
	return value, nil
}

// NormalizeTime validates an ISO 8601 / RFC 3339 timestamp with timezone and returns UTC Z (seconds).
func NormalizeTime(value, label string) (string, error) {
	t, ok := parseAwareISO(value)
	if !ok {
		return "", NewRuntimeError("invalid_time", label+" requires an ISO 8601 timestamp with timezone", nil)
	}
	return t.UTC().Format("2006-01-02T15:04:05Z"), nil
}

// NormalizeISODateOrTime validates either YYYY-MM-DD or a timezone-aware ISO 8601 timestamp.
func NormalizeISODateOrTime(value, label string) (string, error) {
	if len(value) == 10 {
		return NormalizeDate(value, label)
	}
	return NormalizeTime(value, label)
}

// ValidateStaleAfter validates stale_after as an explicit duration (<= 32 chars, <= 10y) or ISO date/timestamp.
func ValidateStaleAfter(value, label string) (string, error) {
	if value == "" {
		return "", NewRuntimeError("invalid_stale_after", label+" must be an explicit duration (e.g. 90d) or ISO date", nil)
	}
	if len(value) <= 32 && DurationRe.MatchString(value) {
		secs, err := ParseDurationSeconds(value, label, false)
		if err != nil {
			return "", err
		}
		if secs > 315_576_000 {
			return "", NewRuntimeError("invalid_stale_after", label+" exceeds 10y limit", nil)
		}
		return value, nil
	}
	return NormalizeISODateOrTime(value, label)
}

// ParseISOUTC parses a timezone-aware ISO 8601 timestamp.
func ParseISOUTC(raw string) (time.Time, bool) {
	if raw == "" {
		return time.Time{}, false
	}
	return parseAwareISO(raw)
}

func parseAwareISO(raw string) (time.Time, bool) {
	norm := strings.Replace(raw, " ", "T", 1)
	if len(norm) == 10 {
		return time.Time{}, false
	}
	for _, layout := range []string{time.RFC3339Nano, time.RFC3339} {
		if t, err := time.Parse(layout, norm); err == nil {
			return t.UTC(), true
		}
	}
	return time.Time{}, false
}

// NowUTC returns t (or time.Now()) formatted as RFC 3339 UTC seconds with Z.
func NowUTC(t time.Time) string {
	if t.IsZero() {
		t = time.Now()
	}
	return t.UTC().Format("2006-01-02T15:04:05Z")
}

// TSKey returns a lexicographically sortable UTC ISO key with microsecond precision.
// Date-only values map to start-of-day when startOfDay is true, else end-of-day UTC.
func TSKey(raw string, startOfDay bool) string {
	if raw == "" {
		return ""
	}
	if len(raw) == 10 {
		if _, err := time.Parse("2006-01-02", raw); err == nil {
			if startOfDay {
				return raw + "T00:00:00.000000+00:00"
			}
			return raw + "T23:59:59.999999+00:00"
		}
		return raw
	}
	if t, ok := parseAwareISO(raw); ok {
		return t.UTC().Format("2006-01-02T15:04:05.000000+00:00")
	}
	return raw
}
