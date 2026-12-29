package runtime

import (
	"context"
	"errors"
	"net"
	"os"
	"os/signal"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"syscall"
	"time"

	"github.com/fsnotify/fsnotify"

	"github.com/fmind/brain-framework/v45/internal/config"
	"github.com/fmind/brain-framework/v45/internal/fsx"
	"github.com/fmind/brain-framework/v45/internal/model"
	"github.com/fmind/brain-framework/v45/internal/records"
	"github.com/fmind/brain-framework/v45/internal/state"
)

const (
	// WatchLockRel is the unified brain-relative lock serializing active bf watch instances.
	WatchLockRel = state.WatchLockRel

	fsDebounceDuration = 150 * time.Millisecond
	statSweepInterval  = 30 * time.Second
	minWakeDelay       = 50 * time.Millisecond
	wakeJumpThreshold  = 30 * time.Second
	netProbeCacheTTL   = 10 * time.Second
	netProbeRetryDelay = 15 * time.Second
	runawayWindow      = time.Minute
	runawayMaxRuns     = 10
)

// WatchOptions configures bf watch.
type WatchOptions struct {
	Version          string
	OnSnapshot       func(WatchSnapshot)
	NoSignals        bool
	KeepSIGUSR1      bool
	NetworkProbeFunc func(context.Context) bool // test hook; nil uses built-in TCP dial probe
}

// PoolUsage captures live semaphore occupancy for one concurrency pool.
type PoolUsage struct {
	Name   string `json:"name"`
	Active int    `json:"active"`
	Limit  int    `json:"limit"`
}

// WatchSnapshot broadcasts live watch telemetry to renderers.
type WatchSnapshot struct {
	Time         time.Time      `json:"time"`
	Brain        string         `json:"brain"`
	Online       bool           `json:"online"`
	EventsSeq    int            `json:"events_seq"`
	Pools        []PoolUsage    `json:"pools"`
	ActiveLoops  []string       `json:"active_loops,omitempty"`
	RecentNotice string         `json:"recent_notice,omitempty"`
	ConfigErr    string         `json:"config_err,omitempty"`
	Config       *config.Config `json:"-"`
}

type watcherEngine struct {
	store    *fsx.Store
	version  string
	bus      *state.EventBus
	onSnap   func(WatchSnapshot)
	netProbe func(context.Context) bool

	mu            sync.Mutex
	cfg           *config.Config
	cfgErr        string
	pools         map[string]*poolSem
	active        map[string]bool
	pending       map[string]*PendingEventState
	loopStates    map[string]*state.LoopState
	stateGen      map[string]uint64
	stateEpoch    uint64
	runHistory    map[string][]time.Time
	cursorSeq     int
	online        bool
	probeInFlight bool
	probeGen      uint64
	lastNetProbe  time.Time
	probeWG       sync.WaitGroup
	wakeHoldUntil time.Time
	recentNotice  string
	configDirty   bool
	buildDirty    bool
	stateDirty    bool
	daemonDirty   bool
	daemons       *DaemonSupervisor
	fsWatcher     *fsnotify.Watcher
	watchedDirs   map[string]bool
	daemonBinDirs map[string]bool
	wakeCh        chan struct{}
}

func (e *watcherEngine) triggerWake() {
	if e.wakeCh == nil {
		return
	}
	select {
	case e.wakeCh <- struct{}{}:
	default:
	}
}

type poolSem struct {
	ch     chan struct{}
	active int
	limit  int
}

func (e *watcherEngine) invalidateState(loopName string) {
	e.mu.Lock()
	if loopName == "" {
		clear(e.loopStates)
		e.stateEpoch++
	} else {
		delete(e.loopStates, loopName)
		if e.stateGen == nil {
			e.stateGen = map[string]uint64{}
		}
		e.stateGen[loopName]++
	}
	e.mu.Unlock()
}

func (e *watcherEngine) cachedLoopState(name string) *state.LoopState {
	e.mu.Lock()
	st, ok := e.loopStates[name]
	epoch := e.stateEpoch
	gen := e.stateGen[name]
	e.mu.Unlock()
	if ok && st != nil {
		return st
	}
	loaded, _ := state.LoadLoopState(e.store, name, 0, true)
	e.mu.Lock()
	if e.stateEpoch == epoch && e.stateGen[name] == gen {
		e.loopStates[name] = loaded
	}
	e.mu.Unlock()
	return loaded
}

func (e *watcherEngine) setNotice(msg string) {
	e.mu.Lock()
	e.recentNotice = msg
	e.mu.Unlock()
}

// Watch runs the event-driven supervisor loop until ctx cancellation or SIGINT/SIGTERM,
// returning the POSIX exit code (0, 130 for SIGINT, 143 for SIGTERM).
func Watch(ctx context.Context, store *fsx.Store, cfg *config.Config, opts WatchOptions) (int, error) {
	lk, err := fsx.AcquireLock(store.Root(), WatchLockRel, 0)
	if err != nil {
		if errors.Is(err, fsx.ErrBusy) {
			return model.ExitFail, model.NewRuntimeError("watch_busy", "another bf watch instance is already running", err)
		}
		return model.ExitFail, err
	}
	defer func() { _ = lk.Release() }()

	bus := state.NewEventBus(store)
	bus.EnableDedupeCache()

	fsw, err := fsnotify.NewWatcher()
	if err != nil {
		return model.ExitFail, err
	}
	defer func() { _ = fsw.Close() }()

	probeFn := opts.NetworkProbeFunc
	if probeFn == nil {
		probeFn = defaultNetworkProbe
	}
	initCursor, err := initialEventCursor(store, cfg)
	if err != nil {
		return model.ExitFail, err
	}
	eng := &watcherEngine{
		store:         store,
		version:       opts.Version,
		bus:           bus,
		onSnap:        opts.OnSnapshot,
		netProbe:      probeFn,
		cfg:           cfg,
		pools:         makePools(cfg),
		active:        map[string]bool{},
		pending:       map[string]*PendingEventState{},
		loopStates:    map[string]*state.LoopState{},
		runHistory:    map[string][]time.Time{},
		cursorSeq:     initCursor,
		online:        true,
		fsWatcher:     fsw,
		watchedDirs:   map[string]bool{},
		daemonBinDirs: map[string]bool{},
		wakeCh:        make(chan struct{}, 1),
	}
	eng.daemons = NewDaemonSupervisor(store, bus, func(name, status string) {
		eng.invalidateState(name)
		eng.setNotice(name + ": " + status)
		eng.triggerWake()
	})
	eng.registerWatches()

	watchCtx, cancel := context.WithCancelCause(ctx)
	defer cancel(nil)

	var sigCode int
	sigCh := make(chan os.Signal, 2)
	usr1Ch := make(chan os.Signal, 1)
	stopSignals := func() {}
	if !opts.NoSignals {
		signal.Notify(sigCh, syscall.SIGINT, syscall.SIGTERM)
		stopSignals = func() { signal.Stop(sigCh) }
		defer stopSignals()
	}
	if !opts.NoSignals || opts.KeepSIGUSR1 {
		signal.Notify(usr1Ch, syscall.SIGUSR1)
		defer signal.Stop(usr1Ch)
	}

	eng.runBuildIfNeeded(watchCtx)
	eng.daemons.Reconcile(watchCtx, cfg, time.Now().UTC())
	if hasEnabledNetworkLoop(cfg) {
		eng.checkOnline(watchCtx, time.Now().UTC())
	}
	eng.broadcastSnapshot(time.Now().UTC())

	var loopWG sync.WaitGroup
	exitCode := eng.eventLoop(watchCtx, cancel, sigCh, usr1Ch, stopSignals, &sigCode, &loopWG)
	eng.daemons.StopAll()
	loopWG.Wait()
	eng.probeWG.Wait()
	return exitCode, nil
}

func hasEnabledNetworkLoop(cfg *config.Config) bool {
	for _, lp := range cfg.Loops {
		if lp.Enabled && lp.Mode != "daemon" && lp.RequireNetwork {
			return true
		}
	}
	return false
}

func (e *watcherEngine) eventLoop(
	ctx context.Context,
	cancel context.CancelCauseFunc,
	sigCh <-chan os.Signal,
	usr1Ch <-chan os.Signal,
	stopSignals func(),
	sigCode *int,
	wg *sync.WaitGroup,
) int {
	sweep := time.NewTicker(statSweepInterval)
	defer sweep.Stop()

	lastWall := time.Now()
	lastWait := e.nextWakeDelay(lastWall.UTC())
	wakeTimer := time.NewTimer(lastWait)
	defer wakeTimer.Stop()
	resetWakeTimer := func(d time.Duration) {
		if !wakeTimer.Stop() {
			select {
			case <-wakeTimer.C:
			default:
			}
		}
		wakeTimer.Reset(d)
	}

	var debounceTimer *time.Timer
	var debounceCh <-chan time.Time
	resetDebounce := func() {
		debounceTimer, debounceCh = resetDebTimer(debounceTimer)
	}
	defer func() {
		if debounceTimer != nil {
			debounceTimer.Stop()
		}
	}()
	for {
		select {
		case <-ctx.Done():
			if *sigCode != 0 {
				return *sigCode
			}
			if cause := context.Cause(ctx); cause != nil {
				if code := model.ExitCodeOf(cause); code == model.ExitSIGINT || code == model.ExitSIGTERM {
					return code
				}
			}
			return model.ExitOK
		case sig := <-sigCh:
			stopSignals()
			*sigCode = sigExitCode(sig)
			cancel(model.NewRuntimeError("signal", sig.String(), nil))
			return *sigCode
		case <-usr1Ch:
			now := time.Now()
			e.recoverySweep(ctx, wg, now.UTC())
			lastWall = now
			lastWait = e.nextWakeDelay(now.UTC())
			resetWakeTimer(lastWait)
		case ev := <-e.fsWatcher.Events:
			e.handleFSEvent(ev, resetDebounce)
		case err := <-e.fsWatcher.Errors:
			if err != nil {
				e.setNotice("watch error: " + err.Error())
			}
		case <-debounceCh:
			debounceCh = nil
			now := time.Now()
			e.recordWakeJump(lastWall, now, lastWait)
			e.handleDebouncedFS(ctx, wg, now.UTC())
			lastWall = now
			lastWait = e.nextWakeDelay(now.UTC())
			resetWakeTimer(lastWait)
		case <-sweep.C:
			now := time.Now()
			e.recordWakeJump(lastWall, now, lastWait)
			e.handleStatSweep(ctx, wg, now.UTC())
			lastWall = now
			lastWait = e.nextWakeDelay(now.UTC())
			resetWakeTimer(lastWait)
		case <-e.wakeCh:
			now := time.Now()
			lastWall = e.onTickWithSlept(ctx, wg, lastWall, now, lastWait)
			lastWait = e.nextWakeDelay(now.UTC())
			resetWakeTimer(lastWait)
		case now := <-wakeTimer.C:
			lastWall = e.onTickWithSlept(ctx, wg, lastWall, now, lastWait)
			lastWait = e.nextWakeDelay(now.UTC())
			resetWakeTimer(lastWait)
		}
	}
}

func resetDebTimer(t *time.Timer) (*time.Timer, <-chan time.Time) {
	if t == nil {
		nt := time.NewTimer(fsDebounceDuration)
		return nt, nt.C
	}
	if !t.Stop() {
		select {
		case <-t.C:
		default:
		}
	}
	t.Reset(fsDebounceDuration)
	return t, t.C
}

func sigExitCode(sig os.Signal) int {
	if sig == syscall.SIGINT {
		return model.ExitSIGINT
	}
	return model.ExitSIGTERM
}

func detectWakeJump(last, now time.Time, slept time.Duration) bool {
	wallDelta := now.Round(0).Sub(last.Round(0))
	if wallDelta < wakeJumpThreshold {
		return false
	}
	monoDelta := now.Sub(last)
	if monoDelta != wallDelta {
		return wallDelta-monoDelta >= wakeJumpThreshold
	}
	return wallDelta-slept >= wakeJumpThreshold
}

func (e *watcherEngine) onTick(ctx context.Context, wg *sync.WaitGroup, lastWall, now time.Time) time.Time {
	return e.onTickWithSlept(ctx, wg, lastWall, now, 0)
}

func (e *watcherEngine) recordWakeJump(lastWall, now time.Time, slept time.Duration) {
	if detectWakeJump(lastWall, now, slept) {
		e.mu.Lock()
		settle := e.cfg.Watch.WakeSettle
		e.wakeHoldUntil = now.Add(settle)
		e.lastNetProbe = time.Time{}
		e.probeGen++
		e.recentNotice = "wake detected; settling"
		e.mu.Unlock()
	}
}

func (e *watcherEngine) onTickWithSlept(ctx context.Context, wg *sync.WaitGroup, lastWall, now time.Time, slept time.Duration) time.Time {
	e.recordWakeJump(lastWall, now, slept)
	utcNow := now.UTC()
	e.pollEvents(utcNow)
	e.dispatchDue(ctx, wg, utcNow)
	e.broadcastSnapshot(utcNow)
	return now
}

func (e *watcherEngine) handleFSEvent(ev fsnotify.Event, resetDebounce func()) {
	rel, err := filepath.Rel(e.store.RootPath(), ev.Name)
	if err != nil {
		return
	}
	rel = filepath.ToSlash(rel)
	if ev.Op&fsnotify.Create != 0 {
		if info, serr := os.Lstat(ev.Name); serr == nil && info.IsDir() && isNoteWatchDir(rel) {
			e.addWatchDir(ev.Name)
		}
	}
	switch {
	case rel == "bf.yaml":
		e.mu.Lock()
		e.configDirty = true
		e.mu.Unlock()
		resetDebounce()
	case isNoteWatchDir(rel):
		e.mu.Lock()
		e.buildDirty = true
		e.mu.Unlock()
		resetDebounce()
	case strings.HasPrefix(rel, state.LoopsStateDirRel+"/"):
		stem := strings.TrimSuffix(filepath.Base(rel), ".json")
		e.invalidateState(stem)
		e.mu.Lock()
		e.stateDirty = true
		e.mu.Unlock()
		resetDebounce()
	case rel == state.EventsRel:
		resetDebounce()
	default:
		evDir := filepath.Clean(filepath.Dir(ev.Name))
		e.mu.Lock()
		isBinDir := e.daemonBinDirs[evDir]
		if isBinDir {
			e.daemonDirty = true
		}
		e.mu.Unlock()
		if isBinDir {
			resetDebounce()
		}
	}
}

func (e *watcherEngine) handleDebouncedFS(ctx context.Context, wg *sync.WaitGroup, now time.Time) {
	e.mu.Lock()
	cfgDirty := e.configDirty
	bldDirty := e.buildDirty
	stDirty := e.stateDirty
	dmDirty := e.daemonDirty
	e.configDirty = false
	e.buildDirty = false
	e.stateDirty = false
	e.daemonDirty = false
	cfg := e.cfg
	e.mu.Unlock()

	if cfgDirty {
		e.reloadConfigAndReconcile(ctx, now)
	} else if stDirty || dmDirty {
		e.daemons.Reconcile(ctx, cfg, now)
	}
	if bldDirty {
		e.runBuildIfNeeded(ctx)
	}
	e.pollEvents(now)
	e.dispatchDue(ctx, wg, now)
	e.broadcastSnapshot(now)
}

func (e *watcherEngine) handleStatSweep(ctx context.Context, wg *sync.WaitGroup, now time.Time) {
	e.registerWatches()
	e.invalidateState("")
	e.reloadConfigAndReconcile(ctx, now)
	e.runBuildIfNeeded(ctx)
	e.pollEvents(now)
	e.dispatchDue(ctx, wg, now)
	e.broadcastSnapshot(now)
}

func (e *watcherEngine) registerWatches() {
	candidates := []string{
		e.store.RootPath(),
		e.store.Abs(".bf"),
		e.store.Abs(state.StateDirRel),
		e.store.Abs(state.LoopsStateDirRel),
	}
	for _, dir := range model.DefaultNoteDirs {
		absDir := e.store.Abs(dir)
		_ = filepath.WalkDir(absDir, func(path string, d os.DirEntry, err error) error {
			if err != nil || !d.IsDir() {
				return nil //nolint:nilerr // tolerate missing note subdirectories
			}
			if d.Name() != "." && strings.HasPrefix(d.Name(), ".") {
				return filepath.SkipDir
			}
			candidates = append(candidates, path)
			return nil
		})
	}
	binDirs := e.collectDaemonBinDirs()
	for dir := range binDirs {
		candidates = append(candidates, dir)
	}
	e.mu.Lock()
	e.daemonBinDirs = binDirs
	e.mu.Unlock()
	for _, dir := range candidates {
		e.addWatchDir(dir)
	}
	e.mu.Lock()
	var stale []string
	for dir := range e.watchedDirs {
		if _, err := os.Stat(dir); err != nil {
			stale = append(stale, dir)
		}
	}
	for _, dir := range stale {
		_ = e.fsWatcher.Remove(dir)
		delete(e.watchedDirs, dir)
	}
	e.mu.Unlock()
}

func (e *watcherEngine) collectDaemonBinDirs() map[string]bool {
	e.mu.Lock()
	cfg := e.cfg
	e.mu.Unlock()
	dirs := map[string]bool{}
	if cfg == nil {
		return dirs
	}
	root := filepath.Clean(e.store.RootPath())
	for _, lp := range cfg.Loops {
		if !lp.Enabled || lp.Mode != "daemon" || len(lp.Run) == 0 {
			continue
		}
		exe := lp.Run[0]
		if !strings.Contains(exe, "/") || filepath.IsAbs(exe) {
			continue
		}
		cand := filepath.Clean(filepath.Join(root, exe))
		rel, err := filepath.Rel(root, cand)
		if err != nil || rel == ".." || strings.HasPrefix(rel, ".."+string(filepath.Separator)) {
			continue
		}
		parent := filepath.Dir(cand)
		if parent != root {
			dirs[parent] = true
		}
	}
	return dirs
}

func (e *watcherEngine) addWatchDir(dir string) {
	e.mu.Lock()
	if e.watchedDirs[dir] {
		e.mu.Unlock()
		return
	}
	e.mu.Unlock()
	if err := e.fsWatcher.Add(dir); err == nil {
		e.mu.Lock()
		e.watchedDirs[dir] = true
		e.mu.Unlock()
	}
}

func (e *watcherEngine) reloadConfigAndReconcile(ctx context.Context, now time.Time) {
	newCfg, err := config.Load(e.store)
	if err != nil {
		e.mu.Lock()
		e.cfgErr = err.Error()
		e.recentNotice = "config reload error"
		e.mu.Unlock()
		e.broadcastSnapshot(now)
		return
	}
	e.mu.Lock()
	e.cfg = newCfg
	e.cfgErr = ""
	e.pools = mergePools(e.pools, newCfg)
	e.mu.Unlock()
	e.registerWatches()
	e.daemons.Reconcile(ctx, newCfg, now)
}

func (e *watcherEngine) runBuildIfNeeded(ctx context.Context) {
	unbuilt, corrupt, err := records.NotesNeedBuild(e.store)
	if err != nil {
		e.setNotice("build scan error: " + err.Error())
		e.broadcastSnapshot(time.Now().UTC())
		return
	}
	if len(unbuilt) == 0 && !corrupt {
		return
	}
	e.mu.Lock()
	cfg := e.cfg
	e.mu.Unlock()
	res, err := records.BuildNotes(ctx, e.store, cfg, e.version, false, func(kind, source string, data map[string]any) error { //allow:dynamic-map records event callback carries schema-less event payloads
		_, _, emitErr := e.bus.EmitBatch(source, []state.EventEntry{{Kind: kind, Data: data}}, state.EmitOptions{})
		return emitErr
	})
	if err != nil {
		e.setNotice("build error: " + err.Error())
		e.broadcastSnapshot(time.Now().UTC())
		return
	}
	if !res.OK {
		msg := "build failed: " + strings.Join(res.Problems, "; ")
		if res.IndexWarning != "" {
			msg += " (index warning: " + res.IndexWarning + ")"
		}
		e.setNotice(msg)
		e.broadcastSnapshot(time.Now().UTC())
		return
	}
	if res.IndexWarning != "" {
		e.setNotice("index warning: " + res.IndexWarning)
		e.broadcastSnapshot(time.Now().UTC())
	}
}

func defaultNetworkProbe(ctx context.Context) bool {
	d := net.Dialer{Timeout: 2 * time.Second}
	for _, addr := range []string{"1.1.1.1:53", "8.8.8.8:53"} {
		conn, err := d.DialContext(ctx, "tcp", addr)
		if err == nil {
			_ = conn.Close()
			return true
		}
	}
	return false
}

func (e *watcherEngine) broadcastSnapshot(now time.Time) {
	if e.onSnap == nil {
		return
	}
	e.mu.Lock()
	pools := make([]PoolUsage, 0, len(e.pools))
	for name, p := range e.pools {
		pools = append(pools, PoolUsage{Name: name, Active: p.active, Limit: p.limit})
	}
	slices.SortFunc(pools, func(a, b PoolUsage) int {
		if a.Name < b.Name {
			return -1
		}
		if a.Name > b.Name {
			return 1
		}
		return 0
	})
	active := make([]string, 0, len(e.active))
	for name := range e.active {
		active = append(active, name)
	}
	slices.Sort(active)
	cfg := e.cfg
	snap := WatchSnapshot{
		Time:         now,
		Brain:        cfg.Name,
		Online:       e.online,
		EventsSeq:    e.cursorSeq,
		Pools:        pools,
		ActiveLoops:  active,
		RecentNotice: e.recentNotice,
		ConfigErr:    e.cfgErr,
		Config:       cfg,
	}
	e.mu.Unlock()
	e.onSnap(snap)
}

func makePools(cfg *config.Config) map[string]*poolSem {
	return mergePools(nil, cfg)
}

func mergePools(existing map[string]*poolSem, cfg *config.Config) map[string]*poolSem {
	out := make(map[string]*poolSem, len(cfg.Pools)+1)
	for name, lim := range cfg.Pools {
		capN := max(1, lim)
		if prev, ok := existing[name]; ok && prev.limit == capN {
			out[name] = prev
			continue
		}
		out[name] = &poolSem{ch: make(chan struct{}, capN), limit: capN}
	}
	if _, ok := out["default"]; !ok {
		if prev, exists := existing["default"]; exists && prev.limit == 4 {
			out["default"] = prev
		} else {
			out["default"] = &poolSem{ch: make(chan struct{}, 4), limit: 4}
		}
	}
	return out
}

func isNoteWatchDir(rel string) bool {
	for _, d := range model.DefaultNoteDirs {
		if rel == d || strings.HasPrefix(rel, d+"/") {
			return true
		}
	}
	return false
}

// WatchTickRunner exposes single-tick event polling and schedule dispatch evaluation
// for deterministic benchmarking without starting fsnotify or signal handlers.
type WatchTickRunner struct {
	eng *watcherEngine
}

// NewWatchTickRunner constructs a WatchTickRunner backed by store and cfg.
func NewWatchTickRunner(store *fsx.Store, cfg *config.Config, version string) *WatchTickRunner {
	bus := state.NewEventBus(store)
	bus.EnableDedupeCache()
	initCursor, initErr := initialEventCursor(store, cfg)
	eng := &watcherEngine{
		store:        store,
		version:      version,
		bus:          bus,
		netProbe:     func(context.Context) bool { return true },
		cfg:          cfg,
		pools:        makePools(cfg),
		active:       map[string]bool{},
		pending:      map[string]*PendingEventState{},
		loopStates:   map[string]*state.LoopState{},
		runHistory:   map[string][]time.Time{},
		cursorSeq:    initCursor,
		online:       true,
		lastNetProbe: time.Now().UTC(),
	}
	if initErr != nil {
		eng.setNotice("events: " + initErr.Error())
	}
	return &WatchTickRunner{eng: eng}
}

// Tick polls events and evaluates due schedules across all loops once.
func (r *WatchTickRunner) Tick(ctx context.Context, now time.Time) {
	var wg sync.WaitGroup
	r.eng.pollEvents(now)
	r.eng.dispatchDue(ctx, &wg, now)
	wg.Wait()
}
