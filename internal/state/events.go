package state

import (
	"bytes"
	"fmt"
	"slices"
	"sync"
	"time"

	"github.com/fmind/brain-framework/v44/internal/fsx"
	"github.com/fmind/brain-framework/v44/internal/model"
)

const (
	// EventsRel is the brain-relative path of the private append-only event bus.
	EventsRel = ".bf/state/events.jsonl"
	// EventsLockRel serializes appends, tail heals, and compaction of events.jsonl.
	EventsLockRel = ".bf/locks/events.lock"
	// MaxEvents retains up to 10,000 events during compaction.
	MaxEvents = 10_000
	// CompactEventsBytes triggers compaction above 16 MiB.
	CompactEventsBytes = 16 << 20
	// MaxEventsFileBytes caps reverse event scans at 32 MiB.
	MaxEventsFileBytes = 32 << 20
	// MaxEventLineBytes caps a single encoded event line at 1 MiB.
	MaxEventLineBytes = 1 << 20
	// MaxEmitBatchBytes caps one loop emit payload at 4 MiB.
	MaxEmitBatchBytes = 4 << 20
	// MaxEmitEvents caps one loop emit batch at 1,000 events.
	MaxEmitEvents = 1_000

	eventsReadChunk = 64 << 10
	dedupeCap       = 10_000
)

// Event represents one record stored in .bf/state/events.jsonl.
type Event struct {
	Seq    int            `json:"seq"`
	ID     string         `json:"id"`
	Time   string         `json:"time"`
	Kind   string         `json:"kind"`
	Source string         `json:"source"`
	Data   map[string]any `json:"data"` //allow:dynamic-map event envelope carries arbitrary JSON data payload
}

// EventEntry holds a candidate event kind and payload for batch emission.
type EventEntry struct {
	Kind string
	Data map[string]any //allow:dynamic-map event envelope carries arbitrary JSON data payload
}

// EmitOptions controls EventBus.EmitBatch behavior.
type EmitOptions struct {
	Dedupe         bool
	DryRun         bool
	Now            time.Time
	Secrets        []string
	ReturnExisting bool
}

// ListEventsOptions configures read-only bf events inspection.
type ListEventsOptions struct {
	HasSince        bool
	Since           int
	Kind            string
	Source          string
	ExcludeKinds    []string
	IncludeInternal bool
	Limit           int
	All             bool
}

// ListEventsResult is the top-level bf events JSON envelope.
type ListEventsResult struct {
	OK             bool     `json:"ok"`
	Brain          string   `json:"brain"`
	Root           string   `json:"root"`
	EventsSeq      int      `json:"events_seq"`
	FirstSeq       int      `json:"first_seq"`
	Count          int      `json:"count"`
	Total          *int     `json:"total,omitempty"`
	Truncated      bool     `json:"truncated,omitzero"`
	ExcludedKinds  []string `json:"excluded_kinds,omitempty"`
	ExcludedEvents int      `json:"excluded_events,omitzero"`
	Items          []Event  `json:"items"`
}

type dedupeKey struct {
	source string
	kind   string
	id     string
}

// EventBus appends, deduplicates, compacts, and reads events from .bf/state/events.jsonl.
type EventBus struct {
	store *fsx.Store
	log   fsx.JSONLLog

	mu           sync.Mutex
	useCache     bool
	cacheLoaded  bool
	cacheMtimeNs int64
	cacheIno     uint64
	cacheSize    int64
	dedupeOrder  []dedupeKey
	dedupeCache  map[dedupeKey]Event
}

// NewEventBus constructs an EventBus bound to store.
func NewEventBus(store *fsx.Store) *EventBus {
	return &EventBus{
		store: store,
		log: fsx.JSONLLog{
			Rel:          EventsRel,
			LockRel:      EventsLockRel,
			MaxLines:     MaxEvents,
			MaxBytes:     CompactEventsBytes,
			CompactBytes: CompactEventsBytes >> 1,
			LockWait:     stateLockWait,
		},
	}
}

// EnableDedupeCache enables an in-memory rolling (source, kind, data.id) dedupe map
// for long-lived watch processes to avoid backward file scans on every event emit.
func (b *EventBus) EnableDedupeCache() {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.useCache = true
	if b.dedupeCache == nil {
		b.dedupeCache = make(map[dedupeKey]Event)
	}
}

// EmitBatch validates, redacts, deduplicates, and atomically appends entries.
// Returns written (or existing if ReturnExisting with single entry) events and deduped flag.
func (b *EventBus) EmitBatch(source string, entries []EventEntry, opts EmitOptions) (written []Event, deduped bool, err error) {
	if len(entries) == 0 {
		return nil, false, nil
	}
	if !model.NameRe.MatchString(source) {
		return nil, false, model.NewUsageError("event source must start with a lowercase letter and use lowercase letters, digits, or '-'")
	}
	prepared, wanted, err := prepareEventEntries(entries, source, opts)
	if err != nil {
		return nil, false, err
	}
	if opts.DryRun {
		_, latest, err := eventBoundsFile(b.store)
		if err != nil {
			return nil, false, err
		}
		existing, err := b.findDedupeHits(wanted)
		if err != nil {
			return nil, false, err
		}
		evs, _, didDedupe, err := planEvents(latest, existing, source, prepared, opts)
		return evs, didDedupe, err
	}
	lk, err := fsx.AcquireLock(b.store.Root(), EventsLockRel, stateLockWait)
	if err != nil {
		return nil, false, err
	}
	defer func() { _ = lk.Release() }()
	_, latest, err := eventBoundsFile(b.store)
	if err != nil {
		return nil, false, err
	}
	existing, err := b.findDedupeHits(wanted)
	if err != nil {
		return nil, false, err
	}
	evs, lines, didDedupe, err := planEvents(latest, existing, source, prepared, opts)
	if err != nil {
		return nil, false, err
	}
	if len(lines) > 0 {
		if err := b.log.Append(b.store.Root(), lines, true); err != nil {
			return nil, false, err
		}
		b.recordDedupeCache(evs, len(wanted) > 0)
	}
	return evs, didDedupe, nil
}

// EmitOutputEvents validates all JSONL lines emitted on a loop's stdout (<= 4 MiB,
// <= 1,000 events) and batch-appends them with dedupe enabled.
func (b *EventBus) EmitOutputEvents(source, defaultKind string, outBytes []byte, secrets []string) (int, error) {
	if len(outBytes) > MaxEmitBatchBytes {
		return 0, fmt.Errorf("loops.%s: emitted output exceeds %d bytes", source, MaxEmitBatchBytes)
	}
	var entries []EventEntry
	for idx, raw := range bytes.Split(outBytes, []byte{'\n'}) {
		trimmed := bytes.TrimSpace(raw)
		if len(trimmed) == 0 {
			continue
		}
		if len(entries) >= MaxEmitEvents {
			return 0, fmt.Errorf("loops.%s: emitted output exceeds %d events", source, MaxEmitEvents)
		}
		entry, err := ParseEmittedEvent(trimmed, defaultKind, fmt.Sprintf("loops.%s line %d", source, idx+1))
		if err != nil {
			return 0, err
		}
		entries = append(entries, entry)
	}
	if len(entries) == 0 {
		return 0, nil
	}
	written, _, err := b.EmitBatch(source, entries, EmitOptions{Dedupe: true, Secrets: secrets})
	return len(written), err
}

// ParseEmittedEvent decodes one emitted JSONL event object line.
func ParseEmittedEvent(raw []byte, defaultKind, label string) (EventEntry, error) {
	obj, err := model.DecodeJSONObjectStrict(raw, label, true)
	if err != nil {
		return EventEntry{}, err
	}
	rawKind := ""
	if rk, ok := obj["kind"]; ok && rk != nil {
		s, isStr := rk.(string)
		if !isStr {
			return EventEntry{}, model.NewUsageError(label + ": event kind must be a string")
		}
		rawKind = s
	}
	kind := rawKind
	if kind == "" {
		kind = defaultKind
	}
	if !model.EventKindRe.MatchString(kind) {
		return EventEntry{}, model.NewUsageError(label + ": invalid event kind " + kind)
	}
	data := obj
	if sub, ok := obj["data"].(map[string]any); ok && rawKind != "" { //allow:dynamic-map event envelope carries arbitrary JSON data payload
		data = sub
	} else {
		delete(data, "kind")
	}
	return EventEntry{Kind: kind, Data: data}, nil
}

// EventBounds returns (firstSeq, latestSeq) of surviving events read-only.
func EventBounds(store *fsx.Store) (firstSeq, latestSeq int, err error) {
	return eventBoundsFile(store)
}

// LatestEventSeq returns the highest valid seq in .bf/state/events.jsonl (0 if absent/empty).
func LatestEventSeq(store *fsx.Store) (int, error) {
	_, latest, err := eventBoundsFile(store)
	return latest, err
}

// ReadEventsWindow reads valid events strictly newer than afterSeq on one fd,
// returning (events, latestSeq, firstSeq, lineByteSizes, err).
func ReadEventsWindow(store *fsx.Store, afterSeq int, healCursor bool) (events []Event, latestSeq, firstSeq int, sizes []int, err error) {
	f, info, err := fsx.OpenRegularNoFollow(store.Root(), EventsRel, true)
	if err != nil {
		if fsx.IsNotExist(err) {
			return nil, 0, 0, nil, nil
		}
		return nil, 0, 0, nil, err
	}
	defer func() { _ = f.Close() }()
	size := info.Size()
	if size <= 0 {
		return nil, 0, 0, nil, nil
	}
	firstSeq, latestSeq, err = boundsFD(f, size)
	if err != nil {
		return nil, 0, 0, nil, err
	}
	if latestSeq <= 0 {
		return nil, 0, 0, nil, nil
	}
	floor := afterSeq
	if healCursor && afterSeq > latestSeq {
		floor = 0
	}
	if floor >= latestSeq {
		return nil, latestSeq, firstSeq, nil, nil
	}
	events, sizes, err = scanEventsBackward(f, size, floor)
	if err != nil {
		return nil, 0, 0, nil, err
	}
	return events, latestSeq, firstSeq, sizes, nil
}

// ListEvents performs strictly read-only inspection of .bf/state/events.jsonl.
// Internal "notes.built" events are hidden by default unless IncludeInternal is true or Kind is explicitly requested.
func ListEvents(store *fsx.Store, brainName string, opts ListEventsOptions) (ListEventsResult, error) {
	if err := validateListEventsOpts(&opts); err != nil {
		return ListEventsResult{}, err
	}
	excl := make(map[string]bool, len(opts.ExcludeKinds)+1)
	for _, k := range opts.ExcludeKinds {
		excl[k] = true
	}
	if !opts.IncludeInternal && opts.Kind == "" {
		excl["notes.built"] = true
	}
	after := 0
	if opts.HasSince {
		after = opts.Since
	}
	scan, err := scanFilteredEvents(store, after, opts, excl)
	if err != nil {
		return ListEventsResult{}, err
	}
	filtered, latest, first, excludedEvents, truncated := scan.selected, scan.latest, scan.first, scan.excludedEvents, scan.truncated
	items := make([]Event, len(filtered))
	for i, e := range filtered {
		e.Data = redactMap(e.Data)
		items[i] = e
	}
	var exclSlice []string
	if excludedEvents > 0 && len(excl) > 0 {
		for k := range excl {
			exclSlice = append(exclSlice, k)
		}
		slices.Sort(exclSlice)
	}
	var total *int
	if !truncated {
		n := len(items)
		total = &n
	}
	return ListEventsResult{
		OK:             true,
		Brain:          brainName,
		Root:           store.RootPath(),
		EventsSeq:      latest,
		FirstSeq:       first,
		Count:          len(items),
		Total:          total,
		Truncated:      truncated,
		ExcludedKinds:  exclSlice,
		ExcludedEvents: excludedEvents,
		Items:          items,
	}, nil
}

type eventScanResult struct {
	selected       []Event
	latest         int
	first          int
	excludedEvents int
	truncated      bool
}

func scanFilteredEvents(store *fsx.Store, after int, opts ListEventsOptions, excl map[string]bool) (eventScanResult, error) {
	f, info, err := fsx.OpenRegularNoFollow(store.Root(), EventsRel, true)
	if err != nil {
		if fsx.IsNotExist(err) {
			return eventScanResult{}, nil
		}
		return eventScanResult{}, err
	}
	defer func() { _ = f.Close() }()
	size := info.Size()
	if size <= 0 {
		return eventScanResult{}, nil
	}
	first, latest, err := boundsFD(f, size)
	if err != nil {
		return eventScanResult{}, err
	}
	if latest <= 0 || after >= latest {
		return eventScanResult{latest: latest, first: first}, nil
	}
	stopEarly := !opts.All && !opts.HasSince
	var rev []Event
	var excludedEvents int
	var truncated bool
	if err := iterBackwardSegments(f, size, func(seg []byte) bool {
		return scanFilteredSegment(seg, after, opts, excl, stopEarly, &rev, &excludedEvents, &truncated)
	}); err != nil {
		return eventScanResult{}, err
	}
	slices.Reverse(rev)
	if !opts.All && opts.HasSince && len(rev) > opts.Limit {
		truncated = true
		rev = rev[:opts.Limit]
	}
	return eventScanResult{
		selected:       rev,
		latest:         latest,
		first:          first,
		excludedEvents: excludedEvents,
		truncated:      truncated,
	}, nil
}

func scanFilteredSegment(seg []byte, after int, opts ListEventsOptions, excl map[string]bool, stopEarly bool, rev *[]Event, excludedEvents *int, truncated *bool) bool {
	lines := bytes.Split(seg, []byte{'\n'})
	for _, ln := range slices.Backward(lines) {
		ev, ok := parseEventLine(ln)
		if !ok {
			continue
		}
		if ev.Seq <= after {
			return false
		}
		if !matchesEventFilters(ev, opts, excl, excludedEvents) {
			continue
		}
		if stopEarly && len(*rev) >= opts.Limit {
			*truncated = true
			return false
		}
		*rev = append(*rev, ev)
	}
	return true
}

func matchesEventFilters(ev Event, opts ListEventsOptions, excl map[string]bool, excludedEvents *int) bool {
	if opts.Kind != "" && ev.Kind != opts.Kind {
		return false
	}
	if opts.Source != "" && ev.Source != opts.Source {
		return false
	}
	if opts.Kind == "" && excl[ev.Kind] {
		*excludedEvents++
		return false
	}
	return true
}

func validateListEventsOpts(opts *ListEventsOptions) error {
	if opts.HasSince && opts.Since < 0 {
		return model.NewUsageError("--since must be a non-negative integer")
	}
	if !opts.All {
		if opts.Limit == 0 {
			opts.Limit = 20
		}
		if opts.Limit < 1 || opts.Limit > model.MaxQueryLimit {
			return model.NewUsageError(fmt.Sprintf("--limit must be 1..%d", model.MaxQueryLimit))
		}
	}
	if opts.Kind != "" && !model.EventKindRe.MatchString(opts.Kind) {
		return model.NewUsageError("--kind must match ^[a-z][a-z0-9._-]{0,127}$")
	}
	for _, ek := range opts.ExcludeKinds {
		if !model.EventKindRe.MatchString(ek) {
			return model.NewUsageError("--exclude-kind must match ^[a-z][a-z0-9._-]{0,127}$")
		}
	}
	if opts.Source != "" && !model.NameRe.MatchString(opts.Source) {
		return model.NewUsageError("--source must use lowercase letters, digits, and hyphens")
	}
	return nil
}

func prepareEventEntries(entries []EventEntry, source string, opts EmitOptions) (prepared []EventEntry, wanted map[dedupeKey]bool, err error) {
	wanted = map[dedupeKey]bool{}
	prepared = make([]EventEntry, 0, len(entries))
	for _, ent := range entries {
		if !model.EventKindRe.MatchString(ent.Kind) {
			return nil, nil, model.NewUsageError("invalid event kind: " + ent.Kind)
		}
		data := ent.Data
		if data == nil {
			data = map[string]any{} //allow:dynamic-map event envelope carries arbitrary JSON data payload
		}
		cleaned, err := model.SanitizeRecordStrings(data, "event")
		if err != nil {
			return nil, nil, err
		}
		if cm, ok := cleaned.(map[string]any); ok { //allow:dynamic-map event envelope carries arbitrary JSON data payload
			data = cm
		}
		safe := redactMapWithSecrets(data, opts.Secrets)
		if opts.Dedupe {
			if id, ok := safe["id"].(string); ok && id != "" {
				wanted[dedupeKey{source: source, kind: ent.Kind, id: id}] = true
			}
		}
		prepared = append(prepared, EventEntry{Kind: ent.Kind, Data: safe})
	}
	return prepared, wanted, nil
}

func planEvents(
	prevSeq int,
	existing map[dedupeKey]Event,
	source string,
	prepared []EventEntry,
	opts EmitOptions,
) (written []Event, lines [][]byte, didDedupe bool, err error) {
	seq := prevSeq
	ts := model.NowUTC(opts.Now)
	for _, ent := range prepared {
		var dk dedupeKey
		hasDK := false
		if opts.Dedupe {
			if id, ok := ent.Data["id"].(string); ok && id != "" {
				dk = dedupeKey{source: source, kind: ent.Kind, id: id}
				hasDK = true
			}
		}
		if hasDK {
			if prev, exists := existing[dk]; exists {
				didDedupe = true
				if opts.ReturnExisting && len(prepared) == 1 {
					return []Event{prev}, nil, true, nil
				}
				continue
			}
		}
		seq++
		ev := Event{
			Seq:    seq,
			ID:     fmt.Sprintf("evt-%d-%s", seq, randHex4()),
			Time:   ts,
			Kind:   ent.Kind,
			Source: source,
			Data:   ent.Data,
		}
		raw, err := model.EncodeJSONLine(ev)
		if err != nil {
			return nil, nil, didDedupe, err
		}
		if len(raw) > MaxEventLineBytes {
			return nil, nil, didDedupe, fmt.Errorf("%s: event exceeds %d bytes", EventsRel, MaxEventLineBytes)
		}
		lines = append(lines, raw)
		written = append(written, ev)
		if hasDK {
			existing[dk] = ev
		}
	}
	return written, lines, didDedupe, nil
}
