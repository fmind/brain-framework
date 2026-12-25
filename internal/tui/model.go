package tui

import (
	"context"
	"fmt"
	"io"
	"os"
	"slices"
	"strings"
	"time"

	"charm.land/bubbles/v2/help"
	"charm.land/bubbles/v2/key"
	"charm.land/bubbles/v2/spinner"
	"charm.land/bubbles/v2/textinput"
	"charm.land/bubbles/v2/viewport"
	tea "charm.land/bubbletea/v2"
	"github.com/charmbracelet/colorprofile"

	"github.com/fmind/brain-framework/v41/internal/render"
	"github.com/fmind/brain-framework/v41/internal/runtime"
)

const (
	refreshActive       = time.Second
	refreshAttention    = 2 * time.Second
	refreshIdle         = 3 * time.Second
	defaultWidth        = 100
	defaultHeight       = 28
	detailCardHeight    = 10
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

// Model holds state for the read-only Bubble Tea v2 cockpit.
//
//nolint:recvcheck // Bubble Tea requires value receivers on Init/Update/View while Update mutates the addressable copy via helpers.
type Model struct {
	opts       Options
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
	loadErr     error

	detailHidden bool
	detailZoomed bool
	searchActive bool

	stateFilter    string
	groupFilter    string
	modeFilter     string
	poolFilter     string
	sortKey        string
	sortReverse    bool
	eventKind      string
	eventSource    string
	logLoop        string
	logErrorsOnly  bool
	spinnerRunning bool

	loopItems   []LoopItem
	eventItems  []EventItem
	logItems    []LogItem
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
	h.Styles = help.DefaultStyles(isDark)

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
		opts:        opts,
		keys:        defaultKeyMap(),
		theme:       th,
		isDark:      isDark,
		help:        h,
		spinner:     sp,
		search:      inputs,
		detailVP:    viewport.New(viewport.WithWidth(defaultWidth-4), viewport.WithHeight(detailCardHeight-2)),
		healthVP:    viewport.New(viewport.WithWidth(defaultWidth), viewport.WithHeight(defaultHeight-5)),
		width:       defaultWidth,
		height:      defaultHeight,
		latestWatch: latest,
		stateFilter: stateFilter,
		groupFilter: groupFilter,
		modeFilter:  "all",
		poolFilter:  poolFilter,
		sortKey:     "urgency",
		eventKind:   "all",
		eventSource: "all",
		logLoop:     "all",
	}
}

// ExitReason returns whether the user exited via q or ctrl+c.
func (m Model) ExitReason() ExitReason { return m.exitReason }

// Init starts background color detection, initial read-only load, watch subscription, and adaptive refresh timer.
func (m Model) Init() tea.Cmd {
	cmds := []tea.Cmd{tea.RequestBackgroundColor}
	if m.opts.Source != nil {
		cmds = append(cmds, loadSnapshotCmd(m.opts.Source, m.latestWatch))
	}
	if m.opts.WatchCh != nil {
		cmds = append(cmds, waitWatchSnapshotCmd(m.opts.WatchCh))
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
		m.help.SetWidth(msg.Width)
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
	finalModel, err := tea.NewProgram(NewModel(opts), progOpts...).Run()
	if err != nil {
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
	m.help.Styles = help.DefaultStyles(isDark)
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
	cmds := []tea.Cmd{waitWatchSnapshotCmd(m.opts.WatchCh)}
	if m.hasSnap {
		// Mirror immediate pool/online/notice updates even before disk reload finishes.
		m.snap.Online = cp.Online
		m.snap.ConfigErr = render.SanitizeLine(cp.ConfigErr)
		m.snap.RecentNotice = render.SanitizeLine(cp.RecentNotice)
		if cp.EventsSeq > m.snap.EventsSeq {
			m.snap.EventsSeq = cp.EventsSeq
		}
		m.snap.Pools = sanitizePoolSlice(cp.Pools)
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
		m.loadErr = msg.err
	} else {
		m.loadErr = nil
		wasRunning := m.snap.HasRunning
		m.snap = msg.snap
		m.hasSnap = true
		m.recomputeFilteredItems()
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
	return loadSnapshotCmd(m.opts.Source, m.latestWatch)
}

func (m Model) handleKeyPress(msg tea.KeyPressMsg) (tea.Model, tea.Cmd) {
	if key.Matches(msg, m.keys.ForceQ) {
		m.exitReason = ExitInterrupt
		return m, tea.Quit
	}
	if m.searchActive && m.tab != TabHealth {
		return m.handleSearchKey(msg)
	}
	return m.handleNavKey(msg)
}

func (m Model) handleSearchKey(msg tea.KeyPressMsg) (tea.Model, tea.Cmd) {
	idx := int(m.tab)
	switch msg.String() {
	case "esc":
		m.search[idx].SetValue("")
		m.search[idx].Blur()
		m.searchActive = false
		m.recomputeFilteredItems()
		m.resizeInputsAndViewports()
		m.syncViewportContent()
		return m, nil
	case "enter":
		m.search[idx].Blur()
		m.searchActive = false
		m.resizeInputsAndViewports()
		m.syncViewportContent()
		return m, nil
	}
	var cmd tea.Cmd
	m.search[idx], cmd = m.search[idx].Update(msg)
	m.cursorIdx[idx] = 0
	m.tableScroll[idx] = 0
	m.recomputeFilteredItems()
	m.syncViewportContent()
	return m, cmd
}

func (m Model) handleNavKey(msg tea.KeyPressMsg) (tea.Model, tea.Cmd) {
	switch {
	case key.Matches(msg, m.keys.Quit):
		m.exitReason = ExitQuit
		return m, tea.Quit
	case key.Matches(msg, m.keys.Tab1):
		m.setTab(TabLoops)
	case key.Matches(msg, m.keys.Tab2):
		m.setTab(TabEvents)
	case key.Matches(msg, m.keys.Tab3):
		m.setTab(TabLogs)
	case key.Matches(msg, m.keys.Tab4):
		m.setTab(TabHealth)
	case key.Matches(msg, m.keys.NextTab):
		m.setTab((m.tab + 1) % tabCount)
	case key.Matches(msg, m.keys.PrevTab):
		m.setTab((m.tab + tabCount - 1) % tabCount)
	case key.Matches(msg, m.keys.Search):
		return m.focusSearch()
	case key.Matches(msg, m.keys.Escape):
		m.handleEscape()
	case key.Matches(msg, m.keys.Zoom):
		if m.tab != TabHealth {
			m.detailZoomed = !m.detailZoomed
			if m.detailZoomed {
				m.detailHidden = false
			}
			m.resizeInputsAndViewports()
			m.syncViewportContent()
		}
	case key.Matches(msg, m.keys.Detail):
		if m.tab != TabHealth {
			if m.detailZoomed {
				m.detailZoomed = false
				m.detailHidden = true
			} else {
				m.detailHidden = !m.detailHidden
			}
			m.resizeInputsAndViewports()
			m.syncViewportContent()
		}
	case key.Matches(msg, m.keys.Up):
		m.moveCursor(-1)
	case key.Matches(msg, m.keys.Down):
		m.moveCursor(1)
	case key.Matches(msg, m.keys.Home):
		m.jumpCursor(false)
	case key.Matches(msg, m.keys.End):
		m.jumpCursor(true)
	case key.Matches(msg, m.keys.DetUp):
		m.scrollActiveDetail(-4)
	case key.Matches(msg, m.keys.DetDn):
		m.scrollActiveDetail(4)
	case key.Matches(msg, m.keys.Filter):
		m.cycleFilter()
	case key.Matches(msg, m.keys.Attn):
		m.toggleAttentionFilter()
	case key.Matches(msg, m.keys.Group):
		m.cycleGroup()
	case key.Matches(msg, m.keys.Mode):
		m.cycleMode()
	case key.Matches(msg, m.keys.Sort):
		m.cycleSort()
	case key.Matches(msg, m.keys.JumpLogs):
		m.jumpToLoopLogs()
	case key.Matches(msg, m.keys.JumpEvents):
		m.jumpToLoopEvents()
	case key.Matches(msg, m.keys.Order):
		if m.tab == TabLoops {
			m.sortReverse = !m.sortReverse
			m.recomputeFilteredItems()
			m.syncViewportContent()
		}
	case key.Matches(msg, m.keys.Refresh):
		cmd := m.requestLoad()
		return m, cmd
	case key.Matches(msg, m.keys.Pause):
		m.paused = !m.paused
		m.tickGen++
		if !m.paused {
			return m, tea.Batch(scheduleTickCmd(m.tickGen, m.currentInterval()), m.requestLoad())
		}
	case key.Matches(msg, m.keys.Theme):
		m.applyTheme(!m.isDark)
	case key.Matches(msg, m.keys.Help):
		m.help.ShowAll = !m.help.ShowAll
		m.resizeInputsAndViewports()
	}
	return m, nil
}

func (m *Model) setTab(tab TabID) {
	if m.tab == tab {
		return
	}
	m.tab = tab
	m.searchActive = false
	for i := range m.search {
		m.search[i].Blur()
	}
	m.detailVP.SetYOffset(0)
	m.resizeInputsAndViewports()
	m.syncViewportContent()
}

func (m Model) focusSearch() (tea.Model, tea.Cmd) {
	if m.tab == TabHealth {
		return m, nil
	}
	m.detailZoomed = false
	m.searchActive = true
	cmd := m.search[m.tab].Focus()
	m.resizeInputsAndViewports()
	return m, cmd
}

func (m *Model) handleEscape() {
	if m.detailZoomed {
		m.detailZoomed = false
		m.resizeInputsAndViewports()
		m.syncViewportContent()
		return
	}
	if m.tab != TabHealth && m.search[m.tab].Value() != "" {
		m.search[m.tab].SetValue("")
		m.recomputeFilteredItems()
		m.resizeInputsAndViewports()
		m.syncViewportContent()
		return
	}
	if m.resetActiveTabFilters() {
		m.recomputeFilteredItems()
		m.syncViewportContent()
	}
}

func (m *Model) resetActiveTabFilters() bool {
	switch m.tab {
	case TabLoops:
		changed := m.stateFilter != "all" || m.groupFilter != "all" || m.modeFilter != "all"
		m.stateFilter = "all"
		m.groupFilter = "all"
		m.modeFilter = "all"
		return changed
	case TabEvents:
		changed := m.eventKind != "all" || m.eventSource != "all"
		m.eventKind = "all"
		m.eventSource = "all"
		return changed
	case TabLogs:
		changed := m.logLoop != "all" || m.logErrorsOnly
		m.logLoop = "all"
		m.logErrorsOnly = false
		return changed
	case TabHealth:
		return false
	}
	return false
}

func (m *Model) moveCursor(delta int) {
	if m.tab == TabHealth {
		if delta < 0 {
			m.healthVP.ScrollUp(-delta * 2)
		} else {
			m.healthVP.ScrollDown(delta * 2)
		}
		return
	}
	if m.detailZoomed {
		m.scrollActiveDetail(delta)
		return
	}
	idx := int(m.tab)
	n := m.activeRowCount()
	if n == 0 {
		return
	}
	next := max(0, min(n-1, m.cursorIdx[idx]+delta))
	if next == m.cursorIdx[idx] {
		return
	}
	m.cursorIdx[idx] = next
	m.captureSelectedKey(m.tab)
	m.ensureCursorVisible(idx)
	m.detailVP.SetYOffset(0)
	m.syncViewportContent()
}

func (m *Model) jumpCursor(toEnd bool) {
	if m.tab == TabHealth {
		if toEnd {
			m.healthVP.GotoBottom()
		} else {
			m.healthVP.GotoTop()
		}
		return
	}
	idx := int(m.tab)
	n := m.activeRowCount()
	if n == 0 {
		return
	}
	if toEnd {
		m.cursorIdx[idx] = n - 1
	} else {
		m.cursorIdx[idx] = 0
	}
	m.captureSelectedKey(m.tab)
	m.ensureCursorVisible(idx)
	m.detailVP.SetYOffset(0)
	m.syncViewportContent()
}

func (m *Model) scrollActiveDetail(delta int) {
	vp := &m.detailVP
	if m.tab == TabHealth {
		vp = &m.healthVP
	}
	if delta < 0 {
		vp.ScrollUp(-delta)
	} else {
		vp.ScrollDown(delta)
	}
}

func (m *Model) cycleFilter() {
	switch m.tab {
	case TabLoops:
		m.stateFilter = cycleOption(StateFilters, m.stateFilter)
	case TabEvents:
		opts := append([]string{"all"}, m.snap.EventKinds...)
		m.eventKind = cycleOption(opts, m.eventKind)
	case TabLogs:
		m.logErrorsOnly = !m.logErrorsOnly
	case TabHealth:
		return
	}
	m.recomputeFilteredItems()
	m.syncViewportContent()
}

func (m *Model) toggleAttentionFilter() {
	if m.tab != TabLoops {
		return
	}
	if m.stateFilter == "attention" {
		m.stateFilter = "all"
	} else {
		m.stateFilter = "attention"
	}
	m.recomputeFilteredItems()
	m.syncViewportContent()
}

func (m *Model) jumpToLoopLogs() {
	if m.tab != TabLoops {
		return
	}
	r := m.selectedLoop()
	if r == nil {
		return
	}
	m.logLoop = r.Name
	m.logErrorsOnly = false
	m.search[TabLogs].SetValue("")
	m.cursorIdx[TabLogs] = 0
	m.tableScroll[TabLogs] = 0
	m.selectedKey[TabLogs] = ""
	m.setTab(TabLogs)
	m.recomputeFilteredItems()
	m.syncViewportContent()
}

func (m *Model) jumpToLoopEvents() {
	if m.tab != TabLoops {
		return
	}
	r := m.selectedLoop()
	if r == nil {
		return
	}
	m.eventSource = r.Name
	m.eventKind = "all"
	m.search[TabEvents].SetValue("")
	m.cursorIdx[TabEvents] = 0
	m.tableScroll[TabEvents] = 0
	m.selectedKey[TabEvents] = ""
	m.setTab(TabEvents)
	m.recomputeFilteredItems()
	m.syncViewportContent()
}

func (m *Model) cycleGroup() {
	switch m.tab {
	case TabLoops:
		opts := append([]string{"all"}, m.snap.Groups...)
		m.groupFilter = cycleOption(opts, m.groupFilter)
	case TabEvents:
		opts := append([]string{"all"}, m.snap.EventSources...)
		m.eventSource = cycleOption(opts, m.eventSource)
	case TabLogs:
		opts := append([]string{"all"}, m.snap.LogLoops...)
		m.logLoop = cycleOption(opts, m.logLoop)
	case TabHealth:
		return
	}
	m.recomputeFilteredItems()
	m.syncViewportContent()
}

func (m *Model) cycleMode() {
	if m.tab != TabLoops {
		return
	}
	m.modeFilter = cycleOption(ModeFilters, m.modeFilter)
	m.recomputeFilteredItems()
	m.syncViewportContent()
}

func (m *Model) cycleSort() {
	if m.tab != TabLoops {
		return
	}
	m.sortKey = cycleOption(SortKeys, m.sortKey)
	m.recomputeFilteredItems()
	m.syncViewportContent()
}

func (m *Model) recomputeFilteredItems() {
	if m.groupFilter != "all" && !slices.Contains(m.snap.Groups, m.groupFilter) {
		m.groupFilter = "all"
	}
	if m.eventKind != "all" && !slices.Contains(m.snap.EventKinds, m.eventKind) {
		m.eventKind = "all"
	}
	if m.eventSource != "all" && !slices.Contains(m.snap.EventSources, m.eventSource) && !m.hasLoopNamed(m.eventSource) {
		m.eventSource = "all"
	}
	if m.logLoop != "all" && !slices.Contains(m.snap.LogLoops, m.logLoop) && !m.hasLoopNamed(m.logLoop) {
		m.logLoop = "all"
	}

	filtered := FilterLoops(m.snap.Loops, m.search[TabLoops].Value(), m.stateFilter, m.groupFilter, m.modeFilter, m.poolFilter)
	m.loopItems = SortLoops(filtered, m.sortKey, m.sortReverse)
	m.restoreSelection(TabLoops)

	m.eventItems = FilterEvents(m.snap.EventItems, m.search[TabEvents].Value(), m.eventKind, m.eventSource)
	m.restoreSelection(TabEvents)

	m.logItems = FilterLogs(m.snap.LogItems, m.search[TabLogs].Value(), m.logLoop, m.logErrorsOnly)
	m.restoreSelection(TabLogs)
}

func (m Model) hasLoopNamed(name string) bool {
	for _, lp := range m.snap.Loops {
		if lp.Name == name {
			return true
		}
	}
	return false
}

func (m *Model) activeRowCount() int {
	switch m.tab {
	case TabLoops:
		return len(m.loopItems)
	case TabEvents:
		return len(m.eventItems)
	case TabLogs:
		return len(m.logItems)
	default:
		return 0
	}
}

func (m *Model) captureSelectedKey(tab TabID) {
	idx := int(tab)
	switch tab {
	case TabLoops:
		if m.cursorIdx[idx] >= 0 && m.cursorIdx[idx] < len(m.loopItems) {
			m.selectedKey[idx] = m.loopItems[m.cursorIdx[idx]].Name
		}
	case TabEvents:
		if m.cursorIdx[idx] >= 0 && m.cursorIdx[idx] < len(m.eventItems) {
			m.selectedKey[idx] = m.eventItems[m.cursorIdx[idx]].Key
		}
	case TabLogs:
		if m.cursorIdx[idx] >= 0 && m.cursorIdx[idx] < len(m.logItems) {
			m.selectedKey[idx] = m.logItems[m.cursorIdx[idx]].Key
		}
	case TabHealth:
	}
}

func (m *Model) restoreSelection(tab TabID) {
	idx := int(tab)
	want := m.selectedKey[idx]
	pos := -1
	n := 0
	switch tab {
	case TabLoops:
		n = len(m.loopItems)
		for i, r := range m.loopItems {
			if r.Name == want {
				pos = i
				break
			}
		}
	case TabEvents:
		n = len(m.eventItems)
		for i, r := range m.eventItems {
			if r.Key == want {
				pos = i
				break
			}
		}
	case TabLogs:
		n = len(m.logItems)
		for i, r := range m.logItems {
			if r.Key == want {
				pos = i
				break
			}
		}
	case TabHealth:
		return
	}
	if n == 0 {
		m.cursorIdx[idx] = 0
		m.tableScroll[idx] = 0
		m.selectedKey[idx] = ""
		return
	}
	if pos >= 0 {
		m.cursorIdx[idx] = pos
	} else {
		m.cursorIdx[idx] = min(m.cursorIdx[idx], n-1)
		m.captureSelectedKey(tab)
	}
	m.ensureCursorVisible(idx)
}

func (m *Model) ensureCursorVisible(idx int) {
	vis := max(1, m.tableBodyHeight())
	cur := m.cursorIdx[idx]
	if cur < m.tableScroll[idx] {
		m.tableScroll[idx] = cur
	}
	if cur >= m.tableScroll[idx]+vis {
		m.tableScroll[idx] = cur - vis + 1
	}
	m.tableScroll[idx] = max(0, m.tableScroll[idx])
}

func (m *Model) currentInterval() time.Duration {
	if m.opts.RefreshInterval > 0 {
		return m.opts.RefreshInterval
	}
	if m.snap.HasRunning {
		return refreshActive
	}
	if m.snap.HasAttention {
		return refreshAttention
	}
	return refreshIdle
}

func (m *Model) searchBarVisible() bool {
	if m.tab == TabHealth || m.detailZoomed {
		return false
	}
	return m.searchActive || m.search[m.tab].Value() != ""
}

func (m Model) footerHeight() int {
	if !m.help.ShowAll {
		return 1
	}
	return max(1, strings.Count(m.help.View(m.keys), "\n")+1)
}

func (m Model) chromeHeaderHeight() int {
	h := 3 // top header + tab bar + divider
	if m.snap.ConfigErr != "" {
		h++
	}
	return h
}

func (m Model) isSplitLayout() bool {
	return m.tab != TabHealth && !m.detailHidden && !m.detailZoomed && m.width >= splitLayoutMinWidth
}

func (m Model) detailOuterWidth() int {
	if m.isSplitLayout() {
		return clampWidth(m.width*35/100, 44, 72)
	}
	return m.width
}

func (m Model) tablePaneWidth() int {
	if m.isSplitLayout() {
		return max(40, m.width-m.detailOuterWidth()-1)
	}
	return m.width
}

func (m Model) detailOuterHeight() int {
	if m.tab == TabHealth || m.detailHidden {
		return 0
	}
	avail := m.height - m.chromeHeaderHeight() - m.footerHeight()
	if m.detailZoomed || m.isSplitLayout() {
		return max(3, avail)
	}
	h := min(detailCardHeight, max(5, avail/3))
	if avail < 10 {
		return 0
	}
	return h
}

func (m Model) tableBodyHeight() int {
	avail := m.height - m.chromeHeaderHeight() - m.footerHeight()
	if m.tab == TabHealth || m.detailZoomed {
		return 0
	}
	avail-- // filter strip
	if m.searchBarVisible() {
		avail--
	}
	if !m.isSplitLayout() {
		avail -= m.detailOuterHeight()
	}
	avail-- // table header
	return max(1, avail)
}

func (m *Model) resizeInputsAndViewports() {
	inW := max(10, m.tablePaneWidth()-4)
	for i := range m.search {
		m.search[i].SetWidth(inW)
	}
	detOuter := m.detailOuterHeight()
	if detOuter > 2 {
		m.detailVP.SetWidth(max(1, m.detailOuterWidth()-4))
		m.detailVP.SetHeight(max(1, detOuter-2))
	}
	healthH := max(1, m.height-m.chromeHeaderHeight()-m.footerHeight())
	m.healthVP.SetWidth(max(1, m.width))
	m.healthVP.SetHeight(healthH)
}

func (m *Model) syncViewportContent() {
	innerW := max(10, m.detailVP.Width())
	switch m.tab {
	case TabLoops:
		m.detailVP.SetContent(m.renderLoopDetailBody(innerW))
	case TabEvents:
		m.detailVP.SetContent(m.renderEventDetailBody(innerW))
	case TabLogs:
		m.detailVP.SetContent(m.renderLogDetailBody(innerW))
	case TabHealth:
		m.healthVP.SetContent(m.renderHealthBody(max(20, m.healthVP.Width())))
	}
}

func textInputStyles(isDark bool, th Theme) textinput.Styles {
	st := textinput.DefaultStyles(isDark)
	st.Focused.Prompt = th.AccentStyle
	st.Focused.Text = th.TextStyle
	st.Focused.Placeholder = th.MutedStyle
	st.Blurred.Prompt = th.MutedStyle
	st.Blurred.Text = th.TextStyle
	st.Blurred.Placeholder = th.MutedStyle
	st.Cursor.Color = th.Primary
	return st
}

func loadSnapshotCmd(src SnapshotSource, watchSnap *runtime.WatchSnapshot) tea.Cmd {
	var copySnap *runtime.WatchSnapshot
	if watchSnap != nil {
		cp := *watchSnap
		copySnap = &cp
	}
	return func() tea.Msg {
		ctx, cancel := context.WithTimeout(context.Background(), loadTimeout)
		defer cancel()
		snap, err := src(ctx, copySnap)
		return snapshotLoadedMsg{snap: snap, err: err}
	}
}

func waitWatchSnapshotCmd(ch <-chan runtime.WatchSnapshot) tea.Cmd {
	return func() tea.Msg {
		snap, ok := <-ch
		return watchSnapshotMsg{snap: snap, ok: ok}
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
