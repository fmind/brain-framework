package retrieve

import (
	"bytes"
	"cmp"
	"fmt"
	"os"
	"slices"
	"strings"
	"time"

	"github.com/fmind/brain-framework/v44/internal/config"
	"github.com/fmind/brain-framework/v44/internal/fsx"
	"github.com/fmind/brain-framework/v44/internal/model"
	"github.com/fmind/brain-framework/v44/internal/state"
)

const maxLogReadBytes = 32 << 20

// LogsOptions configures bf logs.
type LogsOptions struct {
	Loop       string
	ErrorsOnly bool
	RunID      string
	Since      string
	Limit      int
	All        bool
	Now        time.Time
}

// LogsResult is the top-level bf logs JSON envelope.
type LogsResult struct {
	OK        bool             `json:"ok"`
	Brain     string           `json:"brain"`
	Root      string           `json:"root"`
	Loop      string           `json:"loop,omitempty"`
	Count     int              `json:"count"`
	Total     *int             `json:"total,omitempty"`
	Truncated bool             `json:"truncated,omitzero"`
	Items     []map[string]any `json:"items"` //allow:dynamic-map reads and filters heterogeneous JSONL loop log entries
}

// ReadLogs performs strictly read-only reverse-tail inspection of logs/<loop>.jsonl
// (or bounded top-K merge across all loops). --errors excludes exit codes 10 and 75.
func ReadLogs(store *fsx.Store, cfg *config.Config, opts LogsOptions) (LogsResult, error) {
	lp, rid, cutoff, err := validateLogsOpts(&opts)
	if err != nil {
		return LogsResult{}, err
	}
	if lp != "" {
		if _, exists := cfg.Loops[lp]; !exists {
			return LogsResult{}, model.NewUsageError(fmt.Sprintf("unknown loop %q in bf.yaml", lp))
		}
	}
	perLimit := opts.Limit
	if opts.All {
		perLimit = 0
	}
	var selected []map[string]any //allow:dynamic-map reads and filters heterogeneous JSONL loop log entries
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
	items := make([]map[string]any, 0, len(selected)) //allow:dynamic-map reads and filters heterogeneous JSONL loop log entries
	for _, it := range selected {
		if safe, ok := redactor.RedactValue(it).(map[string]any); ok { //allow:dynamic-map reads and filters heterogeneous JSONL loop log entries
			items = append(items, safe)
		}
	}
	var total *int
	if !truncated {
		n := len(items)
		total = &n
	}
	return LogsResult{
		OK:        true,
		Brain:     cfg.Name,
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
	item map[string]any //allow:dynamic-map reads and filters heterogeneous JSONL loop log entries
}

type logFileCandidate struct {
	stem  string
	mtime time.Time
}

const logMtimeSlack = 5 * time.Second

func readAllLogFiles(store *fsx.Store, errorsOnly bool, runID string, cutoff time.Time, limit int) (items []map[string]any, truncated bool, err error) { //allow:dynamic-map reads and filters heterogeneous JSONL loop log entries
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
	out := make([]map[string]any, len(multi)) //allow:dynamic-map reads and filters heterogeneous JSONL loop log entries
	for i, r := range multi {
		out[i] = r.item
	}
	return out, truncated, nil
}

func discoverLogCandidates(store *fsx.Store) ([]logFileCandidate, error) {
	entries, err := readDirSafe(store, state.LogsDirRel)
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
		info, lerr := store.Root().Lstat(state.LogRel(stem))
		if lerr != nil {
			if fsx.IsNotExist(lerr) {
				continue
			}
			return nil, lerr
		}
		if info.Mode()&os.ModeSymlink != 0 {
			return nil, fmt.Errorf("%w: %s", fsx.ErrSymlink, state.LogRel(stem))
		}
		if !info.Mode().IsRegular() {
			return nil, fmt.Errorf("%s: not a regular log file", state.LogRel(stem))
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

func appendRankedLogRows(dst []rankedLogEntry, stem string, rows []map[string]any) []rankedLogEntry { //allow:dynamic-map reads and filters heterogeneous JSONL loop log entries
	for i, item := range rows {
		dst = append(dst, rankedLogEntry{
			ts:   model.TSKey(model.StringField(item, "time"), true),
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
	if ts, ok := model.ParseISOUTC(model.StringField(multi[0].item, "time")); ok {
		return multi, ts, true, true
	}
	return multi, threshold, hasThreshold, true
}

func sortRankedLogs(multi []rankedLogEntry) {
	slices.SortFunc(multi, func(a, b rankedLogEntry) int {
		return cmp.Or(cmp.Compare(a.ts, b.ts), cmp.Compare(a.loop, b.loop), cmp.Compare(a.idx, b.idx))
	})
}

func readOneLogFile(store *fsx.Store, loopName string, errorsOnly bool, runID string, cutoff time.Time, limit int) (items []map[string]any, truncated bool, err error) { //allow:dynamic-map reads and filters heterogeneous JSONL loop log entries
	rel := state.LogRel(loopName)
	f, _, err := fsx.OpenRegularNoFollow(store.Root(), rel, true)
	if err != nil {
		if fsx.IsNotExist(err) {
			return nil, false, nil
		}
		return nil, false, err
	}
	defer func() { _ = f.Close() }()
	// Push filters and bounded limit straight into ReadLinesReverse so default --limit 20
	// avoids decoding full 32 MiB log histories.
	var matched []map[string]any //allow:dynamic-map reads and filters heterogeneous JSONL loop log entries
	_, fileTrunc, err := fsx.ReadLinesReverse(f, maxLogReadBytes, limit, func(ln []byte) bool {
		trimmed := bytes.TrimSpace(ln)
		if len(trimmed) == 0 {
			return false
		}
		obj, err := model.DecodeJSONObjectStrict(trimmed, rel, false)
		if err != nil {
			return false
		}
		if _, has := obj["loop"]; !has {
			obj["loop"] = loopName
		}
		if runID != "" && model.StringField(obj, "run") != runID {
			return false
		}
		if !cutoff.IsZero() && !entryMatchesSince(obj, cutoff) {
			return false
		}
		if errorsOnly && !IsErrorLogEntry(obj) {
			return false
		}
		matched = append(matched, obj)
		return true
	})
	if err != nil {
		return nil, false, err
	}
	// ReadLinesReverse invokes keep on the (limit+1)-th matching line to detect truncation.
	if limit > 0 && len(matched) > limit {
		matched = matched[:limit]
	}
	// ReadLinesReverse yields newest-first; reverse matched to chronological order.
	slices.Reverse(matched)
	return matched, fileTrunc, nil
}

func entryMatchesSince(entry map[string]any, cutoff time.Time) bool { //allow:dynamic-map reads and filters heterogeneous JSONL loop log entries
	for _, key := range []string{"time", "ended", "started"} {
		if raw := model.StringField(entry, key); raw != "" {
			ts, ok := model.ParseISOUTC(raw)
			return ok && !ts.Before(cutoff)
		}
	}
	return false
}

// IsErrorLogEntry reports whether a structured log entry represents a real failure,
// explicitly excluding skipped (exit 10) and deferred (exit 75) runs.
func IsErrorLogEntry(entry map[string]any) bool { //allow:dynamic-map reads and filters heterogeneous JSONL loop log entries
	msg := model.StringField(entry, "message")
	if msg == "loop.skipped" || msg == "loop.deferred" {
		return false
	}
	sev := strings.ToUpper(model.StringField(entry, "severity"))
	if sev == "ERROR" || sev == "CRITICAL" || sev == "FATAL" {
		return true
	}
	if model.StringField(entry, "error") != "" || msg == "loop.failed" {
		return true
	}
	switch ec := entry["exit_code"].(type) {
	case int64:
		return ec != 0 && ec != model.ExitSkipped && ec != model.ExitDeferred
	case int:
		return ec != 0 && ec != model.ExitSkipped && ec != model.ExitDeferred
	case float64:
		return ec != 0 && ec != model.ExitSkipped && ec != model.ExitDeferred
	}
	return false
}
