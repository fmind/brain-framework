package tui

import (
	"context"
	"errors"
	"fmt"
	"io"
	"os"
	"slices"
	"strings"
	"sync"
	"time"

	"charm.land/bubbles/v2/help"
	"charm.land/bubbles/v2/spinner"
	"charm.land/bubbles/v2/textinput"
	"charm.land/bubbles/v2/viewport"
	tea "charm.land/bubbletea/v2"
	"github.com/charmbracelet/colorprofile"

	"github.com/fmind/brain-framework/v41/internal/model"
	"github.com/fmind/brain-framework/v41/internal/render"
	"github.com/fmind/brain-framework/v41/internal/runtime"
)

const (
	refreshActive       = time.Second
	refreshAttention    = 2 * time.Second
	refreshIdle         = 3 * time.Second
	defaultWidth        = 100
	defaultHeight       = 28
	detailCardHeight    = 8
	splitLayoutMinWidth = 150
)

// ExitReason distinguishes a clean user quit from an interrupt signal.
type ExitReason uint8

const (
	ExitQuit ExitReason = iota
	ExitInterrupt
)

// Options configures a read-only Bubble Tea v2 cockpit session.
type Options struct {
	Title              string
	WatchMode          bool
	Source             SnapshotSource
	WatchCh            <-chan runtime.WatchSnapshot
	InitialWatch       *runtime.WatchSnapshot
	RefreshInterval    time.Duration
	InitialStateFilter string
	InitialGroupFilter string
	InitialPoolFilter  string
	AltScreen          bool
	Dark               bool
	NoColor            bool
	FPS                int
	Input              io.Reader
	Output             io.Writer
	Env                []string
}

type snapshotLoadedMsg struct {
	snap CockpitSnapshot
	err  error
}

type watchSnapshotMsg struct {
	snap runtime.WatchSnapshot
	ok   bool
}

type refreshTickMsg struct {
	gen uint64
}

type loadGate struct {
	mu     sync.Mutex
	closed bool
	wg     sync.WaitGroup
}

func (g *loadGate) tryEnter() bool {
	if g == nil {
		return true
	}
	g.mu.Lock()
	defer g.mu.Unlock()
	if g.closed {
		return false
	}
	g.wg.Add(1)
	return true
}

func (g *loadGate) done() {
	if g != nil {
		g.wg.Done()
	}
}

func (g *loadGate) closeAndWait() {
	if g == nil {
		return
	}
	g.mu.Lock()
	g.closed = true
	g.mu.Unlock()
	g.wg.Wait()
}

// Model holds state for the read-only Bubble Tea v2 cockpit.
//
//nolint:recvcheck // Bubble Tea requires value receivers on Init/Update/View while Update mutates the addressable copy via helpers.
type Model struct {
	opts       Options
	loadCtxFn  func() context.Context
	gate       *loadGate
	keys       keyMap
	theme      Theme
	isDark     bool
	help       help.Model
	spinner    spinner.Model
	search     [3]textinput.Model
	detailVP   viewport.Model
	healthVP   viewport.Model
	exitReason ExitReason

	tab         TabID
	width       int
	height      int
	hasSnap     bool
	snap        CockpitSnapshot
	latestWatch *runtime.WatchSnapshot
	loading     bool
	pendingLoad bool
	paused      bool
	tickGen     uint64
	loadErrText string

	detailHidden bool
	detailZoomed bool
	searchActive bool

	stateFilter       string
	groupFilter       string
	modeFilter        string
	poolFilter        string
	sortKey           string
	sortReverse       bool
	eventKind         string
	eventSource       string
	eventSortKey      string
	eventSortReverse  bool
	logLoop           string
	logErrorsOnly     bool
	logSortKey        string
	logSortReverse    bool
	healthSortKey     string
	healthSortReverse bool
	spinnerRunning    bool

	loopItems   []LoopItem
	eventItems  []EventItem
	logItems    []LogItem
	sourceItems []SourceItem
	selectedKey [3]string
	tableScroll [3]int
	cursorIdx   [3]int
}

// NewModel builds a new cockpit Model with safe defaults.
func NewModel(opts Options) Model {
	if opts.Title == "" {
		if opts.WatchMode {
			opts.Title = "bf watch"
		} else {
			opts.Title = "bf status"
		}
	}
	isDark := opts.Dark
	th := DefaultTheme(isDark)

	h := help.New()
	h.Styles = helpStyles(th)
	h.SetWidth(max(1, defaultWidth-1))

	sp := spinner.New(
		spinner.WithSpinner(spinner.MiniDot),
		spinner.WithStyle(th.RunStyle),
	)

	placeholders := [3]string{
		"filter loops (name, group, error)…",
		"filter events (kind, source, data)…",
		"filter logs (loop, message, error)…",
	}
	var inputs [3]textinput.Model
	for i := range inputs {
		ti := textinput.New()
		ti.Prompt = "/ "
		ti.Placeholder = placeholders[i]
		ti.SetStyles(textInputStyles(isDark, th))
		ti.CharLimit = 128
		inputs[i] = ti
	}

	stateFilter := opts.InitialStateFilter
	if stateFilter == "" {
		stateFilter = "all"
	}
	groupFilter := opts.InitialGroupFilter
	if groupFilter == "" {
		groupFilter = "all"
	}
	poolFilter := opts.InitialPoolFilter
	if poolFilter == "" {
		poolFilter = "all"
	}

	var latest *runtime.WatchSnapshot
	if opts.InitialWatch != nil {
		cp := *opts.InitialWatch
		latest = &cp
	}

	return Model{
		opts:          opts,
		loadCtxFn:     context.Background,
		gate:          &loadGate{},
		keys:          defaultKeyMap(),
		theme:         th,
		isDark:        isDark,
		help:          h,
		spinner:       sp,
		search:        inputs,
		detailVP:      viewport.New(viewport.WithWidth(defaultWidth-2), viewport.WithHeight(detailCardHeight-1)),
		healthVP:      viewport.New(viewport.WithWidth(defaultWidth), viewport.WithHeight(defaultHeight-5)),
		width:         defaultWidth,
		height:        defaultHeight,
		latestWatch:   latest,
		stateFilter:   stateFilter,
		groupFilter:   groupFilter,
		modeFilter:    "all",
		poolFilter:    poolFilter,
		sortKey:       "urgency",
		eventKind:     "all",
		eventSource:   "all",
		eventSortKey:  "recent",
		logLoop:       "all",
		logSortKey:    "recent",
		healthSortKey: "records",
	}
}

// ExitReason returns whether the user exited via q or ctrl+c.
func (m Model) ExitReason() ExitReason { return m.exitReason }

// Init starts background color detection, initial read-only load, watch subscription, and adaptive refresh timer.
func (m Model) Init() tea.Cmd {
	cmds := []tea.Cmd{tea.RequestBackgroundColor}
	if m.opts.Source != nil {
		cmds = append(cmds, loadSnapshotCmd(m.loadContext(), m.gate, m.opts.Source, m.latestWatch))
	}
	if m.opts.WatchCh != nil {
		cmds = append(cmds, waitWatchSnapshotCmd(m.loadContext(), m.gate, m.opts.WatchCh))
	}
	cmds = append(cmds, scheduleTickCmd(m.tickGen, m.currentInterval()))
	return tea.Batch(cmds...)
}

// Update handles messages for layout, theme, keyboard navigation, async snapshots, and adaptive ticks.
func (m Model) Update(msg tea.Msg) (tea.Model, tea.Cmd) {
	switch msg := msg.(type) {
	case tea.WindowSizeMsg:
		m.width = msg.Width
		m.height = msg.Height
		m.help.SetWidth(max(1, msg.Width-1))
		m.resizeInputsAndViewports()
		m.syncViewportContent()
		return m, nil

	case tea.BackgroundColorMsg:
		m.applyTheme(msg.IsDark())
		return m, nil

	case spinner.TickMsg:
		if !m.snap.HasRunning {
			m.spinnerRunning = false
			return m, nil
		}
		var cmd tea.Cmd
		m.spinner, cmd = m.spinner.Update(msg)
		return m, cmd

	case watchSnapshotMsg:
		return m.handleWatchMsg(msg)

	case snapshotLoadedMsg:
		return m.handleSnapshotLoaded(msg)

	case refreshTickMsg:
		return m.handleRefreshTick(msg)

	case tea.KeyPressMsg:
		return m.handleKeyPress(msg)
	}
	return m, nil
}

// View renders the full declarative Bubble Tea v2 view.
func (m Model) View() tea.View {
	v := tea.NewView(m.renderScreen())
	v.AltScreen = m.opts.AltScreen
	v.WindowTitle = m.opts.Title
	v.MouseMode = tea.MouseModeNone
	return v
}

// Run executes the read-only cockpit bound to ctx and returns how the user exited.
func Run(ctx context.Context, opts Options) (ExitReason, error) {
	if opts.Input == nil {
		opts.Input = os.Stdin
	}
	if opts.Output == nil {
		opts.Output = os.Stdout
	}
	if opts.Env == nil {
		opts.Env = os.Environ()
	}
	progOpts := []tea.ProgramOption{
		tea.WithContext(ctx),
		tea.WithInput(opts.Input),
		tea.WithOutput(opts.Output),
		tea.WithEnvironment(opts.Env),
		tea.WithoutSignalHandler(),
	}
	// Force ASCII whenever NO_COLOR is set (colorprofile v0.4.3 lets CLICOLOR_FORCE override it on non-TTYs).
	if opts.NoColor || noColorEnv(opts.Env) {
		progOpts = append(progOpts, tea.WithColorProfile(colorprofile.ASCII))
	}
	if opts.FPS > 0 {
		progOpts = append(progOpts, tea.WithFPS(opts.FPS))
	}
	loadCtx, cancelLoads := context.WithCancel(ctx)
	gate := &loadGate{}
	initModel := NewModel(opts)
	initModel.loadCtxFn = func() context.Context { return loadCtx }
	initModel.gate = gate
	finalModel, err := tea.NewProgram(initModel, progOpts...).Run()
	cancelLoads()
	gate.closeAndWait()
	if err != nil {
		if errors.Is(err, tea.ErrProgramKilled) {
			return ExitQuit, nil
		}
		return ExitQuit, fmt.Errorf("run tui: %w", err)
	}
	if m, ok := finalModel.(Model); ok {
		return m.ExitReason(), nil
	}
	return ExitQuit, nil
}

func (m *Model) applyTheme(isDark bool) {
	m.isDark = isDark
	m.theme = DefaultTheme(isDark)
	m.help.Styles = helpStyles(m.theme)
	m.spinner.Style = m.theme.RunStyle
	for i := range m.search {
		m.search[i].SetStyles(textInputStyles(isDark, m.theme))
	}
	m.syncViewportContent()
}

func (m Model) handleWatchMsg(msg watchSnapshotMsg) (tea.Model, tea.Cmd) {
	if !msg.ok {
		return m, nil
	}
	cp := msg.snap
	changed := watchTelemetryChanged(m.latestWatch, &cp)
	m.latestWatch = &cp
	cmds := []tea.Cmd{waitWatchSnapshotCmd(m.loadContext(), m.gate, m.opts.WatchCh)}
	if m.hasSnap {
		// Mirror immediate pool/online/notice updates even before disk reload finishes.
		redactor := model.NewRedactor(nil)
		prevCfgErr := m.snap.ConfigErr
		m.snap.Online = cp.Online
		m.snap.ConfigErr = safeLine(redactor, cp.ConfigErr)
		m.snap.RecentNotice = safeLine(redactor, cp.RecentNotice)
		if cp.EventsSeq > m.snap.EventsSeq {
			m.snap.EventsSeq = cp.EventsSeq
		}
		m.snap.Pools = sanitizePoolSlice(cp.Pools)
		m.snap.HasAttention = m.snap.AttentionCount > 0 || len(m.snap.Problems) > 0 || m.snap.ConfigErr != ""
		m.snap.OK = m.snap.statusOK && !m.snap.HasAttention
		if (prevCfgErr == "") != (m.snap.ConfigErr == "") {
			m.resizeInputsAndViewports()
			m.syncViewportContent()
		}
	}
	if !m.paused && (changed || !m.hasSnap) {
		if cmd := m.requestLoad(); cmd != nil {
			cmds = append(cmds, cmd)
		}
	}
	return m, tea.Batch(cmds...)
}

func (m Model) handleSnapshotLoaded(msg snapshotLoadedMsg) (tea.Model, tea.Cmd) {
	m.loading = false
	var cmds []tea.Cmd
	if msg.err != nil {
		m.loadErrText = safeLine(model.NewRedactor(nil), msg.err.Error())
	} else {
		m.loadErrText = ""
		wasRunning := m.snap.HasRunning
		prevCfgErr := m.snap.ConfigErr
		m.snap = msg.snap
		m.hasSnap = true
		m.recomputeFilteredItems()
		if (prevCfgErr == "") != (m.snap.ConfigErr == "") {
			m.resizeInputsAndViewports()
		}
		m.syncViewportContent()
		if m.snap.HasRunning && (!wasRunning || !m.spinnerRunning) {
			m.spinnerRunning = true
			cmds = append(cmds, m.spinner.Tick)
		}
	}
	if m.pendingLoad {
		m.pendingLoad = false
		if cmd := m.requestLoad(); cmd != nil {
			cmds = append(cmds, cmd)
		}
	}
	return m, tea.Batch(cmds...)
}

func (m Model) handleRefreshTick(msg refreshTickMsg) (tea.Model, tea.Cmd) {
	if msg.gen != m.tickGen {
		return m, nil
	}
	cmds := []tea.Cmd{scheduleTickCmd(m.tickGen, m.currentInterval())}
	if !m.paused {
		if cmd := m.requestLoad(); cmd != nil {
			cmds = append(cmds, cmd)
		}
	}
	return m, tea.Batch(cmds...)
}

func (m *Model) requestLoad() tea.Cmd {
	if m.opts.Source == nil {
		return nil
	}
	if m.loading {
		m.pendingLoad = true
		return nil
	}
	m.loading = true
	return loadSnapshotCmd(m.loadContext(), m.gate, m.opts.Source, m.latestWatch)
}

func (m Model) loadContext() context.Context {
	if m.loadCtxFn != nil {
		return m.loadCtxFn()
	}
	return context.Background()
}

func loadSnapshotCmd(parentCtx context.Context, gate *loadGate, src SnapshotSource, watchSnap *runtime.WatchSnapshot) tea.Cmd {
	var copySnap *runtime.WatchSnapshot
	if watchSnap != nil {
		cp := *watchSnap
		copySnap = &cp
	}
	return func() tea.Msg {
		if !gate.tryEnter() {
			return nil
		}
		defer gate.done()
		ctx, cancel := context.WithTimeout(parentCtx, loadTimeout)
		defer cancel()
		snap, err := src(ctx, copySnap)
		if parentCtx.Err() != nil {
			return nil
		}
		return snapshotLoadedMsg{snap: snap, err: err}
	}
}

func waitWatchSnapshotCmd(ctx context.Context, gate *loadGate, ch <-chan runtime.WatchSnapshot) tea.Cmd {
	return func() tea.Msg {
		if !gate.tryEnter() {
			return watchSnapshotMsg{ok: false}
		}
		defer gate.done()
		select {
		case snap, ok := <-ch:
			return watchSnapshotMsg{snap: snap, ok: ok}
		case <-ctx.Done():
			return watchSnapshotMsg{ok: false}
		}
	}
}

func scheduleTickCmd(gen uint64, interval time.Duration) tea.Cmd {
	return tea.Tick(interval, func(time.Time) tea.Msg {
		return refreshTickMsg{gen: gen}
	})
}

func watchTelemetryChanged(prev, next *runtime.WatchSnapshot) bool {
	if prev == nil {
		return true
	}
	if prev.Online != next.Online ||
		prev.EventsSeq != next.EventsSeq ||
		prev.ConfigErr != next.ConfigErr ||
		prev.RecentNotice != next.RecentNotice ||
		!slices.Equal(prev.ActiveLoops, next.ActiveLoops) ||
		!slices.Equal(prev.Pools, next.Pools) {
		return true
	}
	return false
}

func sanitizePoolSlice(in []runtime.PoolUsage) []runtime.PoolUsage {
	out := make([]runtime.PoolUsage, len(in))
	for i, p := range in {
		out[i] = runtime.PoolUsage{Name: render.SanitizeLine(p.Name), Active: p.Active, Limit: p.Limit}
	}
	return out
}

func noColorEnv(env []string) bool {
	for _, kv := range env {
		if v, ok := strings.CutPrefix(kv, "NO_COLOR="); ok && v != "" {
			return true
		}
	}
	return false
}
