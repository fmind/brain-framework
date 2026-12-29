package state

import (
	"bytes"
	"crypto/rand"
	"encoding/hex"
	"fmt"
	"os"
	"slices"

	"github.com/fmind/brain-framework/v45/internal/fsx"
	"github.com/fmind/brain-framework/v45/internal/model"
)

func (b *EventBus) findDedupeHits(wanted map[dedupeKey]bool) (map[dedupeKey]Event, error) {
	hits := map[dedupeKey]Event{}
	if len(wanted) == 0 {
		return hits, nil
	}
	b.mu.Lock()
	if b.useCache {
		defer b.mu.Unlock()
		return b.findDedupeHitsCachedLocked(wanted)
	}
	b.mu.Unlock()
	return scanDedupeHitsBackward(b.store, wanted)
}

func (b *EventBus) findDedupeHitsCachedLocked(wanted map[dedupeKey]bool) (map[dedupeKey]Event, error) {
	var curMtimeNs int64
	var curIno uint64
	var curSize int64
	info, err := b.store.Root().Lstat(EventsRel)
	if err != nil && !fsx.IsNotExist(err) {
		return nil, err
	}
	if err == nil {
		if info.Mode()&os.ModeSymlink != 0 {
			return nil, fmt.Errorf("%w: %s", fsx.ErrSymlink, EventsRel)
		}
		if !info.Mode().IsRegular() {
			return nil, fmt.Errorf("%w: %s", fsx.ErrNonRegular, EventsRel)
		}
		curMtimeNs, curSize, curIno = fsx.FileStat(info)
	}
	if !b.cacheLoaded || curMtimeNs != b.cacheMtimeNs || curIno != b.cacheIno || curSize != b.cacheSize {
		if err := b.preloadDedupeCacheLocked(); err != nil {
			return nil, err
		}
	}
	hits := map[dedupeKey]Event{}
	for k := range wanted {
		if ev, ok := b.dedupeCache[k]; ok {
			hits[k] = ev
		}
	}
	return hits, nil
}

func (b *EventBus) preloadDedupeCacheLocked() error {
	f, info, err := fsx.OpenRegularNoFollow(b.store.Root(), EventsRel, true)
	if err != nil {
		if fsx.IsNotExist(err) {
			b.dedupeCache = make(map[dedupeKey]Event)
			b.dedupeOrder = nil
			b.cacheLoaded = true
			b.cacheMtimeNs = 0
			b.cacheIno = 0
			b.cacheSize = 0
			return nil
		}
		return err
	}
	defer func() { _ = f.Close() }()
	var evs []Event
	if info.Size() > 0 {
		evs, _, err = scanEventsBackward(f, info.Size(), 0)
		if err != nil {
			return err
		}
	}
	b.dedupeCache = make(map[dedupeKey]Event)
	b.dedupeOrder = nil
	for _, ev := range evs {
		if id, ok := ev.Data["id"].(string); ok && id != "" {
			b.putDedupeLocked(dedupeKey{source: ev.Source, kind: ev.Kind, id: id}, ev)
		}
	}
	b.cacheMtimeNs, b.cacheSize, b.cacheIno = fsx.FileStat(info)
	b.cacheLoaded = true
	return nil
}

func (b *EventBus) recordDedupeCache(evs []Event, validated bool) {
	b.mu.Lock()
	defer b.mu.Unlock()
	if !b.useCache {
		return
	}
	if !validated {
		b.cacheLoaded = false
		return
	}
	info, err := b.store.Root().Lstat(EventsRel)
	if err != nil || info.Mode()&os.ModeSymlink != 0 || !info.Mode().IsRegular() {
		b.cacheLoaded = false
		return
	}
	mt, sz, ino := fsx.FileStat(info)
	if b.cacheLoaded && (ino != b.cacheIno || sz < b.cacheSize) {
		// Compaction rotated or shrank events.jsonl; reload the rolling window on next dedupe.
		b.cacheLoaded = false
		return
	}
	b.cacheMtimeNs, b.cacheSize, b.cacheIno = mt, sz, ino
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

func scanDedupeHitsBackward(store *fsx.Store, wanted map[dedupeKey]bool) (map[dedupeKey]Event, error) {
	hits := map[dedupeKey]Event{}
	f, info, err := fsx.OpenRegularNoFollow(store.Root(), EventsRel, true)
	if err != nil {
		if fsx.IsNotExist(err) {
			return hits, nil
		}
		return nil, err
	}
	if info.Size() <= 0 {
		_ = f.Close()
		return hits, nil
	}
	defer func() { _ = f.Close() }()
	ids := map[string]bool{}
	for k := range wanted {
		ids[k.id] = true
	}
	if err := iterBackwardSegments(f, info.Size(), func(seg []byte) bool {
		return matchDedupeSegment(seg, ids, wanted, hits)
	}); err != nil {
		return nil, err
	}
	return hits, nil
}

func matchDedupeSegment(seg []byte, ids map[string]bool, wanted map[dedupeKey]bool, hits map[dedupeKey]Event) bool {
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
		if !wanted[dk] {
			continue
		}
		if _, seen := hits[dk]; !seen {
			hits[dk] = ev
			if len(hits) == len(wanted) {
				return false
			}
		}
	}
	return true
}

func eventBoundsFile(store *fsx.Store) (firstSeq, latestSeq int, err error) {
	f, info, err := fsx.OpenRegularNoFollow(store.Root(), EventsRel, true)
	if err != nil {
		if fsx.IsNotExist(err) {
			return 0, 0, nil
		}
		return 0, 0, err
	}
	defer func() { _ = f.Close() }()
	return boundsFD(f, info.Size())
}

func boundsFD(f *os.File, size int64) (firstSeq, latestSeq int, err error) {
	if size <= 0 {
		return 0, 0, nil
	}
	latestSeq, err = latestSeqFD(f, size)
	if err != nil {
		return 0, 0, err
	}
	if latestSeq <= 0 {
		return 0, 0, nil
	}
	firstSeq, err = firstSeqFD(f, size)
	if err != nil {
		return 0, 0, err
	}
	if firstSeq <= 0 {
		firstSeq = latestSeq
	}
	return firstSeq, latestSeq, nil
}

func latestSeqFD(f *os.File, size int64) (int, error) {
	for _, span := range []int64{eventsReadChunk, MaxEventsFileBytes} {
		off := max(int64(0), size-span)
		raw, err := fsx.PreadExact(f, off, size-off)
		if err != nil {
			return 0, err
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
				return ev.Seq, nil
			}
		}
		if off == 0 {
			break
		}
	}
	return 0, nil
}

func firstSeqFD(f *os.File, size int64) (int, error) {
	minOff := max(int64(0), size-MaxEventsFileBytes)
	for _, span := range []int64{eventsReadChunk, MaxEventsFileBytes} {
		readLen := min(size-minOff, span)
		raw, err := fsx.PreadExact(f, minOff, readLen)
		if err != nil {
			return 0, err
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
				return ev.Seq, nil
			}
		}
		if size-minOff <= span {
			break
		}
	}
	return 0, nil
}

func iterBackwardSegments(f *os.File, size int64, fn func(seg []byte) bool) error {
	minOff := max(int64(0), size-MaxEventsFileBytes)
	pos := size
	var carry []byte
	for pos > minOff {
		step := min(int64(eventsReadChunk), pos-minOff)
		pos -= step
		chunk, err := fsx.PreadExact(f, pos, step)
		if err != nil {
			return err
		}
		buf := make([]byte, len(chunk)+len(carry))
		copy(buf, chunk)
		copy(buf[len(chunk):], carry)
		var seg []byte
		carry, seg = splitBackwardBuf(buf, pos, minOff)
		if len(seg) > 0 && !fn(seg) {
			return nil
		}
	}
	return nil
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

func scanEventsBackward(f *os.File, size int64, floor int) ([]Event, []int, error) {
	var revEvs []Event
	var revSizes []int
	if err := iterBackwardSegments(f, size, func(seg []byte) bool {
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
	}); err != nil {
		return nil, nil, err
	}
	slices.Reverse(revEvs)
	slices.Reverse(revSizes)
	return revEvs, revSizes, nil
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
	data, _ := obj["data"].(map[string]any) //allow:dynamic-map scans and redacts arbitrary event JSON data maps
	if data == nil {
		data = map[string]any{} //allow:dynamic-map scans and redacts arbitrary event JSON data maps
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

func redactMap(m map[string]any) map[string]any { //allow:dynamic-map scans and redacts arbitrary event JSON data maps
	return redactMapWithSecrets(m, nil)
}

func redactMapWithSecrets(m map[string]any, secrets []string) map[string]any { //allow:dynamic-map scans and redacts arbitrary event JSON data maps
	if len(m) == 0 {
		return map[string]any{} //allow:dynamic-map scans and redacts arbitrary event JSON data maps
	}
	if safe, ok := model.NewRedactor(secrets).RedactValue(m).(map[string]any); ok { //allow:dynamic-map scans and redacts arbitrary event JSON data maps
		return safe
	}
	return map[string]any{} //allow:dynamic-map scans and redacts arbitrary event JSON data maps
}

func randHex4() string {
	var b [4]byte
	if _, err := rand.Read(b[:]); err != nil {
		return "00000000"
	}
	return hex.EncodeToString(b[:])
}
