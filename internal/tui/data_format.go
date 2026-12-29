package tui

import (
	"cmp"
	"fmt"
	"slices"
	"strconv"
	"strings"
	"time"
	"unicode"

	"golang.org/x/text/width"

	"github.com/fmind/brain-framework/v45/internal/health"
	"github.com/fmind/brain-framework/v45/internal/model"
	"github.com/fmind/brain-framework/v45/internal/render"
	"github.com/fmind/brain-framework/v45/internal/state"
)

func normalizeLogs(raw []state.LogEntry, redactor *model.Redactor) (items []LogItem, loops []string) {
	items = make([]LogItem, 0, len(raw))
	loopSet := map[string]bool{}
	seenKeys := make(map[string]int, len(raw))
	for _, rawEntry := range slices.Backward(raw) {
		entry := rawEntry.Redact(redactor)
		ts := render.SanitizeLine(entry.EffectiveTime())
		loopName := render.SanitizeLine(entry.Loop)
		if loopName != "" {
			loopSet[loopName] = true
		}
		runID := render.SanitizeLine(entry.EffectiveRunID())
		isErr := entry.IsError()
		sev := strings.ToUpper(render.SanitizeLine(entry.Severity))
		if sev == "" {
			if isErr {
				sev = "ERROR"
			} else {
				sev = "INFO"
			}
		}
		msg := render.SanitizeLine(entry.Message)
		preview := firstNonEmpty(
			render.SanitizeLine(entry.Error),
			render.SanitizeLine(entry.Stderr),
			msg,
		)
		exitCode, hasExit := 0, false
		if entry.ExitCode != nil {
			exitCode, hasExit = *entry.ExitCode, true
		}
		durMs, hasDur := 0, false
		if entry.DurationMs != nil {
			durMs, hasDur = *entry.DurationMs, true
		}
		baseKey := fmt.Sprintf("%s:%s:%s:%s", ts, loopName, runID, msg)
		seenKeys[baseKey]++
		key := baseKey
		if seenKeys[baseKey] > 1 {
			key = fmt.Sprintf("%s#%d", baseKey, seenKeys[baseKey])
		}
		items = append(items, LogItem{
			Key:        key,
			Time:       ts,
			Clock:      clockPart(ts),
			Loop:       loopName,
			RunID:      runID,
			Severity:   sev,
			IsError:    isErr,
			ExitCode:   exitCode,
			HasExit:    hasExit,
			DurationMs: durMs,
			HasDur:     hasDur,
			Message:    msg,
			Preview:    preview,
			prettyObj:  entry,
			SearchBlob: strings.ToLower(strings.Join([]string{loopName, runID, sev, msg, preview}, " ")),
		})
	}
	slices.SortStableFunc(items, func(a, b LogItem) int {
		return cmp.Compare(model.TSKey(b.Time, true), model.TSKey(a.Time, true))
	})
	return items, sortedKeys(loopSet)
}

func normalizeSources(raw []health.SourceCount) []SourceItem {
	out := make([]SourceItem, 0, len(raw))
	for _, sc := range raw {
		out = append(out, SourceItem{
			Source:  render.SanitizeLine(sc.Source),
			Records: sc.Records,
		})
	}
	slices.SortFunc(out, func(a, b SourceItem) int {
		return cmp.Or(cmp.Compare(b.Records, a.Records), cmp.Compare(a.Source, b.Source))
	})
	return out
}

// FilterLoops applies search, state, group, mode, and pool filters.
func FilterLoops(rows []LoopItem, search, stateFilter, groupFilter, modeFilter, poolFilter string) []LoopItem {
	needle := strings.ToLower(strings.TrimSpace(search))
	out := make([]LoopItem, 0, len(rows))
	for _, r := range rows {
		if !matchesLoopState(r, stateFilter) {
			continue
		}
		if groupFilter != "" && groupFilter != "all" && r.Group != groupFilter {
			continue
		}
		if modeFilter != "" && modeFilter != "all" && r.Mode != modeFilter {
			continue
		}
		if poolFilter != "" && poolFilter != "all" && r.Pool != poolFilter {
			continue
		}
		if needle != "" && !strings.Contains(r.SearchBlob, needle) {
			continue
		}
		out = append(out, r)
	}
	return out
}

func matchesLoopState(r LoopItem, stateFilter string) bool {
	switch stateFilter {
	case "attention":
		return r.PrimaryReason != ""
	case "running":
		return r.Enabled && r.RawStatus == "running"
	case "ok":
		return r.Enabled && r.PrimaryReason == "" && r.RawStatus == "ok"
	case "paused":
		return r.Paused
	case "idle":
		return r.Enabled && r.PrimaryReason == "" && r.RawStatus == "idle"
	case "disabled":
		return !r.Enabled
	default:
		return true
	}
}

// SortLoops returns a newly ordered copy of rows according to sortKey and reverse.
func SortLoops(rows []LoopItem, sortKey string, reverse bool) []LoopItem {
	out := slices.Clone(rows)
	slices.SortStableFunc(out, func(a, b LoopItem) int {
		order := compareLoops(a, b, sortKey)
		if order == 0 {
			order = strings.Compare(a.Name, b.Name)
		}
		if reverse {
			return -order
		}
		return order
	})
	return out
}

func compareLoops(a, b LoopItem, sortKey string) int {
	switch sortKey {
	case "name":
		return strings.Compare(a.Name, b.Name)
	case "recent":
		return cmp.Compare(isoEpoch(b.WhenTS), isoEpoch(a.WhenTS))
	case "duration":
		return cmp.Compare(b.DurationMs, a.DurationMs)
	case "failures":
		if c := cmp.Compare(b.ConsecutiveFailures, a.ConsecutiveFailures); c != 0 {
			return c
		}
		return cmp.Compare(b.Failures, a.Failures)
	default: // "urgency"
		return cmp.Compare(loopUrgencyRank(a), loopUrgencyRank(b))
	}
}

func loopUrgencyRank(r LoopItem) int {
	if !r.Enabled {
		return urgencyRank["disabled"]
	}
	if r.Paused {
		return urgencyRank["paused"]
	}
	if r.PrimaryReason != "" {
		if rk, ok := urgencyRank[r.PrimaryReason]; ok {
			return rk
		}
		return 5
	}
	if rk, ok := urgencyRank[r.RawStatus]; ok {
		return rk
	}
	return urgencyRank["idle"]
}

// FilterEvents applies search, kind, and source filters to events.
func FilterEvents(items []EventItem, search, kindFilter, sourceFilter string) []EventItem {
	needle := strings.ToLower(strings.TrimSpace(search))
	out := make([]EventItem, 0, len(items))
	for _, it := range items {
		if kindFilter != "" && kindFilter != "all" && it.Kind != kindFilter {
			continue
		}
		if sourceFilter != "" && sourceFilter != "all" && it.Source != sourceFilter {
			continue
		}
		if needle != "" && !strings.Contains(it.SearchBlob, needle) {
			continue
		}
		out = append(out, it)
	}
	return out
}

// FilterLogs applies search, loop, and errors-only filters to logs.
func FilterLogs(items []LogItem, search, loopFilter string, errorsOnly bool) []LogItem {
	needle := strings.ToLower(strings.TrimSpace(search))
	out := make([]LogItem, 0, len(items))
	for _, it := range items {
		if errorsOnly && !it.IsError {
			continue
		}
		if loopFilter != "" && loopFilter != "all" && it.Loop != loopFilter {
			continue
		}
		if needle != "" && !strings.Contains(it.SearchBlob, needle) {
			continue
		}
		out = append(out, it)
	}
	return out
}

// SortEvents returns a newly ordered copy of items according to sortKey and reverse.
func SortEvents(items []EventItem, sortKey string, reverse bool) []EventItem {
	out := slices.Clone(items)
	slices.SortStableFunc(out, func(a, b EventItem) int {
		order := compareEvents(a, b, sortKey)
		if reverse {
			return -order
		}
		return order
	})
	return out
}

func compareEvents(a, b EventItem, sortKey string) int {
	recent := cmp.Or(cmp.Compare(b.Seq, a.Seq), cmp.Compare(isoEpoch(b.Time), isoEpoch(a.Time)))
	switch sortKey {
	case "kind":
		return cmp.Or(strings.Compare(a.Kind, b.Kind), recent)
	case "source":
		return cmp.Or(strings.Compare(a.Source, b.Source), recent)
	default: // "recent"
		return recent
	}
}

// SortLogs returns a newly ordered copy of items according to sortKey and reverse.
func SortLogs(items []LogItem, sortKey string, reverse bool) []LogItem {
	out := slices.Clone(items)
	slices.SortStableFunc(out, func(a, b LogItem) int {
		order := compareLogs(a, b, sortKey)
		if reverse {
			return -order
		}
		return order
	})
	return out
}

func compareLogs(a, b LogItem, sortKey string) int {
	recent := cmp.Compare(model.TSKey(b.Time, true), model.TSKey(a.Time, true))
	switch sortKey {
	case "loop":
		return cmp.Or(strings.Compare(a.Loop, b.Loop), recent)
	case "severity":
		return cmp.Or(cmp.Compare(logSeverityRank(a), logSeverityRank(b)), recent)
	case "duration":
		return cmp.Or(cmp.Compare(logDurationSortVal(b), logDurationSortVal(a)), recent)
	default: // "recent"
		return recent
	}
}

func logSeverityRank(lg LogItem) int {
	if lg.IsError {
		return 0
	}
	switch lg.Severity {
	case "WARN":
		return 1
	case "INFO":
		return 2
	default:
		return 3
	}
}

func logDurationSortVal(lg LogItem) int {
	if !lg.HasDur {
		return -1
	}
	return lg.DurationMs
}

// SortSources returns a newly ordered copy of items according to sortKey and reverse.
func SortSources(items []SourceItem, sortKey string, reverse bool) []SourceItem {
	out := slices.Clone(items)
	slices.SortStableFunc(out, func(a, b SourceItem) int {
		var order int
		switch sortKey {
		case "name":
			order = strings.Compare(a.Source, b.Source)
		default: // "records"
			order = cmp.Or(cmp.Compare(b.Records, a.Records), strings.Compare(a.Source, b.Source))
		}
		if reverse {
			return -order
		}
		return order
	})
	return out
}

// FormatCoarseDuration formats whole seconds as compact Nd / Nh / Nm / Ns.
func FormatCoarseDuration(sec int64) string {
	if sec < 0 {
		sec = 0
	}
	switch {
	case sec >= 86400:
		return strconv.FormatInt(sec/86400, 10) + "d"
	case sec >= 3600:
		return strconv.FormatInt(sec/3600, 10) + "h"
	case sec >= 60:
		return strconv.FormatInt(sec/60, 10) + "m"
	default:
		return strconv.FormatInt(sec, 10) + "s"
	}
}

// FormatAge formats an ISO UTC timestamp relative to now (`5m ago`, `up 12s`, `now`, or `-`).
func FormatAge(rawISO string, now time.Time, live bool) string {
	ts, ok := model.ParseISOUTC(rawISO)
	if !ok {
		return "-"
	}
	sec := max(int64(0), int64(now.UTC().Sub(ts).Seconds()))
	if sec < 5 && !live {
		return "now"
	}
	dur := FormatCoarseDuration(sec)
	if live {
		return "up " + dur
	}
	return dur + " ago"
}

// FormatUntil formats a future ISO UTC timestamp as remaining duration (`12m left`).
func FormatUntil(rawISO string, now time.Time) string {
	ts, ok := model.ParseISOUTC(rawISO)
	if !ok {
		return ""
	}
	sec := max(int64(0), int64(ts.Sub(now.UTC()).Seconds()))
	return FormatCoarseDuration(sec) + " left"
}

// FormatMillis formats milliseconds cleanly (`450ms`, `1.2s`, `2m05s`, `6h38m`, `1d02h`, or `-`).
func FormatMillis(ms int) string {
	switch {
	case ms <= 0:
		return "-"
	case ms < 1000:
		return strconv.Itoa(ms) + "ms"
	case ms < 60_000:
		return fmt.Sprintf("%.1fs", float64(ms)/1000.0)
	case ms < 3_600_000:
		sec := ms / 1000
		return fmt.Sprintf("%dm%02ds", sec/60, sec%60)
	case ms < 86_400_000:
		sec := ms / 1000
		return fmt.Sprintf("%dh%02dm", sec/3600, (sec%3600)/60)
	default:
		sec := ms / 1000
		return fmt.Sprintf("%dd%02dh", sec/86400, (sec%86400)/3600)
	}
}

// compactTrigger trims redundant zero units inside Go duration strings after "every ".
func compactTrigger(raw string) string {
	if !strings.Contains(raw, "every ") {
		return raw
	}
	parts := strings.Split(raw, " · ")
	for i, part := range parts {
		rest, ok := strings.CutPrefix(part, "every ")
		if !ok {
			continue
		}
		if d, err := time.ParseDuration(rest); err == nil && d > 0 {
			parts[i] = "every " + compactDurationString(d)
		}
	}
	return strings.Join(parts, " · ")
}

func compactDurationString(d time.Duration) string {
	s := d.String()
	if strings.HasSuffix(s, "m0s") {
		s = strings.TrimSuffix(s, "0s")
	}
	if strings.HasSuffix(s, "h0m") {
		s = strings.TrimSuffix(s, "0m")
	}
	return s
}

// FormatCommaInt renders non-negative integers with ASCII comma thousands separators.
func FormatCommaInt(n int) string {
	s := strconv.Itoa(n)
	neg := strings.HasPrefix(s, "-")
	if neg {
		s = s[1:]
	}
	if len(s) <= 3 {
		if neg {
			return "-" + s
		}
		return s
	}
	var b strings.Builder
	if neg {
		b.WriteByte('-')
	}
	rem := len(s) % 3
	if rem > 0 {
		b.WriteString(s[:rem])
		b.WriteByte(',')
	}
	for i := rem; i < len(s); i += 3 {
		if i > rem {
			b.WriteByte(',')
		}
		b.WriteString(s[i : i+3])
	}
	return b.String()
}

// TruncateDisplay truncates plain single-line text to at most maxWidth visible columns,
// appending an ellipsis (`…`) when cut and counting East Asian wide runes accurately.
func TruncateDisplay(s string, maxWidth int) string {
	if maxWidth <= 0 {
		return ""
	}
	if stringDisplayWidth(s) <= maxWidth {
		return s
	}
	if maxWidth == 1 {
		return "…"
	}
	limit := maxWidth - 1
	var b strings.Builder
	col := 0
	for _, r := range s {
		rw := runeDisplayWidth(r)
		if col+rw > limit {
			break
		}
		b.WriteRune(r)
		col += rw
	}
	b.WriteRune('…')
	return b.String()
}

func stringDisplayWidth(s string) int {
	total := 0
	for _, r := range s {
		total += runeDisplayWidth(r)
	}
	return total
}

func runeDisplayWidth(r rune) int {
	if unicode.Is(unicode.Mn, r) || unicode.Is(unicode.Me, r) || unicode.Is(unicode.Cf, r) {
		return 0
	}
	switch width.LookupRune(r).Kind() {
	case width.EastAsianWide, width.EastAsianFullwidth:
		return 2
	default:
		return 1
	}
}

func padRight(s string, targetWidth int) string {
	cur := stringDisplayWidth(s)
	if cur >= targetWidth {
		return s
	}
	return s + strings.Repeat(" ", targetWidth-cur)
}

func padLeft(s string, targetWidth int) string {
	cur := stringDisplayWidth(s)
	if cur >= targetWidth {
		return s
	}
	return strings.Repeat(" ", targetWidth-cur) + s
}

func formatLastRunSummary(s *state.RunSummary) string {
	if s == nil || s.IsZero() {
		return ""
	}
	fields := []struct {
		name string
		val  *int
	}{
		{"added", s.Added},
		{"updated", s.Updated},
		{"removed", s.Removed},
		{"unchanged", s.Unchanged},
		{"records", s.Records},
		{"emitted", s.Emitted},
		{"written", s.Written},
		{"notes", s.Notes},
		{"ran", s.Ran},
		{"forgotten", s.Forgotten},
	}
	parts := make([]string, 0, len(fields))
	for _, f := range fields {
		if f.val != nil && *f.val > 0 {
			parts = append(parts, fmt.Sprintf("%s=%d", f.name, *f.val))
		}
	}
	return strings.Join(parts, " ")
}

func redactRunSummary(in *state.RunSummary, redactor *model.Redactor) *state.RunSummary {
	if in == nil || in.IsZero() {
		return nil
	}
	red := in.Redact(redactor)
	return &red
}

func formatPrettySafeJSON(v any) string {
	pretty, err := model.EncodeJSONPretty(v)
	if err != nil {
		return ""
	}
	return render.SanitizeText(string(pretty))
}

func redactMap(in map[string]any, redactor *model.Redactor) map[string]any { //allow:dynamic-map redacts schema-less event payload maps
	if len(in) == 0 {
		return nil
	}
	if safe, ok := redactor.RedactValue(in).(map[string]any); ok { //allow:dynamic-map redacts schema-less event payload maps
		return safe
	}
	return nil
}

func safeLine(redactor *model.Redactor, s string) string {
	if s == "" {
		return ""
	}
	return render.SanitizeLine(redactor.Redact(s))
}

func sanitizeSlice(in []string, redactor *model.Redactor) []string {
	if len(in) == 0 {
		return nil
	}
	out := make([]string, len(in))
	for i, s := range in {
		out[i] = safeLine(redactor, s)
	}
	return out
}

func sanitizeOrphans(o state.OrphanSet) state.OrphanSet {
	san := func(in []string) []string {
		if len(in) == 0 {
			return nil
		}
		out := make([]string, len(in))
		for i, s := range in {
			out[i] = render.SanitizeLine(s)
		}
		return out
	}
	return state.OrphanSet{
		States: san(o.States),
		Dirs:   san(o.Dirs),
		Locks:  san(o.Locks),
		Logs:   san(o.Logs),
	}
}

func sortedKeys(m map[string]bool) []string {
	if len(m) == 0 {
		return nil
	}
	out := make([]string, 0, len(m))
	for k := range m {
		out = append(out, k)
	}
	slices.Sort(out)
	return out
}

func clockPart(ts string) string {
	if len(ts) >= 19 && ts[10] == 'T' {
		return ts[11:19]
	}
	if len(ts) >= 8 {
		return ts[:8]
	}
	return ts
}

func isoEpoch(rawISO string) float64 {
	ts, ok := model.ParseISOUTC(rawISO)
	if !ok {
		return 0
	}
	return float64(ts.UnixNano()) / 1e9
}

func firstNonEmpty(vals ...string) string {
	for _, v := range vals {
		if v != "" {
			return v
		}
	}
	return ""
}

func cycleOption(options []string, current string) string {
	if len(options) == 0 {
		return current
	}
	idx := slices.Index(options, current)
	if idx < 0 {
		return options[0]
	}
	return options[(idx+1)%len(options)]
}
