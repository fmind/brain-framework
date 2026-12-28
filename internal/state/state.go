// Package state manages private per-loop state under .bf/state/loops/<name>.json,
// structured redacted loop logs under logs/<name>.jsonl, and the append-only
// event bus under .bf/state/events.jsonl with per-subsystem locks.
package state

import (
	"bytes"
	"encoding/json/v2"
	"fmt"
	"maps"
	"os"
	"slices"
	"strings"
	"time"

	"github.com/fmind/brain-framework/v44/internal/fsx"
	"github.com/fmind/brain-framework/v44/internal/model"
)

const (
	// StateDirRel is the private root for runtime state.
	StateDirRel = ".bf/state"
	// LoopsStateDirRel holds nested per-loop state JSON files (0600 inside 0700).
	LoopsStateDirRel = ".bf/state/loops"
	// LogsDirRel holds structured per-loop JSONL logs.
	LogsDirRel = "logs"
	// MaxSummaryBytes caps persisted and returned last_run summaries.
	MaxSummaryBytes = 4096
	// MaxStateFileBytes caps a single loop state JSON file.
	MaxStateFileBytes = 1 << 20
	// MaxLogLines caps retained lines per loop log before compaction.
	MaxLogLines = 10_000
	// MaxLogBytes triggers loop log compaction above 16 MiB.
	MaxLogBytes = 16 << 20
	// CompactLogBytes targets 8 MiB after loop log compaction.
	CompactLogBytes = 8 << 20

	stateLockWait = 10 * time.Second
)

var summaryKeepKeys = []string{
	"ok", "records", "added", "updated", "removed", "unchanged",
	"emitted", "written", "notes", "incomplete", "incomplete_missed",
	"ran", "forgotten",
}

// LoopState captures the canonical schema of .bf/state/loops/<name>.json.
type LoopState struct {
	Name                string            `json:"name"`
	Status              string            `json:"status"`
	Updated             string            `json:"updated"`
	EventSeq            int               `json:"event_seq"`
	Paused              bool              `json:"paused"`
	PausedUntil         string            `json:"paused_until"`
	ScheduleLast        map[string]string `json:"schedule_last"`
	LastRun             map[string]any    `json:"last_run"` //allow:dynamic-map stores and compacts opaque loop last_run summary maps
	LastStart           string            `json:"last_start"`
	LastEnd             string            `json:"last_end"`
	LastScheduleEnd     string            `json:"last_schedule_end"`
	LastEventEnd        string            `json:"last_event_end"`
	LastEventOK         string            `json:"last_event_ok"`
	LastSuccess         string            `json:"last_success"`
	LastChange          string            `json:"last_change"`
	LastScheduled       string            `json:"last_scheduled"`
	DeferredSince       string            `json:"deferred_since"`
	DeferredCount       int               `json:"deferred_count,omitzero"`
	FirstFailedAt       string            `json:"first_failed_at"`
	Error               string            `json:"error"`
	Runs                int               `json:"runs"`
	Skips               int               `json:"skips"`
	Failures            int               `json:"failures"`
	ConsecutiveFailures int               `json:"consecutive_failures"`
	ScheduleFailures    int               `json:"schedule_failures"`
	IncompleteRuns      int               `json:"incomplete_runs"`
	EventFailures       int               `json:"event_failures"`
	DeadLettered        int               `json:"dead_lettered"`
	LastDeadLetterSeq   int               `json:"last_dead_letter_seq"`
	PendingEventsMissed int               `json:"pending_events_missed"`
	DurationMs          int               `json:"duration_ms"`
}

// OrphanSet lists orphaned runtime artifacts eligible for pruning.
type OrphanSet struct {
	States []string `json:"states"`
	Dirs   []string `json:"dirs"`
	Locks  []string `json:"locks"`
	Logs   []string `json:"logs"`
}

// Total returns the total count of orphaned items.
func (o OrphanSet) Total() int {
	return len(o.States) + len(o.Dirs) + len(o.Locks) + len(o.Logs)
}

// LoopStateRel returns .bf/state/loops/<name>.json.
func LoopStateRel(name string) string { return LoopsStateDirRel + "/" + name + ".json" }

// LoopDirRel returns the per-loop writable BF_STATE directory .bf/state/<name>.
func LoopDirRel(name string) string { return StateDirRel + "/" + name }

// StateLockRel returns .bf/locks/state-<name>.lock.
func StateLockRel(name string) string { return ".bf/locks/state-" + name + ".lock" }

// LoopLockRel returns .bf/locks/loop-<name>.lock.
func LoopLockRel(name string) string { return ".bf/locks/loop-" + name + ".lock" }

// LogLockRel returns .bf/locks/log-<name>.lock.
func LogLockRel(name string) string { return ".bf/locks/log-" + name + ".lock" }

// WatchLockRel is the unified brain-relative lock serializing active bf watch instances.
const WatchLockRel = ".bf/locks/watch.lock"

// LogRel returns logs/<name>.jsonl.
func LogRel(name string) string { return LogsDirRel + "/" + name + ".jsonl" }

// DefaultLoopState constructs a fresh idle LoopState anchored at eventSeq.
func DefaultLoopState(name string, eventSeq int) *LoopState {
	return &LoopState{
		Name:         name,
		Status:       "idle",
		Updated:      model.NowUTC(time.Time{}),
		EventSeq:     eventSeq,
		ScheduleLast: map[string]string{},
		LastRun:      map[string]any{}, //allow:dynamic-map stores and compacts opaque loop last_run summary maps
	}
}

// CompactSummary redacts secrets and bounds a last_run summary map to 4 KiB.
func CompactSummary(summary map[string]any, secrets []string) map[string]any { //allow:dynamic-map stores and compacts opaque loop last_run summary maps
	if len(summary) == 0 {
		return map[string]any{} //allow:dynamic-map stores and compacts opaque loop last_run summary maps
	}
	redacted := model.NewRedactor(secrets).RedactValue(summary)
	safe, ok := redacted.(map[string]any) //allow:dynamic-map stores and compacts opaque loop last_run summary maps
	if !ok {
		return map[string]any{} //allow:dynamic-map stores and compacts opaque loop last_run summary maps
	}
	if enc, err := model.EncodeJSON(safe); err == nil && len(enc) <= MaxSummaryBytes {
		return safe
	}
	compact := map[string]any{"truncated": true} //allow:dynamic-map stores and compacts opaque loop last_run summary maps
	for _, k := range summaryKeepKeys {
		if v, exists := safe[k]; exists {
			compact[k] = v
		}
	}
	if enc, err := model.EncodeJSON(compact); err == nil && len(enc) <= MaxSummaryBytes {
		return compact
	}
	return map[string]any{"truncated": true} //allow:dynamic-map stores and compacts opaque loop last_run summary maps
}

// IsPaused reports whether st is actively paused at now (indefinitely or before PausedUntil).
func (st *LoopState) IsPaused(now time.Time) bool {
	if st == nil || !st.Paused {
		return false
	}
	if st.PausedUntil == "" {
		return true
	}
	rem, ok := st.PauseRemaining(now)
	return ok && rem > 0
}

// PauseRemaining returns the remaining duration until PausedUntil expires.
func (st *LoopState) PauseRemaining(now time.Time) (time.Duration, bool) {
	if st == nil || !st.Paused || st.PausedUntil == "" {
		return 0, false
	}
	until, ok := model.ParseISOUTC(st.PausedUntil)
	if !ok {
		return 0, false
	}
	rem := until.Sub(now.UTC())
	if rem <= 0 {
		return 0, false
	}
	return rem, true
}

func normalizeLoopState(name string, st *LoopState, now time.Time) *LoopState {
	if st == nil {
		return DefaultLoopState(name, 0)
	}
	out := *st
	out.Name = name
	if out.Status == "" {
		out.Status = "idle"
	}
	if out.ScheduleLast == nil {
		out.ScheduleLast = map[string]string{}
	} else {
		out.ScheduleLast = maps.Clone(out.ScheduleLast)
	}
	out.LastRun = CompactSummary(out.LastRun, nil)
	if out.Error != "" {
		out.Error = model.NewRedactor(nil).Redact(out.Error)
	}
	if !out.IsPaused(now) {
		out.Paused = false
		out.PausedUntil = ""
	}
	return &out
}

// ReadLoopState strictly reads .bf/state/loops/<name>.json read-only.
// Returns (nil, nil) when the file is absent.
func ReadLoopState(store *fsx.Store, name string) (*LoopState, error) {
	raw, err := fsx.ReadRegular(store.Root(), LoopStateRel(name), MaxStateFileBytes, true)
	if err != nil {
		if fsx.IsNotExist(err) {
			return nil, nil //nolint:nilnil // absent loop state returns nil pointer
		}
		return nil, err
	}
	var st LoopState
	if err := json.Unmarshal(raw, &st); err != nil {
		return nil, fmt.Errorf("%s: %w", LoopStateRel(name), err)
	}
	return normalizeLoopState(name, &st, time.Now().UTC()), nil
}

// LoadLoopState returns the loop state or an idle default anchored at defaultSeq
// (or LatestEventSeq when defaultSeq < 0). When allowRecover is true, corrupt JSON falls back to default.
func LoadLoopState(store *fsx.Store, name string, defaultSeq int, allowRecover bool) (*LoopState, error) {
	st, err := ReadLoopState(store, name)
	if err == nil && st != nil {
		return st, nil
	}
	if err != nil && !allowRecover {
		return nil, err
	}
	seq := defaultSeq
	if seq < 0 {
		seq, err = LatestEventSeq(store)
		if err != nil {
			return nil, err
		}
	}
	return DefaultLoopState(name, seq), nil
}

// SaveLoopState writes .bf/state/loops/<name>.json atomically (0600 inside 0700).
// Acquires .bf/locks/state-<name>.lock unless locked is true.
func SaveLoopState(store *fsx.Store, st *LoopState, secrets []string, locked bool) error {
	if !model.NameRe.MatchString(st.Name) {
		return model.NewUsageError("invalid loop name: " + st.Name)
	}
	if !locked {
		lk, err := fsx.AcquireLock(store.Root(), StateLockRel(st.Name), stateLockWait)
		if err != nil {
			return err
		}
		defer func() { _ = lk.Release() }()
	}
	if err := fsx.EnsureDir(store.Root(), LoopsStateDirRel, true); err != nil {
		return err
	}
	cp := *st
	if cp.Status == "" {
		cp.Status = "idle"
	}
	if cp.ScheduleLast == nil {
		cp.ScheduleLast = map[string]string{}
	}
	cp.LastRun = CompactSummary(cp.LastRun, secrets)
	if cp.Error != "" {
		cp.Error = model.NewRedactor(secrets).Redact(cp.Error)
	}
	cp.Updated = model.NowUTC(time.Time{})
	raw, err := model.EncodeJSON(cp)
	if err != nil {
		return err
	}
	_, err = fsx.WriteAtomic(store.Root(), LoopStateRel(cp.Name), append(raw, '\n'), fsx.FileModePrivate, true)
	return err
}

// UpdateLoopState atomically reads, mutates via fn, and persists loop state under state-<name>.lock.
func UpdateLoopState(store *fsx.Store, name string, secrets []string, fn func(st *LoopState)) (*LoopState, error) {
	if !model.NameRe.MatchString(name) {
		return nil, model.NewUsageError("invalid loop name: " + name)
	}
	lk, err := fsx.AcquireLock(store.Root(), StateLockRel(name), stateLockWait)
	if err != nil {
		return nil, err
	}
	defer func() { _ = lk.Release() }()
	st, err := LoadLoopState(store, name, -1, true)
	if err != nil {
		return nil, err
	}
	fn(st)
	st.Name = name
	if err := SaveLoopState(store, st, secrets, true); err != nil {
		return nil, err
	}
	return st, nil
}

// PauseLoops pauses targets indefinitely (until zero) or until the specified UTC timestamp.
func PauseLoops(store *fsx.Store, targets []string, until time.Time) error {
	untilStr := ""
	if !until.IsZero() {
		untilStr = until.UTC().Format(time.RFC3339)
	}
	for _, name := range targets {
		if _, err := UpdateLoopState(store, name, nil, func(st *LoopState) {
			st.Paused = true
			st.PausedUntil = untilStr
		}); err != nil {
			return err
		}
	}
	return nil
}

// ResumeLoops clears pause flags on all target loops.
func ResumeLoops(store *fsx.Store, targets []string) error {
	for _, name := range targets {
		if _, err := UpdateLoopState(store, name, nil, func(st *LoopState) {
			st.Paused = false
			st.PausedUntil = ""
		}); err != nil {
			return err
		}
	}
	return nil
}

// ResetLoops resets error counters/status (when errorsOnly is true) or resets loop
// state completely anchored at the current event head (when errorsOnly is false).
func ResetLoops(store *fsx.Store, targets []string, errorsOnly bool) error {
	var headSeq int
	if !errorsOnly {
		var err error
		headSeq, err = LatestEventSeq(store)
		if err != nil {
			return err
		}
	}
	for _, name := range targets {
		if errorsOnly {
			if _, err := UpdateLoopState(store, name, nil, func(st *LoopState) {
				st.Status = "idle"
				st.Error = ""
				st.FirstFailedAt = ""
				st.ConsecutiveFailures = 0
				st.ScheduleFailures = 0
				st.EventFailures = 0
				st.DeadLettered = 0
				st.LastDeadLetterSeq = 0
				st.DeferredSince = ""
				st.DeferredCount = 0
				st.PendingEventsMissed = 0
			}); err != nil {
				return err
			}
			continue
		}
		if err := SaveLoopState(store, DefaultLoopState(name, headSeq), nil, false); err != nil {
			return err
		}
	}
	return nil
}

// ListOrphans discovers orphaned loop state files, state dirs (excluding loops/),
// lock files, and log files no longer matching knownLoops, knownSources, or knownViews.
// Static unified locks (corpus.lock, watch.lock, events.lock) are never orphans.
func ListOrphans(store *fsx.Store, knownLoops, knownSources, knownViews map[string]bool) OrphanSet {
	var o OrphanSet
	o.States = listOrphanStemFiles(store, LoopsStateDirRel, ".json", knownLoops)
	o.Dirs = listOrphanStateDirs(store, knownLoops)
	o.Logs = listOrphanStemFiles(store, LogsDirRel, ".jsonl", knownLoops)
	o.Locks = listOrphanLocks(store, knownLoops, knownSources, knownViews)
	return o
}

func listOrphanStemFiles(store *fsx.Store, dirRel, suffix string, known map[string]bool) []string {
	entries, err := readPrivateDirEntries(store, dirRel)
	if err != nil {
		return nil
	}
	var out []string
	for _, e := range entries {
		name := e.Name()
		if !strings.HasSuffix(name, suffix) {
			continue
		}
		stem := strings.TrimSuffix(name, suffix)
		if !known[stem] {
			out = append(out, stem)
		}
	}
	slices.Sort(out)
	return out
}

func listOrphanStateDirs(store *fsx.Store, knownLoops map[string]bool) []string {
	entries, err := readPrivateDirEntries(store, StateDirRel)
	if err != nil {
		return nil
	}
	var out []string
	for _, e := range entries {
		if !e.IsDir() {
			continue
		}
		name := e.Name()
		if name == "loops" || knownLoops[name] {
			continue
		}
		out = append(out, name)
	}
	slices.Sort(out)
	return out
}

func listOrphanLocks(store *fsx.Store, knownLoops, knownSources, knownViews map[string]bool) []string {
	entries, err := readPrivateDirEntries(store, ".bf/locks")
	if err != nil {
		return nil
	}
	var out []string
	for _, e := range entries {
		name := e.Name()
		if !strings.HasSuffix(name, ".lock") {
			continue
		}
		if name == "corpus.lock" || name == "watch.lock" || name == "events.lock" {
			continue
		}
		kind, owner := parseLockOwner(name)
		switch kind {
		case "loop", "state", "log":
			if !knownLoops[owner] {
				out = append(out, name)
			}
		case "source":
			if !knownSources[owner] {
				out = append(out, name)
			}
		case "view":
			if !knownViews[owner] {
				out = append(out, name)
			}
		case "export":
			if held, err := fsx.IsLockHeld(store.Root(), ".bf/locks/"+name); err == nil && !held {
				out = append(out, name)
			}
		}
	}
	slices.Sort(out)
	return out
}

func parseLockOwner(lockName string) (kind, owner string) {
	stem := strings.TrimSuffix(lockName, ".lock")
	for _, pfx := range []string{"loop", "state", "log", "source", "view", "export"} {
		if after, ok := strings.CutPrefix(stem, pfx+"-"); ok {
			return pfx, after
		}
	}
	return "", stem
}

func readPrivateDirEntries(store *fsx.Store, rel string) ([]os.DirEntry, error) {
	return fsx.ReadDirNoFollow(store.Root(), rel, true)
}

// PruneOrphans removes orphaned runtime files/dirs (unless dryRun is true),
// skipping any lock files currently held by an active process or failing closed on lock errors.
func PruneOrphans(store *fsx.Store, knownLoops, knownSources, knownViews map[string]bool, dryRun bool) (OrphanSet, error) {
	found := ListOrphans(store, knownLoops, knownSources, knownViews)
	if dryRun {
		return found, nil
	}
	var pruned OrphanSet
	var firstErr error
	noteErr := func(err error) {
		if err != nil && firstErr == nil {
			firstErr = err
		}
	}
	pruned.States = pruneUnlockedFiles(store, found.States, StateLockRel, LoopStateRel, noteErr)
	pruned.Logs = pruneUnlockedFiles(store, found.Logs, LogLockRel, LogRel, noteErr)
	for _, name := range found.Locks {
		if ok, err := fsx.TryUnlinkOrphanLock(store.Root(), name, 0); err != nil {
			noteErr(err)
		} else if ok {
			pruned.Locks = append(pruned.Locks, name)
		}
	}
	for _, name := range found.Dirs {
		held, err := fsx.IsLockHeld(store.Root(), LoopLockRel(name))
		if err != nil {
			noteErr(err)
			continue
		}
		if held {
			continue
		}
		if err := fsx.RemoveTreeNoFollow(store.Root(), LoopDirRel(name)); err == nil {
			pruned.Dirs = append(pruned.Dirs, name)
		} else {
			noteErr(err)
		}
	}
	return pruned, firstErr
}

func pruneUnlockedFiles(store *fsx.Store, names []string, lockRel, targetRel func(string) string, noteErr func(error)) []string {
	var removed []string
	for _, name := range names {
		held, err := fsx.IsLockHeld(store.Root(), lockRel(name))
		if err != nil {
			noteErr(err)
			continue
		}
		if held {
			continue
		}
		if err := fsx.DeleteRegular(store.Root(), targetRel(name)); err == nil {
			removed = append(removed, name)
		} else if !fsx.IsNotExist(err) {
			noteErr(err)
		}
	}
	return removed
}

// LoopLogConfig returns the fsx.JSONLLog settings for logs/<name>.jsonl.
func LoopLogConfig(name string) fsx.JSONLLog {
	return fsx.JSONLLog{
		Rel:          LogRel(name),
		LockRel:      LogLockRel(name),
		MaxLines:     MaxLogLines,
		MaxBytes:     MaxLogBytes,
		CompactBytes: CompactLogBytes,
		LockWait:     stateLockWait,
	}
}

// AppendLoopStderr parses one loop stderr line, redacts secrets, appends to
// logs/<name>.jsonl under log-<name>.lock, and returns sanitized summary text.
func AppendLoopStderr(store *fsx.Store, name, runID string, rawLine []byte, secrets []string) string {
	return AppendLoopStderrBatch(store, name, runID, [][]byte{rawLine}, secrets)
}

// AppendLoopStderrBatch parses, redacts, and appends multiple stderr lines under
// a single log-<name>.lock acquisition, returning the last non-empty sanitized message.
func AppendLoopStderrBatch(store *fsx.Store, name, runID string, rawLines [][]byte, secrets []string) string {
	if len(rawLines) == 0 {
		return ""
	}
	lg := LoopLogConfig(name)
	red := model.NewRedactor(secrets)
	nowISO := model.NowUTC(time.Time{})
	var encoded [][]byte
	lastMsg := ""
	for _, rawLine := range rawLines {
		trimmed := strings.TrimSpace(string(bytes.ToValidUTF8(rawLine, []byte("?"))))
		if trimmed == "" {
			continue
		}
		if strings.HasPrefix(trimmed, "{") {
			if enc, msg, ok := encodeStructuredStderr(red, name, runID, nowISO, trimmed); ok {
				encoded = append(encoded, enc)
				lastMsg = msg
				continue
			}
		}
		cleanMsg := truncateBytes(red.Redact(trimmed), 4096)
		entry := map[string]any{ //allow:dynamic-map stores and compacts opaque loop last_run summary maps
			"time":     nowISO,
			"severity": "WARN",
			"message":  cleanMsg,
			"loop":     name,
			"run":      runID,
		}
		if enc, err := model.EncodeJSONLine(entry); err == nil {
			encoded = append(encoded, enc)
		}
		lastMsg = cleanMsg
	}
	if len(encoded) > 0 {
		_ = lg.Append(store.Root(), encoded, false)
	}
	return lastMsg
}

// AppendLoopRecord writes a structured run-summary entry directly to logs/<name>.jsonl.
func AppendLoopRecord(store *fsx.Store, name string, entry map[string]any, secrets []string) error { //allow:dynamic-map stores and compacts opaque loop last_run summary maps
	safe, ok := model.NewRedactor(secrets).RedactValue(entry).(map[string]any) //allow:dynamic-map stores and compacts opaque loop last_run summary maps
	if !ok {
		return nil
	}
	if _, hasTime := safe["time"]; !hasTime {
		safe["time"] = model.NowUTC(time.Time{})
	}
	safe["loop"] = name
	enc, err := model.EncodeJSONLine(safe)
	if err != nil {
		return err
	}
	return LoopLogConfig(name).Append(store.Root(), [][]byte{enc}, false)
}

func popFirstStr(m map[string]any, keys ...string) string { //allow:dynamic-map stores and compacts opaque loop last_run summary maps
	val := ""
	for _, k := range keys {
		if v, ok := m[k]; ok {
			if val == "" {
				if s, isStr := v.(string); isStr && s != "" {
					val = s
				}
			}
			delete(m, k)
		}
	}
	return val
}

func encodeStructuredStderr(red *model.Redactor, name, runID, nowISO, trimmed string) ([]byte, string, bool) {
	obj, err := model.DecodeJSONObjectStrict([]byte(trimmed), LogRel(name), false)
	if err != nil {
		return nil, "", false
	}
	safe, ok := red.RedactValue(obj).(map[string]any) //allow:dynamic-map stores and compacts opaque loop last_run summary maps
	if !ok {
		return nil, "", false
	}
	ts := popFirstStr(safe, "time", "timestamp", "time_iso")
	if ts == "" {
		ts = nowISO
	}
	sev := popFirstStr(safe, "severity", "level")
	if sev == "" {
		sev = "INFO"
	}
	msg := popFirstStr(safe, "message", "event")
	if msg == "" {
		msg = "log"
	}
	msg = truncateBytes(msg, 4096)
	safe["time"] = ts
	safe["severity"] = strings.ToUpper(sev)
	safe["message"] = msg
	safe["loop"] = name
	safe["run"] = runID
	enc, err := model.EncodeJSONLine(safe)
	if err != nil {
		return nil, "", false
	}
	return enc, msg, true
}

func truncateBytes(s string, maxBytes int) string {
	if len(s) <= maxBytes {
		return s
	}
	return string(model.TrimIncompleteUTF8([]byte(s[:maxBytes])))
}
