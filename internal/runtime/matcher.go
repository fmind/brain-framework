package runtime

import (
	"fmt"
	"slices"
	"strings"
	"time"

	"github.com/fmind/brain-framework/v41/internal/config"
	"github.com/fmind/brain-framework/v41/internal/state"
)

const (
	// CursorFlushSeqs flushes an idle loop's event cursor after 2,000 skipped events.
	CursorFlushSeqs = 2_000
	// CursorFlushBytes flushes an idle loop's event cursor after 4 MiB of skipped events.
	CursorFlushBytes = 4 << 20
	// MaxDebounceWindow caps trailing-edge debounce stretching at 1 hour.
	MaxDebounceWindow = time.Hour
)

// EventMatchesTrigger reports whether ev matches trig for loopName,
// enforcing the self-loop echo guard (ev.Source == loopName is ignored).
func EventMatchesTrigger(ev state.Event, loopName string, trig config.EventTrigger) bool {
	if ev.Source == loopName {
		return false
	}
	if trig.Kind != "" && ev.Kind != trig.Kind {
		return false
	}
	if trig.Source != "" && ev.Source != trig.Source {
		return false
	}
	for path, pred := range trig.Where {
		val, found := lookupDotPath(ev, path)
		if !evalPredicate(pred, val, found) {
			return false
		}
	}
	return true
}

func lookupDotPath(ev state.Event, path string) (any, bool) {
	parts := strings.Split(path, ".")
	var cur any
	switch parts[0] {
	case "kind":
		cur = ev.Kind
	case "source":
		cur = ev.Source
	case "seq":
		cur = ev.Seq
	case "id":
		cur = ev.ID
	case "data":
		cur = ev.Data
	default:
		cur = ev.Data
		return walkMapPath(cur, parts)
	}
	if len(parts) == 1 {
		return cur, true
	}
	return walkMapPath(cur, parts[1:])
}

func walkMapPath(cur any, parts []string) (any, bool) {
	node := cur
	for _, seg := range parts {
		m, ok := node.(map[string]any)
		if !ok {
			return nil, false
		}
		next, exists := m[seg]
		if !exists {
			return nil, false
		}
		node = next
	}
	return node, true
}

func evalPredicate(pred config.EventPredicate, val any, found bool) bool {
	switch pred.Kind {
	case "exists":
		return found == pred.Exists
	case "eq":
		return found && scalarsEqual(val, pred.Value)
	case "in":
		if !found {
			return false
		}
		return slices.ContainsFunc(pred.InVals, func(cand any) bool {
			return scalarsEqual(val, cand)
		})
	case "prefix":
		if !found {
			return false
		}
		s, ok := val.(string)
		return ok && strings.HasPrefix(s, pred.Prefix)
	default:
		return false
	}
}

func scalarsEqual(a, b any) bool {
	if a == nil || b == nil {
		return a == b
	}
	if na, oka := asFloat64(a); oka {
		if nb, okb := asFloat64(b); okb {
			return na == nb
		}
		return false
	}
	switch va := a.(type) {
	case string:
		vb, ok := b.(string)
		return ok && va == vb
	case bool:
		vb, ok := b.(bool)
		return ok && va == vb
	default:
		return fmt.Sprint(va) == fmt.Sprint(b)
	}
}

func asFloat64(v any) (float64, bool) {
	switch n := v.(type) {
	case int:
		return float64(n), true
	case int64:
		return float64(n), true
	case float64:
		return n, true
	default:
		return 0, false
	}
}

// PendingEventState tracks trailing-edge debounce windows and cursor amortization
// for one event-driven loop inside bf watch.
type PendingEventState struct {
	Events     []state.Event
	FirstAt    time.Time
	DueAt      time.Time
	Debounce   time.Duration
	Cooldown   time.Duration
	ActiveHrs  string
	UnflushedS int
	UnflushedB int
	TargetSeq  int
}

// Enqueue records a matched event, stretching the trailing-edge deadline up to 4x debounce (capped at 1h).
func (p *PendingEventState) Enqueue(ev state.Event, trig config.EventTrigger, now time.Time) {
	if len(p.Events) == 0 {
		p.FirstAt = now
		p.Debounce = trig.Debounce
		p.Cooldown = trig.Cooldown
		p.ActiveHrs = trig.ActiveHours
	} else {
		if trig.Debounce > p.Debounce {
			p.Debounce = trig.Debounce
		}
		if trig.Cooldown > p.Cooldown {
			p.Cooldown = trig.Cooldown
		}
		if p.ActiveHrs == "" {
			p.ActiveHrs = trig.ActiveHours
		}
	}
	p.Events = append(p.Events, ev)
	if ev.Seq > p.TargetSeq {
		p.TargetSeq = ev.Seq
	}
	if p.Debounce <= 0 {
		p.DueAt = now
		return
	}
	capDur := min(4*p.Debounce, MaxDebounceWindow)
	maxAt := p.FirstAt.Add(capDur)
	due := now.Add(p.Debounce)
	if due.After(maxAt) {
		due = maxAt
	}
	p.DueAt = due
}

// Ready reports whether queued events may fire at now given lastEventEnd and loc.
func (p *PendingEventState) Ready(now, lastEventEnd time.Time, loc *time.Location) bool {
	if len(p.Events) == 0 {
		return false
	}
	if !InActiveHours(p.ActiveHrs, now, loc) {
		return false
	}
	if now.Before(p.DueAt) {
		return false
	}
	if p.Cooldown > 0 && !lastEventEnd.IsZero() && now.Sub(lastEventEnd) < p.Cooldown {
		return false
	}
	return true
}

// ShouldFlushCursor reports whether idle skipped events crossed 2,000 seqs or 4 MiB.
func (p *PendingEventState) ShouldFlushCursor(seqs, byteCount int) bool {
	p.UnflushedS += seqs
	p.UnflushedB += byteCount
	return p.UnflushedS >= CursorFlushSeqs || p.UnflushedB >= CursorFlushBytes
}

// ResetCursorCounters clears amortized flush counters after persisting event_seq.
func (p *PendingEventState) ResetCursorCounters() {
	p.UnflushedS = 0
	p.UnflushedB = 0
}

// Drain returns queued events and resets queue state (leaving cursor counters untouched).
func (p *PendingEventState) Drain() []state.Event {
	evs := p.Events
	p.Events = nil
	p.FirstAt = time.Time{}
	p.DueAt = time.Time{}
	p.Debounce = 0
	p.Cooldown = 0
	p.ActiveHrs = ""
	return evs
}
