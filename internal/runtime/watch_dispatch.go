package runtime

import (
	"context"
	"slices"
	"sync"
	"time"

	"github.com/fmind/brain-framework/v45/internal/config"
	"github.com/fmind/brain-framework/v45/internal/fsx"
	"github.com/fmind/brain-framework/v45/internal/model"
	"github.com/fmind/brain-framework/v45/internal/schedule"
	"github.com/fmind/brain-framework/v45/internal/state"
)

func initialEventCursor(store *fsx.Store, cfg *config.Config) (int, error) {
	latest, err := state.LatestEventSeq(store)
	if err != nil {
		return 0, err
	}
	minSeq := latest
	for name, lp := range cfg.Loops {
		if !lp.Enabled || !lp.HasEvents() {
			continue
		}
		st, err := state.LoadLoopState(store, name, 0, false)
		if err != nil {
			continue
		}
		if st.EventSeq < minSeq {
			minSeq = st.EventSeq
		}
	}
	return minSeq, nil
}

func (e *watcherEngine) pollEvents(now time.Time) {
	e.mu.Lock()
	after := e.cursorSeq
	cfg := e.cfg
	e.mu.Unlock()
	evs, latest, firstSeq, sizes, err := state.ReadEventsWindow(e.store, after, true)
	if err != nil {
		e.setNotice("events: " + err.Error())
		return
	}
	if latest == after && len(evs) == 0 {
		return
	}
	e.recordEventGaps(cfg, firstSeq)
	for i, ev := range evs {
		sz := 0
		if i < len(sizes) {
			sz = sizes[i]
		}
		e.routeEventToLoops(cfg, ev, sz, now)
	}
	e.mu.Lock()
	if latest < after || latest > e.cursorSeq {
		e.cursorSeq = latest
	}
	e.mu.Unlock()
}

func (e *watcherEngine) recordEventGaps(cfg *config.Config, firstSeq int) {
	if firstSeq <= 1 {
		return
	}
	for name, lp := range cfg.Loops {
		if !lp.Enabled || !lp.HasEvents() {
			continue
		}
		st := e.cachedLoopState(name)
		if st == nil || st.EventSeq <= 0 || firstSeq <= st.EventSeq+1 {
			continue
		}
		missed := firstSeq - (st.EventSeq + 1)
		_, _ = state.UpdateLoopState(e.store, name, nil, func(s *state.LoopState) {
			if firstSeq > s.EventSeq+1 {
				s.PendingEventsMissed += missed
				s.EventSeq = firstSeq - 1
			}
		})
		e.invalidateState(name)
	}
}

func (e *watcherEngine) routeEventToLoops(cfg *config.Config, ev state.Event, sz int, now time.Time) {
	for name, lp := range cfg.Loops {
		if !lp.Enabled || !lp.HasEvents() {
			continue
		}
		st := e.cachedLoopState(name)
		if st != nil && ev.Seq <= st.EventSeq {
			continue
		}
		ps := e.pendingFor(name)
		e.mu.Lock()
		if slices.ContainsFunc(ps.Events, func(existing state.Event) bool { return existing.Seq == ev.Seq }) {
			e.mu.Unlock()
			continue
		}
		matched := slices.ContainsFunc(lp.Events, func(trig config.EventTrigger) bool {
			if !EventMatchesTrigger(ev, name, trig) {
				return false
			}
			ps.Enqueue(ev, trig, now)
			return true
		})
		flush := false
		if !matched && len(ps.Events) == 0 && ps.ShouldFlushCursor(1, sz) {
			ps.ResetCursorCounters()
			flush = true
		}
		e.mu.Unlock()
		if flush {
			_, _ = state.UpdateLoopState(e.store, name, nil, func(s *state.LoopState) {
				if ev.Seq > s.EventSeq {
					s.EventSeq = ev.Seq
				}
			})
			e.invalidateState(name)
		}
	}
}

func (e *watcherEngine) pendingFor(name string) *PendingEventState {
	e.mu.Lock()
	defer e.mu.Unlock()
	ps := e.pending[name]
	if ps == nil {
		ps = &PendingEventState{}
		e.pending[name] = ps
	}
	return ps
}

func (e *watcherEngine) recoverySweep(ctx context.Context, wg *sync.WaitGroup, now time.Time) {
	e.mu.Lock()
	e.recentNotice = "SIGUSR1 recovery sweep"
	e.wakeHoldUntil = time.Time{}
	e.lastNetProbe = time.Time{}
	e.online = true
	clear(e.runHistory)
	e.mu.Unlock()
	e.invalidateState("")
	e.reloadConfigAndReconcile(ctx, now)
	if e.daemons != nil {
		e.daemons.WakeBackoffs()
	}
	e.runBuildIfNeeded(ctx)
	e.pollEvents(now)
	e.dispatchDueMode(ctx, wg, now, true)
	e.broadcastSnapshot(now)
}

func (e *watcherEngine) dispatchDue(ctx context.Context, wg *sync.WaitGroup, now time.Time) {
	e.dispatchDueMode(ctx, wg, now, false)
}

func (e *watcherEngine) dispatchDueMode(ctx context.Context, wg *sync.WaitGroup, now time.Time, forceRetry bool) {
	e.mu.Lock()
	if !forceRetry && now.Before(e.wakeHoldUntil) {
		e.mu.Unlock()
		return
	}
	cfg := e.cfg
	e.mu.Unlock()

	names := make([]string, 0, len(cfg.Loops))
	for n := range cfg.Loops {
		names = append(names, n)
	}
	slices.Sort(names)

	for _, name := range names {
		e.dispatchOneLoop(ctx, wg, cfg, name, now, forceRetry)
	}
}

func (e *watcherEngine) dispatchOneLoop(ctx context.Context, wg *sync.WaitGroup, cfg *config.Config, name string, now time.Time, forceRetry bool) {
	lp := cfg.Loops[name]
	if !lp.Enabled || lp.Mode == "daemon" {
		return
	}
	e.mu.Lock()
	if e.active[name] {
		e.mu.Unlock()
		return
	}
	ps := e.pending[name]
	e.mu.Unlock()

	st := e.cachedLoopState(name)
	if st.IsPaused(now) || (lp.RequireNetwork && !forceRetry && !e.checkOnline(ctx, now)) {
		return
	}
	if e.tryLaunchPending(ctx, wg, cfg, lp, st, ps, now, forceRetry) {
		return
	}
	e.tryLaunchDue(ctx, wg, cfg, lp, st, now, forceRetry)
}

func (e *watcherEngine) tryLaunchPending(ctx context.Context, wg *sync.WaitGroup, cfg *config.Config, lp config.LoopSpec, st *state.LoopState, ps *PendingEventState, now time.Time, forceRetry bool) bool {
	if ps == nil {
		return false
	}
	e.mu.Lock()
	hasEvents := len(ps.Events) > 0
	e.mu.Unlock()
	if !hasEvents {
		return false
	}
	if !forceRetry && st != nil && schedule.EventBackoffRemaining(lp, st, now) > 0 {
		return true
	}
	var lastEvOK time.Time
	if st != nil {
		lastEvOK, _ = model.ParseISOUTC(st.LastEventOK)
	}
	e.mu.Lock()
	ready := ps.Ready(now, lastEvOK, cfg.Location)
	if !ready && forceRetry {
		ready = schedule.InActiveHours(ps.ActiveHrs, now, cfg.Location)
	}
	e.mu.Unlock()
	if !ready {
		return false
	}
	sem, ok := e.reserveSlot(lp)
	if !ok {
		return true
	}
	if !e.allowRunaway(lp.Name, now) {
		e.releaseSlot(lp.Name, sem)
		return true
	}
	e.mu.Lock()
	batch := ps.Drain()
	e.mu.Unlock()
	if len(batch) == 0 {
		e.releaseSlot(lp.Name, sem)
		return false
	}
	e.launchReserved(ctx, wg, cfg, lp, sem, ExecOptions{Trigger: "event", Events: batch, Version: e.version, Now: now, Bus: e.bus}, func(res ExecResult) {
		if res.Status == "ok" || res.Status == "skipped" || res.DeadLetter {
			return
		}
		delay := time.Duration(0)
		if res.Status == "busy" {
			delay = 15 * time.Second
		}
		e.requeueEvents(lp.Name, batch, time.Now().UTC(), delay)
	})
	return true
}

func (e *watcherEngine) requeueEvents(name string, batch []state.Event, now time.Time, delay time.Duration) {
	if len(batch) == 0 {
		return
	}
	curSt, _ := state.LoadLoopState(e.store, name, 0, true)
	cursor := 0
	if curSt != nil {
		cursor = curSt.EventSeq
	}
	ps := e.pendingFor(name)
	e.mu.Lock()
	defer e.mu.Unlock()
	lp := e.cfg.Loops[name]
	existing := make(map[int]bool, len(ps.Events))
	for _, ev := range ps.Events {
		existing[ev.Seq] = true
	}
	var prep []state.Event
	for _, ev := range batch {
		if ev.Seq <= cursor || existing[ev.Seq] {
			continue
		}
		prep = append(prep, ev)
		mergeEventTriggerTiming(ps, name, ev, lp.Events)
	}
	if len(prep) == 0 {
		return
	}
	ps.Events = append(prep, ps.Events...)
	if ps.FirstAt.IsZero() {
		ps.FirstAt = now
	}
	if due := now.Add(delay); ps.DueAt.IsZero() || due.After(ps.DueAt) {
		ps.DueAt = due
	}
}

func mergeEventTriggerTiming(ps *PendingEventState, name string, ev state.Event, trigs []config.EventTrigger) {
	for _, trig := range trigs {
		if !EventMatchesTrigger(ev, name, trig) {
			continue
		}
		if trig.Debounce > ps.Debounce {
			ps.Debounce = trig.Debounce
		}
		if trig.Cooldown > ps.Cooldown {
			ps.Cooldown = trig.Cooldown
		}
		if ps.ActiveHrs == "" {
			ps.ActiveHrs = trig.ActiveHours
		}
	}
}

func (e *watcherEngine) tryLaunchDue(ctx context.Context, wg *sync.WaitGroup, cfg *config.Config, lp config.LoopSpec, st *state.LoopState, now time.Time, forceRetry bool) {
	var due []config.ScheduleTrigger
	if forceRetry {
		due = schedule.DueSchedulesIgnoreBackoff(lp, st, now, cfg.Location)
	} else {
		due = schedule.DueSchedules(lp, st, now, cfg.Location)
	}
	if len(due) == 0 {
		return
	}
	sem, ok := e.reserveSlot(lp)
	if !ok {
		return
	}
	if !e.allowRunaway(lp.Name, now) {
		e.releaseSlot(lp.Name, sem)
		return
	}
	sc := due[0]
	e.launchReserved(ctx, wg, cfg, lp, sem, ExecOptions{Trigger: "schedule", Schedule: &sc, Version: e.version, Now: now, Bus: e.bus}, nil)
}

func (e *watcherEngine) allowRunaway(name string, now time.Time) bool {
	e.mu.Lock()
	defer e.mu.Unlock()
	cutoff := now.Add(-runawayWindow)
	hist := e.runHistory[name]
	kept := hist[:0]
	for _, t := range hist {
		if t.After(cutoff) {
			kept = append(kept, t)
		}
	}
	if len(kept) >= runawayMaxRuns {
		e.runHistory[name] = kept
		e.recentNotice = "runaway guard paused " + name
		return false
	}
	e.runHistory[name] = append(kept, now)
	return true
}

func (e *watcherEngine) reserveSlot(lp config.LoopSpec) (*poolSem, bool) {
	e.mu.Lock()
	defer e.mu.Unlock()
	sem := e.pools[lp.Pool]
	if sem == nil {
		sem = e.pools["default"]
	}
	if e.active[lp.Name] {
		return nil, false
	}
	select {
	case sem.ch <- struct{}{}:
		sem.active++
		e.active[lp.Name] = true
		return sem, true
	default:
		return nil, false
	}
}

func (e *watcherEngine) releaseSlot(name string, sem *poolSem) {
	<-sem.ch
	e.mu.Lock()
	sem.active--
	delete(e.active, name)
	e.mu.Unlock()
}

func (e *watcherEngine) launchReserved(ctx context.Context, wg *sync.WaitGroup, cfg *config.Config, lp config.LoopSpec, sem *poolSem, opts ExecOptions, onDone func(ExecResult)) {
	wg.Go(func() {
		defer e.triggerWake()
		defer e.releaseSlot(lp.Name, sem)
		opts.OnStatus = func(name, status string) {
			e.invalidateState(name)
			e.setNotice(name + ": " + status)
		}
		res := ExecuteLoop(ctx, e.store, cfg, lp, opts)
		e.invalidateState(lp.Name)
		if onDone != nil {
			onDone(res)
		}
	})
}

type wakeSnapshot struct {
	cfg     *config.Config
	best    time.Duration
	runHist map[string]time.Time
	pending map[string]PendingEventState
	active  map[string]bool
}

func (e *watcherEngine) captureWakeSnapshot(utcNow time.Time) wakeSnapshot {
	snap := wakeSnapshot{best: statSweepInterval}
	consider := func(d time.Duration) {
		if d > 0 && d < snap.best {
			snap.best = d
		}
	}

	e.mu.Lock()
	defer e.mu.Unlock()

	snap.cfg = e.cfg
	if !e.wakeHoldUntil.IsZero() {
		consider(e.wakeHoldUntil.Sub(utcNow))
	}
	if !e.online && !e.lastNetProbe.IsZero() {
		consider(e.lastNetProbe.Add(netProbeRetryDelay).Sub(utcNow))
	}
	if e.onSnap != nil && len(e.active) > 0 {
		consider(time.Second)
	}
	snap.runHist = make(map[string]time.Time, len(e.runHistory))
	for name, hist := range e.runHistory {
		if len(hist) >= runawayMaxRuns {
			snap.runHist[name] = hist[0]
		}
	}
	snap.pending = make(map[string]PendingEventState, len(e.pending))
	for name, ps := range e.pending {
		if ps != nil && len(ps.Events) > 0 {
			snap.pending[name] = *ps
		}
	}
	snap.active = make(map[string]bool, len(e.active))
	for name := range e.active {
		snap.active[name] = true
	}
	return snap
}

func (e *watcherEngine) nextWakeDelay(now time.Time) time.Duration {
	utcNow := now.UTC()
	snap := e.captureWakeSnapshot(utcNow)
	best := snap.best
	if snap.cfg != nil {
		for name, lp := range snap.cfg.Loops {
			if !lp.Enabled || lp.Mode == "daemon" || snap.active[name] {
				continue
			}
			if d, ok := e.nextLoopWakeDelay(name, lp, snap, utcNow); ok && d < best {
				best = d
			}
		}
	}
	return max(minWakeDelay, min(statSweepInterval, best))
}

func (e *watcherEngine) nextLoopWakeDelay(name string, lp config.LoopSpec, snap wakeSnapshot, utcNow time.Time) (time.Duration, bool) {
	st := e.cachedLoopState(name)
	if st.IsPaused(utcNow) {
		if pausedRem, ok := st.PauseRemaining(utcNow); ok && pausedRem > 0 {
			return pausedRem, true
		}
		return 0, false
	}
	if oldest, capped := snap.runHist[name]; capped {
		if rem := oldest.Add(runawayWindow).Sub(utcNow); rem > 0 {
			return rem, true
		}
	}
	var best time.Duration
	var hasBest bool
	consider := func(d time.Duration) {
		if d > 0 && (!hasBest || d < best) {
			best = d
			hasBest = true
		}
	}
	if ps, ok := snap.pending[name]; ok {
		consider(nextPendingEventDelay(lp, st, ps, utcNow, snap.cfg.Location))
	}
	if fire, ok := schedule.NextScheduleFire(lp, st, utcNow, snap.cfg.Location); ok {
		consider(fire.Sub(utcNow))
	}
	return best, hasBest
}

func nextPendingEventDelay(lp config.LoopSpec, st *state.LoopState, ps PendingEventState, now time.Time, loc *time.Location) time.Duration {
	target := now
	if rem := schedule.EventBackoffRemaining(lp, st, now); rem > 0 {
		if t := now.Add(rem); t.After(target) {
			target = t
		}
	}
	if ps.DueAt.After(target) {
		target = ps.DueAt
	}
	if ps.Cooldown > 0 && st != nil && st.LastEventOK != "" {
		if lastOK, ok := model.ParseISOUTC(st.LastEventOK); ok {
			if t := lastOK.Add(ps.Cooldown); t.After(target) {
				target = t
			}
		}
	}
	if ps.ActiveHrs != "" && !schedule.InActiveHours(ps.ActiveHrs, target, loc) {
		if open, ok := schedule.NextActiveHoursOpen(ps.ActiveHrs, target, loc); ok && open.After(target) {
			target = open
		}
	}
	return target.Sub(now)
}

func (e *watcherEngine) checkOnline(ctx context.Context, now time.Time) bool {
	e.mu.Lock()
	cacheTTL := netProbeCacheTTL
	if !e.online {
		cacheTTL = netProbeRetryDelay
	}
	verified := !e.lastNetProbe.IsZero()
	cached := verified && e.online
	stale := !verified || now.Sub(e.lastNetProbe) >= cacheTTL
	if !stale || e.probeInFlight {
		e.mu.Unlock()
		return cached
	}
	e.probeInFlight = true
	gen := e.probeGen
	probeFn := e.netProbe
	e.mu.Unlock()

	e.probeWG.Go(func() {
		online := probeFn(ctx)
		e.mu.Lock()
		if e.probeGen == gen {
			e.online = online
			e.lastNetProbe = time.Now().UTC()
		}
		e.probeInFlight = false
		e.mu.Unlock()
		e.triggerWake()
	})
	return cached
}
