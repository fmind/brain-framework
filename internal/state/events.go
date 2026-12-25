package state

import (
	"bytes"
	"crypto/rand"
	"encoding/hex"
	"fmt"
	"os"
	"slices"
	"sync"
	"time"

	"github.com/fmind/brain-framework/v41/internal/fsx"
	"github.com/fmind/brain-framework/v41/internal/model"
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
	Data   map[string]any `json:"data"`
}

// EventEntry holds a candidate event kind and payload for batch emission.
type EventEntry struct {
	Kind string
	Data map[string]any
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
	Total          int      `json:"total"`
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

	mu          sync.Mutex
	useCache    bool
	cacheLoaded bool
	cacheIno    uint64
	cacheSize   int64
	dedupeOrder []dedupeKey
	dedupeCache map[dedupeKey]Event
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
		_, latest := eventBoundsFile(b.store)
		existing := b.findDedupeHits(wanted)
		evs, _, didDedupe, err := planEvents(latest, existing, source, prepared, opts)
		return evs, didDedupe, err
	}
	lk, err := fsx.AcquireLock(b.store.Root(), EventsLockRel, stateLockWait)
	if err != nil {
		return nil, false, err
	}
	defer func() { _ = lk.Release() }()
	_, latest := eventBoundsFile(b.store)
	existing := b.findDedupeHits(wanted)
	evs, lines, didDedupe, err := planEvents(latest, existing, source, prepared, opts)
	if err != nil {
		return nil, false, err
	}
	if len(lines) > 0 {
		if err := b.log.Append(b.store.Root(), lines, true); err != nil {
			return nil, false, err
		}
		b.recordDedupeCache(evs)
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
	if sub, ok := obj["data"].(map[string]any); ok && rawKind != "" {
		data = sub
	} else {
		delete(data, "kind")
	}
	return EventEntry{Kind: kind, Data: data}, nil
}

// EventBounds returns (firstSeq, latestSeq) of surviving events read-only.
func EventBounds(store *fsx.Store) (firstSeq, latestSeq int) {
	return eventBoundsFile(store)
}

// LatestEventSeq returns the highest valid seq in .bf/state/events.jsonl (0 if absent/empty).
func LatestEventSeq(store *fsx.Store) int {
	_, latest := eventBoundsFile(store)
	return latest
}

// ReadEventsWindow reads valid events strictly newer than afterSeq on one fd,
// returning (events, latestSeq, firstSeq, lineByteSizes).
func ReadEventsWindow(store *fsx.Store, afterSeq int, healCursor bool) (events []Event, latestSeq, firstSeq int, sizes []int) {
	f, info, err := fsx.OpenRegularNoFollow(store.Root(), EventsRel, true)
	if err != nil {
		return nil, 0, 0, nil
	}
	defer func() { _ = f.Close() }()
	size := info.Size()
	if size <= 0 {
		return nil, 0, 0, nil
	}
	firstSeq, latestSeq = boundsFD(f, size)
	if latestSeq <= 0 {
		return nil, 0, 0, nil
	}
	floor := afterSeq
	if healCursor && afterSeq > latestSeq {
		floor = 0
	}
	if floor >= latestSeq {
		return nil, latestSeq, firstSeq, nil
	}
	events, sizes = scanEventsBackward(f, size, floor)
	return events, latestSeq, firstSeq, sizes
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
	scan := scanFilteredEvents(store, after, opts, excl)
	filtered, latest, first, excludedEvents, total, truncated := scan.selected, scan.latest, scan.first, scan.excludedEvents, scan.total, scan.truncated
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
	total          int
	truncated      bool
}

func scanFilteredEvents(store *fsx.Store, after int, opts ListEventsOptions, excl map[string]bool) eventScanResult {
	f, info, err := fsx.OpenRegularNoFollow(store.Root(), EventsRel, true)
	if err != nil {
		return eventScanResult{}
	}
	defer func() { _ = f.Close() }()
	size := info.Size()
	if size <= 0 {
		return eventScanResult{}
	}
	first, latest := boundsFD(f, size)
	if latest <= 0 || after >= latest {
		return eventScanResult{latest: latest, first: first}
	}
	stopEarly := !opts.All && !opts.HasSince
	var rev []Event
	var excludedEvents, total int
	var truncated bool
	iterBackwardSegments(f, size, func(seg []byte) bool {
		lines := bytes.Split(seg, []byte{'\n'})
		for _, ln := range slices.Backward(lines) {
			ev, ok := parseEventLine(ln)
			if !ok {
				continue
			}
			if ev.Seq <= after {
				return false
			}
			if !matchesEventFilters(ev, opts, excl, &excludedEvents) {
				continue
			}
			total++
			if stopEarly && len(rev) >= opts.Limit {
				truncated = true
				continue
			}
			rev = append(rev, ev)
		}
		return true
	})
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
		total:          total,
		truncated:      truncated,
	}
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
			data = map[string]any{}
		}
		cleaned, err := model.SanitizeRecordStrings(data, "event")
		if err != nil {
			return nil, nil, err
		}
		if cm, ok := cleaned.(map[string]any); ok {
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

func (b *EventBus) findDedupeHits(wanted map[dedupeKey]bool) map[dedupeKey]Event {
	hits := map[dedupeKey]Event{}
	if len(wanted) == 0 {
		return hits
	}
	b.mu.Lock()
	if b.useCache {
		var curIno uint64
		var curSize int64
		if info, err := b.store.Root().Lstat(EventsRel); err == nil {
			_, curSize, curIno = fsx.FileStat(info)
		}
		if !b.cacheLoaded || curIno != b.cacheIno || curSize != b.cacheSize {
			b.preloadDedupeCacheLocked(curIno, curSize)
		}
		for k := range wanted {
			if ev, ok := b.dedupeCache[k]; ok {
				hits[k] = ev
			}
		}
		b.mu.Unlock()
		return hits
	}
	b.mu.Unlock()
	return scanDedupeHitsBackward(b.store, wanted)
}

func (b *EventBus) preloadDedupeCacheLocked(ino uint64, size int64) {
	b.dedupeCache = make(map[dedupeKey]Event)
	b.dedupeOrder = nil
	b.cacheLoaded = true
	b.cacheIno = ino
	b.cacheSize = size
	evs := readEventsAll(b.store)
	for _, ev := range evs {
		if id, ok := ev.Data["id"].(string); ok && id != "" {
			b.putDedupeLocked(dedupeKey{source: ev.Source, kind: ev.Kind, id: id}, ev)
		}
	}
}

func (b *EventBus) recordDedupeCache(evs []Event) {
	b.mu.Lock()
	defer b.mu.Unlock()
	if !b.useCache {
		return
	}
	if info, err := b.store.Root().Lstat(EventsRel); err == nil {
		_, b.cacheSize, b.cacheIno = fsx.FileStat(info)
	}
	for _, ev := range evs {
		if id, ok := ev.Data["id"].(string); ok && id != "" {
			b.putDedupeLocked(dedupeKey{source: ev.Source, kind: ev.Kind, id: id}, ev)
		}
	}
}

func (b *EventBus) putDedupeLocked(k dedupeKey, ev Event) {
	if _, exists := b.dedupeCache[k]; !exists {
		b.dedupeOrder = append(b.dedupeOrder, k)
		for len(b.dedupeOrder) > dedupeCap {
			oldest := b.dedupeOrder[0]
			b.dedupeOrder = b.dedupeOrder[1:]
			delete(b.dedupeCache, oldest)
		}
	}
	b.dedupeCache[k] = ev
}

func scanDedupeHitsBackward(store *fsx.Store, wanted map[dedupeKey]bool) map[dedupeKey]Event {
	hits := map[dedupeKey]Event{}
	f, info, err := fsx.OpenRegularNoFollow(store.Root(), EventsRel, true)
	if err != nil || info.Size() <= 0 {
		if f != nil {
			_ = f.Close()
		}
		return hits
	}
	defer func() { _ = f.Close() }()
	ids := map[string]bool{}
	for k := range wanted {
		ids[k.id] = true
	}
	iterBackwardSegments(f, info.Size(), func(seg []byte) bool {
		lines := bytes.Split(seg, []byte{'\n'})
		for _, ln := range slices.Backward(lines) {
			ev, ok := parseEventLine(ln)
			if !ok {
				continue
			}
			id, _ := ev.Data["id"].(string)
			if !ids[id] {
				continue
			}
			dk := dedupeKey{source: ev.Source, kind: ev.Kind, id: id}
			if wanted[dk] {
				if _, seen := hits[dk]; !seen {
					hits[dk] = ev
					if len(hits) == len(wanted) {
						return false
					}
				}
			}
		}
		return true
	})
	return hits
}

func eventBoundsFile(store *fsx.Store) (firstSeq, latestSeq int) {
	f, info, err := fsx.OpenRegularNoFollow(store.Root(), EventsRel, true)
	if err != nil {
		return 0, 0
	}
	defer func() { _ = f.Close() }()
	return boundsFD(f, info.Size())
}

func boundsFD(f *os.File, size int64) (firstSeq, latestSeq int) {
	if size <= 0 {
		return 0, 0
	}
	latestSeq = latestSeqFD(f, size)
	if latestSeq <= 0 {
		return 0, 0
	}
	firstSeq = firstSeqFD(f, size)
	if firstSeq <= 0 {
		firstSeq = latestSeq
	}
	return firstSeq, latestSeq
}

func latestSeqFD(f *os.File, size int64) int {
	for _, span := range []int64{eventsReadChunk, MaxEventsFileBytes} {
		off := max(int64(0), size-span)
		raw, err := fsx.PreadExact(f, off, size-off)
		if err != nil {
			return 0
		}
		if off > 0 {
			_, after, ok := bytes.Cut(raw, []byte{'\n'})
			if !ok {
				raw = nil
			} else {
				raw = after
			}
		}
		lines := bytes.Split(raw, []byte{'\n'})
		for _, ln := range slices.Backward(lines) {
			if ev, ok := parseEventLine(ln); ok {
				return ev.Seq
			}
		}
		if off == 0 {
			break
		}
	}
	return 0
}

func firstSeqFD(f *os.File, size int64) int {
	minOff := max(int64(0), size-MaxEventsFileBytes)
	for _, span := range []int64{eventsReadChunk, MaxEventsFileBytes} {
		readLen := min(size-minOff, span)
		raw, err := fsx.PreadExact(f, minOff, readLen)
		if err != nil {
			return 0
		}
		if minOff > 0 {
			_, after, ok := bytes.Cut(raw, []byte{'\n'})
			if !ok {
				raw = nil
			} else {
				raw = after
			}
		}
		for ln := range bytes.SplitSeq(raw, []byte{'\n'}) {
			if ev, ok := parseEventLine(ln); ok {
				return ev.Seq
			}
		}
		if size-minOff <= span {
			break
		}
	}
	return 0
}

func iterBackwardSegments(f *os.File, size int64, fn func(seg []byte) bool) {
	minOff := max(int64(0), size-MaxEventsFileBytes)
	pos := size
	var carry []byte
	for pos > minOff {
		step := min(int64(eventsReadChunk), pos-minOff)
		pos -= step
		chunk, err := fsx.PreadExact(f, pos, step)
		if err != nil {
			return
		}
		buf := make([]byte, len(chunk)+len(carry))
		copy(buf, chunk)
		copy(buf[len(chunk):], carry)
		var seg []byte
		carry, seg = splitBackwardBuf(buf, pos, minOff)
		if len(seg) > 0 && !fn(seg) {
			return
		}
	}
}

func splitBackwardBuf(buf []byte, pos, minOff int64) (carry, seg []byte) {
	if pos > minOff {
		before, after, ok := bytes.Cut(buf, []byte{'\n'})
		if !ok {
			return buf, nil
		}
		return before, after
	}
	if minOff > 0 {
		_, after, ok := bytes.Cut(buf, []byte{'\n'})
		if !ok {
			return nil, nil
		}
		return nil, after
	}
	return nil, buf
}

func readEventsAll(store *fsx.Store) []Event {
	evs, _, _, _ := ReadEventsWindow(store, 0, false) //nolint:dogsled // preload only needs event slice
	return evs
}

func scanEventsBackward(f *os.File, size int64, floor int) ([]Event, []int) {
	var revEvs []Event
	var revSizes []int
	iterBackwardSegments(f, size, func(seg []byte) bool {
		lines := bytes.Split(seg, []byte{'\n'})
		for _, ln := range slices.Backward(lines) {
			ev, ok := parseEventLine(ln)
			if !ok {
				continue
			}
			if ev.Seq <= floor {
				return false
			}
			revEvs = append(revEvs, ev)
			revSizes = append(revSizes, len(ln)+1)
		}
		return true
	})
	slices.Reverse(revEvs)
	slices.Reverse(revSizes)
	return revEvs, revSizes
}

func parseEventLine(raw []byte) (Event, bool) {
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 || bytes.IndexByte(trimmed, 0) >= 0 {
		return Event{}, false
	}
	obj, err := model.DecodeJSONObjectStrict(trimmed, EventsRel, false)
	if err != nil {
		return Event{}, false
	}
	seq, ok := asPositiveInt(obj["seq"])
	if !ok {
		return Event{}, false
	}
	data, _ := obj["data"].(map[string]any)
	if data == nil {
		data = map[string]any{}
	}
	return Event{
		Seq:    seq,
		ID:     model.StringField(obj, "id"),
		Time:   model.StringField(obj, "time"),
		Kind:   model.StringField(obj, "kind"),
		Source: model.StringField(obj, "source"),
		Data:   data,
	}, true
}

func asPositiveInt(v any) (int, bool) {
	switch n := v.(type) {
	case int64:
		return int(n), n > 0
	case int:
		return n, n > 0
	case float64:
		return int(n), n > 0 && n == float64(int(n))
	default:
		return 0, false
	}
}

func redactMap(m map[string]any) map[string]any {
	return redactMapWithSecrets(m, nil)
}

func redactMapWithSecrets(m map[string]any, secrets []string) map[string]any {
	if len(m) == 0 {
		return map[string]any{}
	}
	if safe, ok := model.NewRedactor(secrets).RedactValue(m).(map[string]any); ok {
		return safe
	}
	return map[string]any{}
}

func randHex4() string {
	var b [4]byte
	if _, err := rand.Read(b[:]); err != nil {
		return "00000000"
	}
	return hex.EncodeToString(b[:])
}
