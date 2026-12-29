package state

import (
	"bytes"
	"cmp"
	"encoding/json/v2"
	"fmt"
	"os"
	"slices"
	"strings"
	"time"

	"github.com/fmind/brain-framework/v45/internal/fsx"
	"github.com/fmind/brain-framework/v45/internal/model"
)

const (
	maxLogReadBytes = 32 << 20
	logMtimeSlack   = 5 * time.Second
)

// RunSummary captures known loop run summary counters while preserving custom
// loop-emitted JSON fields via encoding/json/v2 ",embed".
type RunSummary struct {
	OK               *bool          `json:"ok,omitempty"`
	Mode             string         `json:"mode,omitempty"`
	Records          *int           `json:"records,omitempty"`
	Added            *int           `json:"added,omitempty"`
	Updated          *int           `json:"updated,omitempty"`
	Removed          *int           `json:"removed,omitempty"`
	Unchanged        *int           `json:"unchanged,omitempty"`
	Emitted          *int           `json:"emitted,omitempty"`
	Written          *int           `json:"written,omitempty"`
	Notes            *int           `json:"notes,omitempty"`
	Ran              *int           `json:"ran,omitempty"`
	Forgotten        *int           `json:"forgotten,omitempty"`
	Incomplete       bool           `json:"incomplete,omitzero"`
	IncompleteMissed *int           `json:"incomplete_missed,omitempty"`
	Truncated        bool           `json:"truncated,omitzero"`
	Extra            map[string]any `json:",embed"` //allow:dynamic-map preserves custom loop-emitted summary fields
}

// IsZero reports whether s carries no summary fields or extra keys.
func (s RunSummary) IsZero() bool {
	return s.OK == nil && s.Mode == "" && s.Records == nil && s.Added == nil &&
		s.Updated == nil && s.Removed == nil && s.Unchanged == nil && s.Emitted == nil &&
		s.Written == nil && s.Notes == nil && s.Ran == nil && s.Forgotten == nil &&
		!s.Incomplete && s.IncompleteMissed == nil && !s.Truncated && len(s.Extra) == 0
}

// HasCorpusChange reports whether any record/event mutation counter is positive.
func (s RunSummary) HasCorpusChange() bool {
	return (s.Added != nil && *s.Added > 0) ||
		(s.Updated != nil && *s.Updated > 0) ||
		(s.Removed != nil && *s.Removed > 0) ||
		(s.Emitted != nil && *s.Emitted > 0)
}

// Redact returns a copy of s with secrets redacted from string fields and Extra.
func (s RunSummary) Redact(red *model.Redactor) RunSummary {
	out := s
	if out.Mode != "" {
		out.Mode = red.Redact(out.Mode)
	}
	if len(out.Extra) > 0 {
		if safe, ok := red.RedactValue(out.Extra).(map[string]any); ok { //allow:dynamic-map redacts custom loop-emitted summary fields
			out.Extra = safe
		} else {
			out.Extra = nil
		}
	}
	return out
}

// ParseRunSummary strictly parses a single JSON object into a redacted, bounded RunSummary.
// When a custom loop emits a non-matching JSON type for a known counter key, valid typed
// fields are still recovered and mismatched or unknown keys are preserved in Extra.
func ParseRunSummary(raw []byte, label string, secrets []string) (RunSummary, error) {
	obj, err := model.DecodeJSONObjectStrict(raw, label, false)
	if err != nil {
		return RunSummary{}, err
	}
	var sum RunSummary
	if uerr := json.Unmarshal(raw, &sum); uerr != nil {
		sum = fallbackRunSummary(obj)
	}
	return CompactSummary(sum, secrets), nil
}

func fallbackRunSummary(obj map[string]any) RunSummary { //allow:dynamic-map recovers custom loop summary JSON when a known key has an unexpected type
	var sum RunSummary
	var extra map[string]any //allow:dynamic-map preserves custom or type-mismatched summary keys
	putExtra := func(k string, v any) {
		if extra == nil {
			extra = map[string]any{} //allow:dynamic-map preserves custom or type-mismatched summary keys
		}
		extra[k] = v
	}
	for k, v := range obj {
		if !assignRunSummaryField(&sum, k, v) {
			putExtra(k, v)
		}
	}
	sum.Extra = extra
	return sum
}

func assignRunSummaryField(sum *RunSummary, k string, v any) bool {
	switch k {
	case "ok":
		b, ok := v.(bool)
		if ok {
			sum.OK = new(b)
		}
		return ok
	case "mode":
		s, ok := v.(string)
		if ok {
			sum.Mode = s
		}
		return ok
	case "incomplete":
		b, ok := v.(bool)
		if ok {
			sum.Incomplete = b
		}
		return ok
	case "truncated":
		b, ok := v.(bool)
		if ok {
			sum.Truncated = b
		}
		return ok
	}
	n, ok := v.(int64)
	if !ok {
		return false
	}
	switch k {
	case "records":
		sum.Records = new(int(n))
	case "added":
		sum.Added = new(int(n))
	case "updated":
		sum.Updated = new(int(n))
	case "removed":
		sum.Removed = new(int(n))
	case "unchanged":
		sum.Unchanged = new(int(n))
	case "emitted":
		sum.Emitted = new(int(n))
	case "written":
		sum.Written = new(int(n))
	case "notes":
		sum.Notes = new(int(n))
	case "ran":
		sum.Ran = new(int(n))
	case "forgotten":
		sum.Forgotten = new(int(n))
	case "incomplete_missed":
		sum.IncompleteMissed = new(int(n))
	default:
		return false
	}
	return true
}

// LogEntry captures structured entries in logs/<name>.jsonl while preserving
// arbitrary loop-emitted fields via encoding/json/v2 ",embed".
type LogEntry struct {
	Time               string         `json:"time,omitempty"`
	Ended              string         `json:"ended,omitempty"`
	Started            string         `json:"started,omitempty"`
	Loop               string         `json:"loop,omitempty"`
	Run                string         `json:"run,omitempty"`
	RunID              string         `json:"run_id,omitempty"`
	Severity           string         `json:"severity,omitempty"`
	Message            string         `json:"message,omitempty"`
	Trigger            string         `json:"trigger,omitempty"`
	ExitCode           *int           `json:"exit_code,omitempty"`
	DurationMs         *int           `json:"duration_ms,omitempty"`
	Error              string         `json:"error,omitempty"`
	Stderr             string         `json:"stderr,omitempty"`
	Summary            *RunSummary    `json:"summary,omitempty"`
	DeadLettered       bool           `json:"dead_lettered,omitzero"`
	DeadLetterCount    *int           `json:"dead_letter_count,omitempty"`
	EventSeqs          []int          `json:"event_seqs,omitempty"`
	EventSeqsTruncated bool           `json:"event_seqs_truncated,omitzero"`
	Extra              map[string]any `json:",embed"` //allow:dynamic-map preserves custom structured loop log fields
}

// EffectiveTime returns the primary timestamp field on the log entry.
func (e LogEntry) EffectiveTime() string {
	if e.Time != "" {
		return e.Time
	}
	if e.Ended != "" {
		return e.Ended
	}
	return e.Started
}

// EffectiveRunID returns Run when set, falling back to legacy RunID.
func (e LogEntry) EffectiveRunID() string {
	if e.Run != "" {
		return e.Run
	}
	return e.RunID
}

// IsError reports whether e represents a real failure (excluding exit 10 and 75).
func (e LogEntry) IsError() bool {
	if e.Message == "loop.skipped" || e.Message == "loop.deferred" {
		return false
	}
	sev := strings.ToUpper(e.Severity)
	if sev == "ERROR" || sev == "CRITICAL" || sev == "FATAL" {
		return true
	}
	if e.Error != "" || e.Message == "loop.failed" || hasErrorExtra(e.Extra) {
		return true
	}
	if e.ExitCode != nil {
		ec := *e.ExitCode
		return ec != 0 && ec != model.ExitSkipped && ec != model.ExitDeferred
	}
	return false
}

func hasErrorExtra(extra map[string]any) bool { //allow:dynamic-map checks non-string error payloads preserved in Extra
	if len(extra) == 0 {
		return false
	}
	v, ok := extra["error"]
	if !ok || v == nil {
		return false
	}
	switch x := v.(type) {
	case bool:
		return x
	case string:
		return x != ""
	default:
		return true
	}
}

// Redact returns a copy of e with secrets redacted across all text fields, Summary, and Extra.
func (e LogEntry) Redact(red *model.Redactor) LogEntry {
	out := e
	redactField := func(p *string) {
		if *p != "" {
			*p = red.Redact(*p)
		}
	}
	redactField(&out.Time)
	redactField(&out.Ended)
	redactField(&out.Started)
	redactField(&out.Loop)
	redactField(&out.Run)
	redactField(&out.RunID)
	redactField(&out.Severity)
	redactField(&out.Message)
	redactField(&out.Trigger)
	redactField(&out.Error)
	redactField(&out.Stderr)
	if out.Summary != nil {
		redSum := out.Summary.Redact(red)
		out.Summary = &redSum
	}
	if len(out.Extra) > 0 {
		if safe, ok := red.RedactValue(out.Extra).(map[string]any); ok { //allow:dynamic-map redacts custom structured loop log fields
			out.Extra = safe
		} else {
			out.Extra = nil
		}
	}
	return out
}

// DecodeLogEntry parses one JSONL log line into a typed LogEntry.
func DecodeLogEntry(raw []byte, label string) (LogEntry, error) {
	obj, err := model.DecodeJSONObjectStrict(raw, label, false)
	if err != nil {
		return LogEntry{}, err
	}
	var entry LogEntry
	if err := json.Unmarshal(raw, &entry); err == nil {
		return entry, nil
	}
	return fallbackLogEntry(obj), nil
}

func fallbackLogEntry(obj map[string]any) LogEntry { //allow:dynamic-map recovers untrusted stderr JSON when a known log key has an unexpected type
	var entry LogEntry
	var extra map[string]any //allow:dynamic-map preserves custom or type-mismatched log fields
	for k, v := range obj {
		if assignLogEntryField(&entry, k, v) {
			continue
		}
		if extra == nil {
			extra = map[string]any{} //allow:dynamic-map preserves custom or type-mismatched log fields
		}
		extra[k] = v
	}
	entry.Extra = extra
	return entry
}

func assignLogEntryField(entry *LogEntry, k string, v any) bool {
	if assignLogEntryString(entry, k, v) {
		return true
	}
	switch k {
	case "exit_code":
		n, ok := v.(int64)
		if ok {
			entry.ExitCode = new(int(n))
		}
		return ok
	case "duration_ms":
		n, ok := v.(int64)
		if ok {
			entry.DurationMs = new(int(n))
		}
		return ok
	case "dead_lettered":
		b, ok := v.(bool)
		if ok {
			entry.DeadLettered = b
		}
		return ok
	case "dead_letter_count":
		n, ok := v.(int64)
		if ok {
			entry.DeadLetterCount = new(int(n))
		}
		return ok
	case "event_seqs_truncated":
		b, ok := v.(bool)
		if ok {
			entry.EventSeqsTruncated = b
		}
		return ok
	case "event_seqs":
		seqs, ok := decodeIntSlice(v)
		if ok {
			entry.EventSeqs = seqs
		}
		return ok
	case "summary":
		sub, ok := v.(map[string]any) //allow:dynamic-map recovers nested summary object during fallback decoding
		if ok {
			s := fallbackRunSummary(sub)
			entry.Summary = &s
		}
		return ok
	default:
		return false
	}
}

func assignLogEntryString(entry *LogEntry, k string, v any) bool {
	s, ok := v.(string)
	if !ok {
		return false
	}
	switch k {
	case "time":
		entry.Time = s
	case "ended":
		entry.Ended = s
	case "started":
		entry.Started = s
	case "loop":
		entry.Loop = s
	case "run":
		entry.Run = s
	case "run_id":
		entry.RunID = s
	case "severity":
		entry.Severity = s
	case "message":
		entry.Message = s
	case "trigger":
		entry.Trigger = s
	case "error":
		entry.Error = s
	case "stderr":
		entry.Stderr = s
	default:
		return false
	}
	return true
}

func decodeIntSlice(v any) ([]int, bool) {
	arr, ok := v.([]any)
	if !ok {
		return nil, false
	}
	out := make([]int, len(arr))
	for i, item := range arr {
		n, ok := item.(int64)
		if !ok {
			return nil, false
		}
		out[i] = int(n)
	}
	return out, true
}

// IsErrorLogEntry reports whether entry represents a real failure,
// explicitly excluding skipped (exit 10) and deferred (exit 75) runs.
func IsErrorLogEntry(entry LogEntry) bool {
	return entry.IsError()
}

// LogsOptions configures bf logs.
type LogsOptions struct {
	Loop       string
	KnownLoops map[string]bool
	ErrorsOnly bool
	RunID      string
	Since      string
	Limit      int
	All        bool
	Now        time.Time
}

// LogsResult is the top-level bf logs JSON envelope.
type LogsResult struct {
	OK        bool       `json:"ok"`
	Brain     string     `json:"brain"`
	Root      string     `json:"root"`
	Loop      string     `json:"loop,omitempty"`
	Count     int        `json:"count"`
	Total     *int       `json:"total,omitempty"`
	Truncated bool       `json:"truncated,omitzero"`
	Items     []LogEntry `json:"items"`
}

// ReadLogs performs strictly read-only reverse-tail inspection of logs/<loop>.jsonl
// (or bounded top-K merge across all loops). --errors excludes exit codes 10 and 75.
func ReadLogs(store *fsx.Store, brainName string, opts LogsOptions) (LogsResult, error) {
	lp, rid, cutoff, err := validateLogsOpts(&opts)
	if err != nil {
		return LogsResult{}, err
	}
	if lp != "" && opts.KnownLoops != nil {
		if !opts.KnownLoops[lp] {
			return LogsResult{}, model.NewUsageError(fmt.Sprintf("unknown loop %q in bf.yaml", lp))
		}
	}
	perLimit := opts.Limit
	if opts.All {
		perLimit = 0
	}
	var selected []LogEntry
	var truncated bool
	if lp != "" {
		selected, truncated, err = readOneLogFile(store, lp, opts.ErrorsOnly, rid, cutoff, perLimit)
	} else {
		selected, truncated, err = readAllLogFiles(store, opts.ErrorsOnly, rid, cutoff, perLimit)
	}
	if err != nil {
		return LogsResult{}, err
	}
	redactor := model.NewRedactor(nil)
	items := make([]LogEntry, len(selected))
	for i, it := range selected {
		items[i] = it.Redact(redactor)
	}
	var total *int
	if !truncated {
		n := len(items)
		total = &n
	}
	return LogsResult{
		OK:        true,
		Brain:     brainName,
		Root:      store.RootPath(),
		Loop:      lp,
		Count:     len(items),
		Total:     total,
		Truncated: truncated,
		Items:     items,
	}, nil
}

func validateLogsOpts(opts *LogsOptions) (lp, rid string, cutoff time.Time, err error) {
	lp = strings.TrimSpace(opts.Loop)
	if lp != "" && !model.NameRe.MatchString(lp) {
		return "", "", time.Time{}, model.NewUsageError("loop name must use lowercase letters, digits, and hyphens")
	}
	rid = strings.TrimSpace(opts.RunID)
	if opts.Since != "" {
		now := opts.Now
		if now.IsZero() {
			now = time.Now().UTC()
		}
		cutoff, err = parseSinceCutoff(opts.Since, now)
		if err != nil {
			return "", "", time.Time{}, err
		}
	}
	if !opts.All {
		if opts.Limit == 0 {
			opts.Limit = 20
		}
		if opts.Limit < 1 || opts.Limit > model.MaxQueryLimit {
			return "", "", time.Time{}, model.NewUsageError(fmt.Sprintf("--limit must be 1..%d", model.MaxQueryLimit))
		}
	}
	return lp, rid, cutoff, nil
}

func parseSinceCutoff(raw string, now time.Time) (time.Time, error) {
	cleaned := strings.TrimSpace(raw)
	if model.DurationRe.MatchString(cleaned) {
		d, err := model.ParseDuration(cleaned, "--since", false)
		if err != nil {
			return time.Time{}, model.NewUsageError(err.Error())
		}
		if d > 365*24*time.Hour {
			return time.Time{}, model.NewUsageError("--since duration exceeds 365d")
		}
		return now.UTC().Add(-d), nil
	}
	norm, err := model.NormalizeISODateOrTime(cleaned, "--since")
	if err != nil {
		return time.Time{}, model.NewUsageError(err.Error())
	}
	if len(norm) == 10 {
		norm += "T00:00:00Z"
	}
	ts, ok := model.ParseISOUTC(norm)
	if !ok {
		return time.Time{}, model.NewUsageError("invalid --since timestamp: " + raw)
	}
	return ts, nil
}

type rankedLogEntry struct {
	ts   string
	loop string
	idx  int
	item LogEntry
}

type logFileCandidate struct {
	stem  string
	mtime time.Time
}

func readAllLogFiles(store *fsx.Store, errorsOnly bool, runID string, cutoff time.Time, limit int) (items []LogEntry, truncated bool, err error) {
	candidates, err := discoverLogCandidates(store)
	if err != nil || len(candidates) == 0 {
		return nil, false, err
	}
	var multi []rankedLogEntry
	var thresholdTime time.Time
	hasThreshold := false
	for _, cand := range candidates {
		if logCandidateBeforeBound(cand.mtime, cutoff, thresholdTime, hasThreshold) {
			break
		}
		rows, fileTrunc, rerr := readOneLogFile(store, cand.stem, errorsOnly, runID, cutoff, limit)
		if rerr != nil {
			return nil, false, rerr
		}
		truncated = truncated || fileTrunc
		multi = appendRankedLogRows(multi, cand.stem, rows)
		multi, thresholdTime, hasThreshold, truncated = trimRankedLogs(multi, limit, thresholdTime, hasThreshold, truncated)
	}
	sortRankedLogs(multi)
	if limit > 0 && len(multi) > limit {
		truncated = true
		multi = multi[len(multi)-limit:]
	}
	out := make([]LogEntry, len(multi))
	for i, r := range multi {
		out[i] = r.item
	}
	return out, truncated, nil
}

func discoverLogCandidates(store *fsx.Store) ([]logFileCandidate, error) {
	entries, err := fsx.ReadDirNoFollow(store.Root(), LogsDirRel, false)
	if err != nil {
		if fsx.IsNotExist(err) {
			return nil, nil
		}
		return nil, err
	}
	candidates := make([]logFileCandidate, 0, len(entries))
	for _, e := range entries {
		name := e.Name()
		if !strings.HasSuffix(name, ".jsonl") {
			continue
		}
		stem := strings.TrimSuffix(name, ".jsonl")
		if !model.NameRe.MatchString(stem) {
			continue
		}
		info, lerr := store.Root().Lstat(LogRel(stem))
		if lerr != nil {
			if fsx.IsNotExist(lerr) {
				continue
			}
			return nil, lerr
		}
		if info.Mode()&os.ModeSymlink != 0 {
			return nil, fmt.Errorf("%w: %s", fsx.ErrSymlink, LogRel(stem))
		}
		if !info.Mode().IsRegular() {
			return nil, fmt.Errorf("%s: not a regular log file", LogRel(stem))
		}
		candidates = append(candidates, logFileCandidate{stem: stem, mtime: info.ModTime().UTC()})
	}
	slices.SortFunc(candidates, func(a, b logFileCandidate) int {
		return cmp.Or(b.mtime.Compare(a.mtime), cmp.Compare(a.stem, b.stem))
	})
	return candidates, nil
}

func logCandidateBeforeBound(mtime, cutoff, threshold time.Time, hasThreshold bool) bool {
	if !cutoff.IsZero() && mtime.Before(cutoff.Add(-logMtimeSlack)) {
		return true
	}
	return hasThreshold && mtime.Before(threshold.Add(-logMtimeSlack))
}

func appendRankedLogRows(dst []rankedLogEntry, stem string, rows []LogEntry) []rankedLogEntry {
	for i, item := range rows {
		dst = append(dst, rankedLogEntry{
			ts:   model.TSKey(item.EffectiveTime(), true),
			loop: stem,
			idx:  i,
			item: item,
		})
	}
	return dst
}

func trimRankedLogs(multi []rankedLogEntry, limit int, threshold time.Time, hasThreshold, truncated bool) (out []rankedLogEntry, nextThreshold time.Time, nextHasThreshold, nextTruncated bool) {
	if limit <= 0 || len(multi) <= limit {
		return multi, threshold, hasThreshold, truncated
	}
	sortRankedLogs(multi)
	multi = multi[len(multi)-limit:]
	if ts, ok := model.ParseISOUTC(multi[0].item.EffectiveTime()); ok {
		return multi, ts, true, true
	}
	return multi, threshold, hasThreshold, true
}

func sortRankedLogs(multi []rankedLogEntry) {
	slices.SortFunc(multi, func(a, b rankedLogEntry) int {
		return cmp.Or(cmp.Compare(a.ts, b.ts), cmp.Compare(a.loop, b.loop), cmp.Compare(a.idx, b.idx))
	})
}

func readOneLogFile(store *fsx.Store, loopName string, errorsOnly bool, runID string, cutoff time.Time, limit int) (items []LogEntry, truncated bool, err error) {
	rel := LogRel(loopName)
	f, _, err := fsx.OpenRegularNoFollow(store.Root(), rel, true)
	if err != nil {
		if fsx.IsNotExist(err) {
			return nil, false, nil
		}
		return nil, false, err
	}
	defer func() { _ = f.Close() }()
	var matched []LogEntry
	_, fileTrunc, err := fsx.ReadLinesReverse(f, maxLogReadBytes, limit, func(ln []byte) bool {
		trimmed := bytes.TrimSpace(ln)
		if len(trimmed) == 0 {
			return false
		}
		entry, derr := DecodeLogEntry(trimmed, rel)
		if derr != nil {
			return false
		}
		if entry.Loop == "" {
			entry.Loop = loopName
			delete(entry.Extra, "loop")
			if len(entry.Extra) == 0 {
				entry.Extra = nil
			}
		}
		if runID != "" && entry.EffectiveRunID() != runID {
			return false
		}
		if !cutoff.IsZero() && !entryMatchesSince(entry, cutoff) {
			return false
		}
		if errorsOnly && !entry.IsError() {
			return false
		}
		matched = append(matched, entry)
		return true
	})
	if err != nil {
		return nil, false, err
	}
	if limit > 0 && len(matched) > limit {
		matched = matched[:limit]
	}
	slices.Reverse(matched)
	return matched, fileTrunc, nil
}

func entryMatchesSince(entry LogEntry, cutoff time.Time) bool {
	if raw := entry.EffectiveTime(); raw != "" {
		ts, ok := model.ParseISOUTC(raw)
		return ok && !ts.Before(cutoff)
	}
	return false
}
