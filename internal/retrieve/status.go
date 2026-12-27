package retrieve

import (
	"bytes"
	"context"
	"fmt"
	"slices"
	"strings"
	"time"

	"github.com/fmind/brain-framework/v43/internal/config"
	"github.com/fmind/brain-framework/v43/internal/fsx"
	"github.com/fmind/brain-framework/v43/internal/index"
	"github.com/fmind/brain-framework/v43/internal/markdown"
	"github.com/fmind/brain-framework/v43/internal/model"
	"github.com/fmind/brain-framework/v43/internal/records"
	"github.com/fmind/brain-framework/v43/internal/schedule"
	"github.com/fmind/brain-framework/v43/internal/state"
)

// ReasonOrder defines the canonical attention reason precedence.
var ReasonOrder = []string{"failed", "crashed", "dead_lettered", "events_missed", "degraded", "shrinking", "empty_snapshot", "overdue"}

// StatusOptions configures bf status.
type StatusOptions struct {
	Loops        bool
	FailedOnly   bool
	Group        string
	Pool         string
	Verbose      bool
	Check        bool
	MinFailures  int
	FailureGrace time.Duration
	View         *config.ViewSpec
	InsideBrain  bool
	Now          time.Time
}

// SourceCount reports indexed/counted record totals for one source.
type SourceCount struct {
	Source  string `json:"source"`
	Records int    `json:"records"`
}

// LoopStatusRow summarizes one loop for bf status --loops / attention.
type LoopStatusRow struct {
	Name                string         `json:"name"`
	Description         string         `json:"description,omitempty"`
	Group               string         `json:"group,omitempty"`
	Pool                string         `json:"pool,omitempty"`
	Mode                string         `json:"mode"`
	IngestMode          string         `json:"ingest_mode,omitempty"`
	Enabled             bool           `json:"enabled"`
	Paused              bool           `json:"paused,omitzero"`
	PausedUntil         string         `json:"paused_until,omitempty"`
	Status              string         `json:"status"`
	Reasons             []string       `json:"reasons,omitempty"`
	Failures            int            `json:"failures,omitzero"`
	ConsecutiveFailures int            `json:"consecutive_failures,omitzero"`
	EventSeq            int            `json:"event_seq,omitzero"`
	DeadLettered        int            `json:"dead_lettered,omitzero"`
	EventsMissed        int            `json:"events_missed,omitzero"`
	FirstFailedAt       string         `json:"first_failed_at,omitempty"`
	BackoffUntil        string         `json:"backoff_until,omitempty"`
	LastStart           string         `json:"last_start,omitempty"`
	LastEnd             string         `json:"last_end,omitempty"`
	LastSuccess         string         `json:"last_success,omitempty"`
	DurationMs          int            `json:"duration_ms,omitzero"`
	Runs                int            `json:"runs,omitzero"`
	Error               string         `json:"error,omitempty"`
	Trigger             string         `json:"trigger,omitempty"`
	LastRun             map[string]any `json:"last_run,omitempty"` //allow:dynamic-map exposes opaque last_run summary map
}

// StatusResult is the top-level bf status JSON envelope.
type StatusResult struct {
	OK           bool            `json:"ok"`
	Brain        string          `json:"brain"`
	Description  string          `json:"description,omitempty"`
	Root         string          `json:"root"`
	InsideBrain  bool            `json:"inside_brain,omitzero"`
	WatchRunning bool            `json:"watch_running,omitzero"`
	View         string          `json:"view,omitempty"`
	Notes        int             `json:"notes"`
	Records      int             `json:"records"`
	Sources      []SourceCount   `json:"sources"`
	UnbuiltNotes []string        `json:"unbuilt_notes,omitempty"`
	IndexStale   bool            `json:"index_stale,omitzero"`
	IndexWarning string          `json:"index_warning,omitempty"`
	EventsSeq    int             `json:"events_seq,omitzero"`
	FirstSeq     int             `json:"first_seq,omitzero"`
	Attention    []LoopStatusRow `json:"attention,omitempty"`
	Loops        []LoopStatusRow `json:"loops,omitempty"`
	Orphans      state.OrphanSet `json:"orphans"`
	Problems     []string        `json:"problems,omitempty"`
}

// Status computes a strictly read-only summary of brain health, index freshness,
// watcher liveness, orphans, and loop attention.
func Status(ctx context.Context, store *fsx.Store, cfg *config.Config, opts StatusOptions) (StatusResult, error) {
	if err := rejectLiveExcludeAttrs(opts.View); err != nil {
		return StatusResult{}, err
	}
	if opts.View != nil && (opts.Loops || opts.FailedOnly || opts.Group != "" || opts.Pool != "" || opts.MinFailures > 1 || opts.FailureGrace > 0) {
		return StatusResult{}, model.NewUsageError("--loops, --failed, --group, --pool, --min-failures, and --failure-grace cannot be combined with --view")
	}
	now := opts.Now
	if now.IsZero() {
		now = time.Now().UTC()
	} else {
		now = now.UTC()
	}

	unbuilt, _ := records.UnbuiltNoteRefs(store)
	if opts.View != nil {
		unbuilt = filterUnbuiltForView(unbuilt, opts.View)
	}
	rdr := index.OpenReader(ctx, store)
	defer func() { _ = rdr.Close() }()
	fresh, _ := rdr.IsFresh(cfg.SearchExcl, nil)
	indexStale := !rdr.Available() || !fresh

	notesCount, recCount, srcCounts := countCorpus(ctx, store, cfg, rdr, fresh, opts.View)
	firstSeq, latestSeq, watchRunning, err := readStatusEventAndWatch(store, opts.View)
	if err != nil {
		return StatusResult{}, err
	}

	res := StatusResult{
		OK:           true,
		Brain:        cfg.Name,
		Description:  cfg.Description,
		Root:         store.RootPath(),
		InsideBrain:  opts.InsideBrain,
		WatchRunning: watchRunning,
		Notes:        notesCount,
		Records:      recCount,
		Sources:      srcCounts,
		UnbuiltNotes: unbuilt,
		IndexStale:   indexStale,
		IndexWarning: rdr.Warning(),
		EventsSeq:    latestSeq,
		FirstSeq:     firstSeq,
	}
	if opts.View != nil {
		res.View = opts.View.Name
	}

	if opts.View == nil {
		knownLoops := make(map[string]bool, len(cfg.Loops))
		for name := range cfg.Loops {
			knownLoops[name] = true
		}
		knownViews := make(map[string]bool, len(cfg.Views))
		for name := range cfg.Views {
			knownViews[name] = true
		}
		knownSources := knownMemorySources(store, cfg, nil)
		res.Orphans = state.ListOrphans(store, knownLoops, knownSources, knownViews)

		attention, loops, probs := inspectLoops(store, cfg, opts, firstSeq, now)
		res.Attention = attention
		if opts.Loops || opts.Verbose || opts.FailedOnly || opts.Pool != "" || opts.Group != "" {
			res.Loops = loops
		}
		res.Problems = probs
	}

	if opts.Check {
		res.OK = len(res.Attention) == 0 && len(res.UnbuiltNotes) == 0 && !res.IndexStale &&
			len(res.Problems) == 0 && res.Orphans.Total() == 0
	}
	return res, nil
}

func countCorpus(ctx context.Context, store *fsx.Store, cfg *config.Config, rdr *index.Reader, fresh bool, view *config.ViewSpec) (notesCount, recCount int, srcCounts []SourceCount) {
	if view == nil && rdr.Available() && fresh {
		if counts, err := rdr.SourceCounts(ctx); err == nil {
			for src, cnt := range counts {
				if src == "_notes" {
					notesCount = cnt
				} else {
					recCount += cnt
					srcCounts = append(srcCounts, SourceCount{Source: src, Records: cnt})
				}
			}
			slices.SortFunc(srcCounts, func(a, b SourceCount) int {
				return strings.Compare(a.Source, b.Source)
			})
			return notesCount, recCount, srcCounts
		}
	}
	notesCount = countAuthoredNotesForView(store, view)
	buckets, err := index.DiscoverBuckets(store, cfg.SearchExcl)
	if err != nil {
		return notesCount, recCount, srcCounts
	}
	for _, b := range buckets {
		if b.Source == "_notes" || (view != nil && !view.AllowsSource(b.Source)) {
			continue
		}
		cnt := countJSONLLines(store, b.Rel)
		recCount += cnt
		srcCounts = append(srcCounts, SourceCount{Source: b.Source, Records: cnt})
	}
	slices.SortFunc(srcCounts, func(a, b SourceCount) int {
		return strings.Compare(a.Source, b.Source)
	})
	return notesCount, recCount, srcCounts
}

func countAuthoredNotesForView(store *fsx.Store, view *config.ViewSpec) int {
	notes, err := markdown.AuthoredNotes(store)
	if err != nil {
		return 0
	}
	if view == nil {
		return len(notes)
	}
	n := 0
	for _, ref := range notes {
		if view.AllowsNote(ref) {
			n++
		}
	}
	return n
}

func countJSONLLines(store *fsx.Store, rel string) int {
	f, _, err := fsx.OpenRegularNoFollow(store.Root(), rel, true)
	if err != nil {
		return 0
	}
	defer func() { _ = f.Close() }()
	n := 0
	_ = fsx.ScanJSONLLines(f, model.MaxFile, func(_ int64, line []byte) error {
		if len(bytes.TrimSpace(line)) > 0 {
			n++
		}
		return nil
	})
	return n
}

func inspectLoops(store *fsx.Store, cfg *config.Config, opts StatusOptions, firstSeq int, now time.Time) (attention, loops []LoopStatusRow, problems []string) {
	names := make([]string, 0, len(cfg.Loops))
	for name, lp := range cfg.Loops {
		if opts.Group != "" && lp.Group != opts.Group {
			continue
		}
		if opts.Pool != "" && lp.Pool != opts.Pool {
			continue
		}
		names = append(names, name)
	}
	slices.Sort(names)
	for _, name := range names {
		lp := cfg.Loops[name]
		row, prob := inspectOneLoop(store, name, lp, cfg.Location, firstSeq, now, opts)
		if prob != "" {
			problems = append(problems, prob)
		}
		if len(row.Reasons) > 0 {
			attention = append(attention, row)
		}
		if opts.FailedOnly && len(row.Reasons) == 0 {
			continue
		}
		loops = append(loops, row)
	}
	return attention, loops, problems
}

func inspectOneLoop(store *fsx.Store, name string, lp config.LoopSpec, loc *time.Location, firstSeq int, now time.Time, opts StatusOptions) (LoopStatusRow, string) {
	st, err := state.ReadLoopState(store, name)
	prob := ""
	if err != nil {
		prob = fmt.Sprintf("loop %s state error: %v", name, err)
		st = &state.LoopState{Name: name, Status: "failed", ConsecutiveFailures: 1, Error: err.Error()}
	}
	hasState := st != nil
	if st == nil {
		st = state.DefaultLoopState(name, 0)
	}
	pausedNow := st.IsPaused(now)
	crashed := false
	if st.Status == "running" {
		if held, _ := fsx.IsLockHeld(store.Root(), state.LoopLockRel(name)); !held {
			crashed = true
		}
	}
	liveMissed := 0
	if lp.Enabled && lp.HasEvents() && hasState && firstSeq > 1 && st.EventSeq < firstSeq-1 {
		liveMissed = (firstSeq - 1) - st.EventSeq
	}
	evMissed := 0
	if lp.HasEvents() {
		evMissed = st.PendingEventsMissed + liveMissed
	}
	degraded, _ := st.LastRun["incomplete"].(bool)
	shrinking, emptySnap := snapshotHealthReasons(lp, st)
	overdue := !pausedNow && (schedule.IsScheduleOverdue(lp, st, now, loc) || schedule.IsDeferredOverdue(lp, st, now))
	var reasons []string
	if lp.Enabled && !pausedNow {
		failed := st.Status == "failed" || (st.Status != "deferred" && st.ConsecutiveFailures > 0)
		if failed && lp.Mode == "cycle" && shouldSuppressFailure(st, now, opts) {
			failed = false
		}
		reasons = computeReasons(failed, st.DeadLettered, evMissed, crashed, degraded, shrinking, emptySnap, overdue)
	}
	errMsg := st.Error
	if errMsg == "" && st.Status == "failed" {
		errMsg = logErrorFallback(store, name)
	}
	backoffUntil := computeBackoffUntil(lp, st, pausedNow, now)
	row := LoopStatusRow{
		Name:                name,
		Description:         lp.Description,
		Group:               lp.Group,
		Pool:                lp.Pool,
		Mode:                lp.Mode,
		Enabled:             lp.Enabled,
		Paused:              pausedNow,
		PausedUntil:         st.PausedUntil,
		Status:              st.Status,
		Reasons:             reasons,
		Failures:            st.Failures,
		ConsecutiveFailures: st.ConsecutiveFailures,
		EventSeq:            st.EventSeq,
		DeadLettered:        st.DeadLettered,
		EventsMissed:        evMissed,
		FirstFailedAt:       st.FirstFailedAt,
		BackoffUntil:        backoffUntil,
		LastStart:           st.LastStart,
		LastEnd:             st.LastEnd,
		LastSuccess:         st.LastSuccess,
		DurationMs:          st.DurationMs,
		Runs:                st.Runs,
		Error:               errMsg,
		Trigger:             loopTriggerLabel(lp),
		LastRun:             st.LastRun,
	}
	if lp.Ingest != nil {
		row.IngestMode = lp.Ingest.Mode
	}
	if crashed {
		row.Status = "crashed"
		if row.Error == "" {
			row.Error = "process exited unexpectedly (lock not held)"
		}
	}
	return row, prob
}

func readStatusEventAndWatch(store *fsx.Store, view *config.ViewSpec) (firstSeq, latestSeq int, watchRunning bool, err error) {
	if view != nil {
		return 0, 0, false, nil
	}
	firstSeq, latestSeq, err = state.EventBounds(store)
	if err != nil {
		return 0, 0, false, err
	}
	watchRunning, _ = fsx.IsLockHeld(store.Root(), state.WatchLockRel)
	return firstSeq, latestSeq, watchRunning, nil
}

func shouldSuppressFailure(st *state.LoopState, now time.Time, opts StatusOptions) bool {
	if opts.MinFailures > 1 && st.ConsecutiveFailures < opts.MinFailures {
		return true
	}
	if opts.FailureGrace > 0 && st.LastSuccess != "" {
		if ls, ok := model.ParseISOUTC(st.LastSuccess); ok && now.Sub(ls) <= opts.FailureGrace {
			return true
		}
	}
	return false
}

func snapshotHealthReasons(lp config.LoopSpec, st *state.LoopState) (shrinking, emptySnap bool) {
	if !lp.Enabled || lp.Mode != "cycle" || lp.Ingest == nil || lp.Ingest.Mode != "snapshot" {
		return false, false
	}
	if st == nil || st.Status != "ok" || len(st.LastRun) == 0 {
		return false, false
	}
	if mode, _ := st.LastRun["mode"].(string); mode != "" && mode != "snapshot" {
		return false, false
	}
	recs, hasRecs := lastRunInt(st.LastRun, "records")
	if !hasRecs {
		return false, false
	}
	emptySnap = !lp.Ingest.AllowEmpty && recs == 0
	maxRatio := 0.10
	if lp.Ingest.MaxDropRatio != nil {
		maxRatio = *lp.Ingest.MaxDropRatio
	}
	if maxRatio < 1.0 {
		added, _ := lastRunInt(st.LastRun, "added")
		removed, _ := lastRunInt(st.LastRun, "removed")
		previous := recs - added + removed
		lost := removed
		if lp.Ingest.Rolling {
			lost = removed - added
		}
		threshold := max(5.0, maxRatio*float64(previous))
		shrinking = previous > 0 && float64(lost) > threshold
	}
	return shrinking, emptySnap
}

func lastRunInt(m map[string]any, key string) (int, bool) { //allow:dynamic-map exposes opaque last_run summary map
	raw, ok := m[key]
	if !ok || raw == nil {
		return 0, false
	}
	switch v := raw.(type) {
	case int:
		return v, true
	case int64:
		return int(v), true
	case float64:
		return int(v), true
	default:
		return 0, false
	}
}

func computeReasons(failed bool, deadLettered, evMissed int, crashed, degraded, shrinking, emptySnap, overdue bool) []string {
	flags := map[string]bool{
		"failed":         failed,
		"crashed":        crashed,
		"dead_lettered":  deadLettered > 0,
		"events_missed":  evMissed > 0,
		"degraded":       degraded,
		"shrinking":      shrinking,
		"empty_snapshot": emptySnap,
		"overdue":        overdue,
	}
	var out []string
	for _, r := range ReasonOrder {
		if flags[r] {
			out = append(out, r)
		}
	}
	return out
}

func computeBackoffUntil(lp config.LoopSpec, st *state.LoopState, pausedNow bool, now time.Time) string {
	if !lp.Enabled || pausedNow || lp.Mode == "daemon" {
		return ""
	}
	schedRem := schedule.ScheduleBackoffRemaining(lp, st, now)
	evRem := schedule.EventBackoffRemaining(lp, st, now)
	rem := max(schedRem, evRem)
	if rem <= 0 {
		return ""
	}
	return now.Add(rem).UTC().Format(time.RFC3339)
}

func logErrorFallback(store *fsx.Store, name string) string {
	f, _, err := fsx.OpenRegularNoFollow(store.Root(), state.LogRel(name), true)
	if err != nil {
		return "last run failed"
	}
	defer func() { _ = f.Close() }()
	_, tail, err := fsx.TailBytes(f, 65536)
	if err != nil {
		return "last run failed"
	}
	lines := bytes.Split(tail, []byte{'\n'})
	for _, raw := range slices.Backward(lines) {
		trimmed := bytes.TrimSpace(raw)
		if len(trimmed) == 0 {
			continue
		}
		obj, err := model.DecodeJSONObjectStrict(trimmed, state.LogRel(name), false)
		if err != nil {
			break
		}
		if s := model.StringField(obj, "error"); s != "" {
			return model.NewRedactor(nil).Redact(s)
		}
		if s := model.StringField(obj, "stderr"); s != "" {
			return model.NewRedactor(nil).Redact(s)
		}
		if ec, ok := obj["exit_code"].(int64); ok && ec != 0 && ec != model.ExitSkipped && ec != model.ExitDeferred {
			return fmt.Sprintf("exit code %d", ec)
		}
		break
	}
	return "last run failed"
}

func loopTriggerLabel(lp config.LoopSpec) string {
	if lp.Mode == "daemon" {
		if lp.Emit != "" {
			return "daemon (" + lp.Emit + ")"
		}
		return "daemon"
	}
	var parts []string
	if len(lp.Schedules) == 1 {
		sc := lp.Schedules[0]
		if sc.Every > 0 {
			parts = append(parts, "every "+sc.Every.String())
		} else {
			parts = append(parts, "cron "+sc.Cron)
		}
	} else if len(lp.Schedules) > 1 {
		parts = append(parts, fmt.Sprintf("%d schedules", len(lp.Schedules)))
	}
	if len(lp.Events) == 1 {
		ev := lp.Events[0]
		lbl := ev.Kind
		if lbl == "" {
			lbl = ev.Source
		}
		if lbl == "" {
			lbl = "event"
		}
		parts = append(parts, "on "+lbl)
	} else if len(lp.Events) > 1 {
		parts = append(parts, fmt.Sprintf("on %d events", len(lp.Events)))
	}
	if len(parts) == 0 {
		return "manual"
	}
	return strings.Join(parts, " · ")
}
