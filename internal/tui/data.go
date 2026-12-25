package tui

import (
	"cmp"
	"encoding/json/v2"
	"fmt"
	"slices"
	"sort"
	"strconv"
	"strings"
	"time"
	"unicode"

	"golang.org/x/text/width"

	"github.com/fmind/brain-framework/v41/internal/model"
	"github.com/fmind/brain-framework/v41/internal/render"
	"github.com/fmind/brain-framework/v41/internal/retrieve"
	"github.com/fmind/brain-framework/v41/internal/runtime"
	"github.com/fmind/brain-framework/v41/internal/state"
)

// TabID identifies the active cockpit tab.
type TabID uint8

const (
	TabLoops TabID = iota
	TabEvents
	TabLogs
	TabHealth
)

const tabCount = 4

// Filter and sort option slices exposed for UI cycling and tests.
var (
	StateFilters = []string{"all", "attention", "running", "ok", "paused", "idle", "disabled"}
	ModeFilters  = []string{"all", "cycle", "daemon"}
	SortKeys     = []string{"urgency", "name", "recent", "duration", "failures"}
)

var urgencyRank = map[string]int{
	"failed":        0,
	"crashed":       1,
	"dead_lettered": 2,
	"events_missed": 3,
	"degraded":      4,
	"overdue":       5,
	"deferred":      6,
	"running":       7,
	"ok":            8,
	"paused":        9,
	"idle":          10,
	"disabled":      11,
}

// LoopItem is the pre-sanitized, read-only display model for one loop.
type LoopItem struct {
	Name                string
	Description         string
	Group               string
	Pool                string
	Mode                string
	IngestMode          string
	Enabled             bool
	Paused              bool
	PausedUntil         string
	RawStatus           string
	DisplayState        string
	PrimaryReason       string
	Reasons             []string
	Severity            string // "err", "warn", "run", "ok", "dim"
	WhenTS              string
	DurationMs          int
	Runs                int
	Failures            int
	ConsecutiveFailures int
	EventSeq            int
	DeadLettered        int
	EventsMissed        int
	BackoffUntil        string
	FirstFailedAt       string
	LastStart           string
	LastEnd             string
	LastSuccess         string
	Trigger             string
	Error               string
	Detail              string
	LastRun             map[string]any
	LastRunSummary      string
	SearchBlob          string
}

// EventItem is the pre-sanitized, redacted display model for one event bus entry.
type EventItem struct {
	Seq        int
	Key        string
	Time       string
	Clock      string
	Kind       string
	Source     string
	Preview    string
	PrettyJSON string
	SearchBlob string
}

// LogItem is the pre-sanitized, redacted display model for one loop log entry.
type LogItem struct {
	Key        string
	Time       string
	Clock      string
	Loop       string
	RunID      string
	Severity   string
	IsError    bool
	ExitCode   int
	HasExit    bool
	DurationMs int
	HasDur     bool
	Message    string
	Preview    string
	PrettyJSON string
	SearchBlob string
}

// SourceItem holds sanitized record counts for one memory source.
type SourceItem struct {
	Source  string
	Records int
}

// LoopStateCounts holds exact precomputed loop counts matching filter states.
type LoopStateCounts struct {
	All       int
	Attention int
	Running   int
	OK        int
	Paused    int
	Idle      int
	Disabled  int
}

// CockpitSnapshot holds a complete, sanitized, read-only snapshot for the TUI.
type CockpitSnapshot struct {
	LoadedAt       time.Time
	WatchMode      bool
	Online         bool
	WatchRunning   bool
	Brain          string
	Description    string
	Root           string
	OK             bool
	EventsSeq      int
	Notes          int
	Records        int
	Sources        []SourceItem
	UnbuiltNotes   []string
	IndexStale     bool
	IndexWarning   string
	Orphans        state.OrphanSet
	Problems       []string
	ConfigErr      string
	RecentNotice   string
	Pools          []runtime.PoolUsage
	Loops          []LoopItem
	StateCounts    LoopStateCounts
	Groups         []string
	EventItems     []EventItem
	EventKinds     []string
	EventSources   []string
	LogItems       []LogItem
	LogLoops       []string
	HasRunning     bool
	HasAttention   bool
	AttentionCount int
	RunningCount   int
	PausedNames    []string
}

// BuildSnapshot normalizes, redacts, and terminal-sanitizes status, events, logs,
// and optional live supervisor telemetry into a CockpitSnapshot.
func BuildSnapshot(
	st retrieve.StatusResult,
	evs state.ListEventsResult,
	logsRes retrieve.LogsResult,
	watchSnap *runtime.WatchSnapshot,
	now time.Time,
) CockpitSnapshot {
	if now.IsZero() {
		now = time.Now().UTC()
	} else {
		now = now.UTC()
	}
	redactor := model.NewRedactor(nil)

	loopSum := normalizeLoops(st.Loops, redactor, now)
	evItems, evKinds, evSources := normalizeEvents(evs.Items, redactor)
	logItems, logLoops := normalizeLogs(logsRes.Items, redactor)
	sources := normalizeSources(st.Sources)
	problems := sanitizeSlice(st.Problems, redactor)
	unbuilt := sanitizeSlice(st.UnbuiltNotes, redactor)

	watchMode := watchSnap != nil
	online := true
	cfgErr := ""
	notice := ""
	var pools []runtime.PoolUsage
	if watchSnap != nil {
		online = watchSnap.Online
		cfgErr = safeLine(redactor, watchSnap.ConfigErr)
		notice = safeLine(redactor, watchSnap.RecentNotice)
		pools = make([]runtime.PoolUsage, len(watchSnap.Pools))
		for i, p := range watchSnap.Pools {
			pools[i] = runtime.PoolUsage{Name: render.SanitizeLine(p.Name), Active: p.Active, Limit: p.Limit}
		}
	}

	seq := st.EventsSeq
	if watchSnap != nil && watchSnap.EventsSeq > seq {
		seq = watchSnap.EventsSeq
	}
	hasAttention := loopSum.attnCount > 0 || len(problems) > 0 || cfgErr != ""
	ok := st.OK && !hasAttention

	return CockpitSnapshot{
		LoadedAt:       now,
		WatchMode:      watchMode,
		Online:         online,
		WatchRunning:   st.WatchRunning || watchMode,
		Brain:          render.SanitizeLine(st.Brain),
		Description:    safeLine(redactor, st.Description),
		Root:           render.SanitizeLine(st.Root),
		OK:             ok,
		EventsSeq:      seq,
		Notes:          st.Notes,
		Records:        st.Records,
		Sources:        sources,
		UnbuiltNotes:   unbuilt,
		IndexStale:     st.IndexStale,
		IndexWarning:   safeLine(redactor, st.IndexWarning),
		Orphans:        sanitizeOrphans(st.Orphans),
		Problems:       problems,
		ConfigErr:      cfgErr,
		RecentNotice:   notice,
		Pools:          pools,
		Loops:          loopSum.items,
		StateCounts:    loopSum.counts,
		Groups:         loopSum.groups,
		EventItems:     evItems,
		EventKinds:     evKinds,
		EventSources:   evSources,
		LogItems:       logItems,
		LogLoops:       logLoops,
		HasRunning:     loopSum.runningCount > 0,
		HasAttention:   hasAttention,
		AttentionCount: loopSum.attnCount,
		RunningCount:   loopSum.runningCount,
		PausedNames:    loopSum.pausedNames,
	}
}

type loopSummary struct {
	items        []LoopItem
	counts       LoopStateCounts
	groups       []string
	pausedNames  []string
	runningCount int
	attnCount    int
}

func normalizeLoops(rows []retrieve.LoopStatusRow, redactor *model.Redactor, now time.Time) loopSummary {
	out := loopSummary{items: make([]LoopItem, 0, len(rows))}
	groupSet := map[string]bool{}
	for _, r := range rows {
		it := buildLoopItem(r, redactor, now)
		out.counts.All++
		if matchesLoopState(it, "attention") {
			out.counts.Attention++
		}
		if matchesLoopState(it, "running") {
			out.counts.Running++
		}
		if matchesLoopState(it, "ok") {
			out.counts.OK++
		}
		if matchesLoopState(it, "paused") {
			out.counts.Paused++
		}
		if matchesLoopState(it, "idle") {
			out.counts.Idle++
		}
		if matchesLoopState(it, "disabled") {
			out.counts.Disabled++
		}
		if it.Enabled && it.RawStatus == "running" && it.PrimaryReason == "" {
			out.runningCount++
		}
		if it.PrimaryReason != "" {
			out.attnCount++
		}
		if it.Paused {
			out.pausedNames = append(out.pausedNames, it.Name)
		}
		if it.Group != "" {
			groupSet[it.Group] = true
		}
		out.items = append(out.items, it)
	}
	out.groups = sortedKeys(groupSet)
	slices.Sort(out.pausedNames)
	return out
}

func buildLoopItem(r retrieve.LoopStatusRow, redactor *model.Redactor, now time.Time) LoopItem {
	rawStatus := r.Status
	if rawStatus == "" {
		rawStatus = "idle"
	}
	if r.Paused {
		rawStatus = "paused"
	}
	primary := primaryReason(r, rawStatus)
	dispState, sev := loopStateAndSeverity(r.Enabled, rawStatus, primary)
	whenTS := r.LastEnd
	if rawStatus == "running" {
		whenTS = r.LastStart
	}
	if whenTS == "" {
		whenTS = r.LastSuccess
	}
	name := render.SanitizeLine(r.Name)
	desc := safeLine(redactor, r.Description)
	group := render.SanitizeLine(r.Group)
	pool := render.SanitizeLine(r.Pool)
	mode := render.SanitizeLine(r.Mode)
	trigger := compactTrigger(render.SanitizeLine(r.Trigger))
	if trigger == "" {
		trigger = mode
	}
	errMsg := safeLine(redactor, r.Error)
	safeLastRun := redactMap(r.LastRun, redactor)
	lrSummary := formatLastRunSummary(safeLastRun)
	detail := formatLoopDetail(r, rawStatus, primary, pool, errMsg, desc, lrSummary, now)
	reasons := make([]string, len(r.Reasons))
	for i, rsn := range r.Reasons {
		reasons[i] = render.SanitizeLine(rsn)
	}
	blob := strings.ToLower(strings.Join([]string{
		name, group, pool, mode, trigger, dispState, primary, desc, errMsg, detail,
	}, " "))
	return LoopItem{
		Name:                name,
		Description:         desc,
		Group:               group,
		Pool:                pool,
		Mode:                mode,
		IngestMode:          render.SanitizeLine(r.IngestMode),
		Enabled:             r.Enabled,
		Paused:              r.Paused,
		PausedUntil:         render.SanitizeLine(r.PausedUntil),
		RawStatus:           render.SanitizeLine(rawStatus),
		DisplayState:        dispState,
		PrimaryReason:       primary,
		Reasons:             reasons,
		Severity:            sev,
		WhenTS:              render.SanitizeLine(whenTS),
		DurationMs:          r.DurationMs,
		Runs:                r.Runs,
		Failures:            r.Failures,
		ConsecutiveFailures: r.ConsecutiveFailures,
		EventSeq:            r.EventSeq,
		DeadLettered:        r.DeadLettered,
		EventsMissed:        r.EventsMissed,
		BackoffUntil:        render.SanitizeLine(r.BackoffUntil),
		FirstFailedAt:       render.SanitizeLine(r.FirstFailedAt),
		LastStart:           render.SanitizeLine(r.LastStart),
		LastEnd:             render.SanitizeLine(r.LastEnd),
		LastSuccess:         render.SanitizeLine(r.LastSuccess),
		Trigger:             trigger,
		Error:               errMsg,
		Detail:              detail,
		LastRun:             safeLastRun,
		LastRunSummary:      lrSummary,
		SearchBlob:          blob,
	}
}

func primaryReason(r retrieve.LoopStatusRow, rawStatus string) string {
	if !r.Enabled || rawStatus == "paused" {
		return ""
	}
	set := make(map[string]bool, len(r.Reasons))
	for _, rsn := range r.Reasons {
		set[rsn] = true
	}
	if set["failed"] || rawStatus == "failed" || r.ConsecutiveFailures > 0 {
		return "failed"
	}
	for _, rsn := range retrieve.ReasonOrder[1:] {
		if set[rsn] {
			return rsn
		}
		if rsn == "dead_lettered" && r.DeadLettered > 0 {
			return rsn
		}
		if rsn == "events_missed" && r.EventsMissed > 0 {
			return rsn
		}
	}
	return ""
}

func loopStateAndSeverity(enabled bool, rawStatus, primary string) (dispState, sev string) {
	if !enabled {
		return "disabled", "dim"
	}
	if rawStatus == "paused" {
		return "paused", "dim"
	}
	switch primary {
	case "failed":
		return "failed", "err"
	case "crashed":
		return "crashed", "err"
	case "dead_lettered":
		return "dead-ltr", "err"
	case "events_missed":
		return "missed", "warn"
	case "degraded":
		return "degraded", "warn"
	case "overdue":
		return "overdue", "warn"
	}
	switch rawStatus {
	case "running":
		return "running", "run"
	case "ok":
		return "ok", "ok"
	case "deferred":
		return "deferred", "warn"
	default:
		return render.SanitizeLine(rawStatus), "dim"
	}
}

func formatLoopDetail(
	r retrieve.LoopStatusRow,
	rawStatus, primary, pool, errMsg, desc, lrSummary string,
	now time.Time,
) string {
	if !r.Enabled {
		if desc != "" {
			return desc
		}
		return "disabled"
	}
	poolTag := ""
	if pool != "" {
		poolTag = "[" + pool + "] "
	}
	if rawStatus == "paused" {
		if left := FormatUntil(r.PausedUntil, now); left != "" {
			return poolTag + "paused (" + left + ")"
		}
		return poolTag + "paused"
	}
	switch primary {
	case "failed":
		prefix := ""
		if r.ConsecutiveFailures > 1 {
			prefix = fmt.Sprintf("(%dx) ", r.ConsecutiveFailures)
		}
		msg := errMsg
		if msg == "" {
			msg = "failed"
		}
		tail := ""
		if left := FormatUntil(r.BackoffUntil, now); left != "" {
			tail = " (backoff " + left + ")"
		}
		return poolTag + prefix + msg + tail
	case "crashed":
		if errMsg != "" {
			return poolTag + errMsg
		}
		return poolTag + "crashed (lock not held)"
	case "dead_lettered":
		return fmt.Sprintf("%s%d dead-lettered event(s)", poolTag, r.DeadLettered)
	case "events_missed":
		return fmt.Sprintf("%smissed %d compacted event(s)", poolTag, r.EventsMissed)
	case "degraded":
		if n := intFromAny(r.LastRun["incomplete_missed"]); n > 0 {
			return fmt.Sprintf("%sdegraded (%d incomplete)", poolTag, n)
		}
		return poolTag + "degraded run"
	case "overdue":
		if rawStatus == "deferred" && errMsg != "" {
			return poolTag + "deferred overdue: " + errMsg
		}
		return poolTag + "overdue schedule"
	}
	if rawStatus == "ok" && lrSummary != "" {
		return poolTag + lrSummary
	}
	return poolTag + desc
}

func normalizeEvents(raw []state.Event, redactor *model.Redactor) (items []EventItem, kinds, sources []string) {
	items = make([]EventItem, 0, len(raw))
	kindSet := map[string]bool{}
	srcSet := map[string]bool{}
	for idx, ev := range slices.Backward(raw) {
		kind := render.SanitizeLine(ev.Kind)
		if kind != "" {
			kindSet[kind] = true
		}
		source := render.SanitizeLine(ev.Source)
		if source != "" {
			srcSet[source] = true
		}
		ts := render.SanitizeLine(ev.Time)
		safeData := redactMap(ev.Data, redactor)
		preview := ""
		if len(safeData) > 0 {
			if b, err := model.EncodeJSON(safeData); err == nil {
				preview = render.SanitizeLine(string(b))
			}
		}
		prettyObj := map[string]any{
			"seq":    ev.Seq,
			"id":     render.SanitizeLine(ev.ID),
			"time":   ts,
			"kind":   kind,
			"source": source,
			"data":   safeData,
		}
		pretty := formatPrettySafeJSON(prettyObj)
		key := strconv.Itoa(ev.Seq)
		if ev.Seq == 0 {
			key = "idx-" + strconv.Itoa(idx)
		}
		items = append(items, EventItem{
			Seq:        ev.Seq,
			Key:        key,
			Time:       ts,
			Clock:      clockPart(ts),
			Kind:       kind,
			Source:     source,
			Preview:    preview,
			PrettyJSON: pretty,
			SearchBlob: strings.ToLower(strings.Join([]string{key, kind, source, preview}, " ")),
		})
	}
	return items, sortedKeys(kindSet), sortedKeys(srcSet)
}

func normalizeLogs(raw []map[string]any, redactor *model.Redactor) (items []LogItem, loops []string) {
	items = make([]LogItem, 0, len(raw))
	loopSet := map[string]bool{}
	for idx, rawEntry := range slices.Backward(raw) {
		entry := redactMap(rawEntry, redactor)
		ts := render.SanitizeLine(model.StringField(entry, "time"))
		loopName := render.SanitizeLine(model.StringField(entry, "loop"))
		if loopName != "" {
			loopSet[loopName] = true
		}
		runID := render.SanitizeLine(model.StringField(entry, "run"))
		if runID == "" {
			runID = render.SanitizeLine(model.StringField(entry, "run_id"))
		}
		isErr := retrieve.IsErrorLogEntry(entry)
		sev := strings.ToUpper(render.SanitizeLine(model.StringField(entry, "severity")))
		if sev == "" {
			if isErr {
				sev = "ERROR"
			} else {
				sev = "INFO"
			}
		}
		msg := render.SanitizeLine(model.StringField(entry, "message"))
		preview := firstNonEmpty(
			render.SanitizeLine(model.StringField(entry, "error")),
			render.SanitizeLine(model.StringField(entry, "stderr")),
			msg,
		)
		exitCode, hasExit := optionalIntField(entry, "exit_code")
		durMs, hasDur := optionalIntField(entry, "duration_ms")
		key := fmt.Sprintf("%d:%s:%s:%s", idx, ts, loopName, runID)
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
			PrettyJSON: formatPrettySafeJSON(entry),
			SearchBlob: strings.ToLower(strings.Join([]string{loopName, runID, sev, msg, preview}, " ")),
		})
	}
	sort.SliceStable(items, func(i, j int) bool {
		if items[i].Time != items[j].Time {
			return items[i].Time > items[j].Time
		}
		return false
	})
	return items, sortedKeys(loopSet)
}

func normalizeSources(raw []retrieve.SourceCount) []SourceItem {
	out := make([]SourceItem, 0, len(raw))
	for _, sc := range raw {
		out = append(out, SourceItem{
			Source:  render.SanitizeLine(sc.Source),
			Records: sc.Records,
		})
	}
	sort.Slice(out, func(i, j int) bool {
		if out[i].Records != out[j].Records {
			return out[i].Records > out[j].Records
		}
		return out[i].Source < out[j].Source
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
	sort.SliceStable(out, func(i, j int) bool {
		a, b := out[i], out[j]
		order := compareLoops(a, b, sortKey)
		if order == 0 {
			order = strings.Compare(a.Name, b.Name)
		}
		if reverse {
			return order > 0
		}
		return order < 0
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
	s = strings.TrimSuffix(s, "0s")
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

func formatLastRunSummary(m map[string]any) string {
	if len(m) == 0 {
		return ""
	}
	keys := []string{"added", "updated", "removed", "unchanged", "records", "emitted", "written", "notes", "ran", "forgotten"}
	parts := make([]string, 0, len(keys))
	for _, k := range keys {
		v, ok := m[k]
		if !ok || v == nil {
			continue
		}
		if n, has := asInt(v); has && n > 0 {
			parts = append(parts, fmt.Sprintf("%s=%d", k, n))
		}
	}
	return strings.Join(parts, " ")
}

func formatPrettySafeJSON(v any) string {
	raw, err := json.Marshal(v, json.Deterministic(true))
	if err != nil {
		return ""
	}
	var decoded any
	if err := json.Unmarshal(raw, &decoded); err != nil {
		return render.SanitizeText(string(raw))
	}
	pretty, err := model.EncodeJSONPretty(decoded)
	if err != nil {
		return render.SanitizeText(string(raw))
	}
	return render.SanitizeText(string(pretty))
}

func redactMap(in map[string]any, redactor *model.Redactor) map[string]any {
	if len(in) == 0 {
		return nil
	}
	if safe, ok := redactor.RedactValue(in).(map[string]any); ok {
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

func optionalIntField(m map[string]any, key string) (int, bool) {
	v, ok := m[key]
	if !ok || v == nil {
		return 0, false
	}
	return asInt(v)
}

func intFromAny(v any) int {
	n, _ := asInt(v)
	return n
}

func asInt(v any) (int, bool) {
	switch n := v.(type) {
	case int:
		return n, true
	case int64:
		return int(n), true
	case float64:
		return int(n), true
	default:
		return 0, false
	}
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
