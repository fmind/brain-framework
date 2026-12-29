package tui

import (
	"fmt"
	"slices"
	"strconv"
	"strings"
	"time"

	"github.com/fmind/brain-framework/v45/internal/health"
	"github.com/fmind/brain-framework/v45/internal/model"
	"github.com/fmind/brain-framework/v45/internal/render"
	"github.com/fmind/brain-framework/v45/internal/runtime"
	"github.com/fmind/brain-framework/v45/internal/state"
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
	StateFilters   = []string{"all", "attention", "running", "ok", "paused", "idle", "disabled"}
	ModeFilters    = []string{"all", "cycle", "daemon"}
	SortKeys       = []string{"urgency", "name", "recent", "duration", "failures"}
	EventSortKeys  = []string{"recent", "kind", "source"}
	LogSortKeys    = []string{"recent", "loop", "severity", "duration"}
	HealthSortKeys = []string{"records", "name"}
)

var urgencyRank = map[string]int{
	"failed":         0,
	"crashed":        1,
	"dead_lettered":  2,
	"events_missed":  3,
	"degraded":       4,
	"shrinking":      5,
	"empty_snapshot": 6,
	"overdue":        7,
	"deferred":       8,
	"running":        9,
	"ok":             10,
	"paused":         11,
	"idle":           12,
	"disabled":       13,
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
	LastRun             *state.RunSummary
	LastRunSummary      string
	SearchBlob          string
}

type eventPrettyDoc struct {
	Seq    int            `json:"seq"`
	ID     string         `json:"id"`
	Time   string         `json:"time"`
	Kind   string         `json:"kind"`
	Source string         `json:"source"`
	Data   map[string]any `json:"data"` //allow:dynamic-map displays redacted event JSON payload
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
	prettyObj  eventPrettyDoc
	SearchBlob string
}

// Pretty returns the sanitized, redacted, indented JSON representation of the event on demand.
func (e EventItem) Pretty() string {
	return formatPrettySafeJSON(e.prettyObj)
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
	prettyObj  state.LogEntry
	SearchBlob string
}

// Pretty returns the sanitized, redacted, indented JSON representation of the log entry on demand.
func (l LogItem) Pretty() string {
	return formatPrettySafeJSON(l.prettyObj)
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
	statusOK       bool
}

// BuildSnapshot normalizes, redacts, and terminal-sanitizes status, events, logs,
// and optional live supervisor telemetry into a CockpitSnapshot.
func BuildSnapshot(
	st health.StatusResult,
	evs state.ListEventsResult,
	logsRes state.LogsResult,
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
		statusOK:       st.OK,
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

func normalizeLoops(rows []health.LoopStatusRow, redactor *model.Redactor, now time.Time) loopSummary {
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

func buildLoopItem(r health.LoopStatusRow, redactor *model.Redactor, now time.Time) LoopItem {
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
	safeLastRun := redactRunSummary(r.LastRun, redactor)
	lrSummary := formatLastRunSummary(safeLastRun)
	detail := formatLoopDetail(r, rawStatus, primary, errMsg, desc, lrSummary, now)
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

func primaryReason(r health.LoopStatusRow, rawStatus string) string {
	if !r.Enabled || rawStatus == "paused" {
		return ""
	}
	set := make(map[string]bool, len(r.Reasons))
	for _, rsn := range r.Reasons {
		set[rsn] = true
	}
	for _, rsn := range health.ReasonOrder {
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
	case "shrinking":
		return "shrinking", "warn"
	case "empty_snapshot":
		return "empty-snap", "warn"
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
	r health.LoopStatusRow,
	rawStatus, primary, errMsg, desc, lrSummary string,
	now time.Time,
) string {
	if !r.Enabled {
		if desc != "" {
			return desc
		}
		return "disabled"
	}
	if rawStatus == "paused" {
		if left := FormatUntil(r.PausedUntil, now); left != "" {
			return "paused (" + left + ")"
		}
		return "paused"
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
		return prefix + msg + tail
	case "crashed":
		if errMsg != "" {
			return errMsg
		}
		return "crashed (lock not held)"
	case "dead_lettered":
		return fmt.Sprintf("%d dead-lettered event(s)", r.DeadLettered)
	case "events_missed":
		return fmt.Sprintf("missed %d compacted event(s)", r.EventsMissed)
	case "degraded":
		if r.LastRun != nil && r.LastRun.IncompleteMissed != nil && *r.LastRun.IncompleteMissed > 0 {
			return fmt.Sprintf("degraded (%d incomplete)", *r.LastRun.IncompleteMissed)
		}
		return "degraded run"
	case "shrinking":
		if lrSummary != "" {
			return "shrinking snapshot (" + lrSummary + ")"
		}
		return "shrinking snapshot"
	case "empty_snapshot":
		return "empty snapshot (0 records)"
	case "overdue":
		if rawStatus == "deferred" && errMsg != "" {
			return "deferred overdue: " + errMsg
		}
		return "overdue schedule"
	}
	if rawStatus == "ok" && lrSummary != "" {
		return lrSummary
	}
	return desc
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
		prettyObj := eventPrettyDoc{
			Seq:    ev.Seq,
			ID:     render.SanitizeLine(ev.ID),
			Time:   ts,
			Kind:   kind,
			Source: source,
			Data:   safeData,
		}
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
			prettyObj:  prettyObj,
			SearchBlob: strings.ToLower(strings.Join([]string{key, kind, source, preview}, " ")),
		})
	}
	return items, sortedKeys(kindSet), sortedKeys(srcSet)
}
