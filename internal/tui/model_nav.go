package tui

import (
	"slices"

	"charm.land/bubbles/v2/key"
	tea "charm.land/bubbletea/v2"
)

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
		m.toggleSortOrder()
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
		changed := m.stateFilter != "all" || m.groupFilter != "all" || m.modeFilter != "all" || m.poolFilter != "all" || m.sortKey != "urgency" || m.sortReverse
		m.stateFilter = "all"
		m.groupFilter = "all"
		m.modeFilter = "all"
		m.poolFilter = "all"
		m.sortKey = "urgency"
		m.sortReverse = false
		return changed
	case TabEvents:
		changed := m.eventKind != "all" || m.eventSource != "all" || m.eventSortKey != "recent" || m.eventSortReverse
		m.eventKind = "all"
		m.eventSource = "all"
		m.eventSortKey = "recent"
		m.eventSortReverse = false
		return changed
	case TabLogs:
		changed := m.logLoop != "all" || m.logErrorsOnly || m.logSortKey != "recent" || m.logSortReverse
		m.logLoop = "all"
		m.logErrorsOnly = false
		m.logSortKey = "recent"
		m.logSortReverse = false
		return changed
	case TabHealth:
		changed := m.healthSortKey != "records" || m.healthSortReverse
		m.healthSortKey = "records"
		m.healthSortReverse = false
		return changed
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
	switch m.tab {
	case TabLoops:
		m.sortKey = cycleOption(SortKeys, m.sortKey)
	case TabEvents:
		m.eventSortKey = cycleOption(EventSortKeys, m.eventSortKey)
	case TabLogs:
		m.logSortKey = cycleOption(LogSortKeys, m.logSortKey)
	case TabHealth:
		m.healthSortKey = cycleOption(HealthSortKeys, m.healthSortKey)
	}
	m.recomputeFilteredItems()
	m.syncViewportContent()
}

func (m *Model) toggleSortOrder() {
	switch m.tab {
	case TabLoops:
		m.sortReverse = !m.sortReverse
	case TabEvents:
		m.eventSortReverse = !m.eventSortReverse
	case TabLogs:
		m.logSortReverse = !m.logSortReverse
	case TabHealth:
		m.healthSortReverse = !m.healthSortReverse
	}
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

	evFiltered := FilterEvents(m.snap.EventItems, m.search[TabEvents].Value(), m.eventKind, m.eventSource)
	m.eventItems = SortEvents(evFiltered, m.eventSortKey, m.eventSortReverse)
	m.restoreSelection(TabEvents)

	logFiltered := FilterLogs(m.snap.LogItems, m.search[TabLogs].Value(), m.logLoop, m.logErrorsOnly)
	m.logItems = SortLogs(logFiltered, m.logSortKey, m.logSortReverse)
	m.restoreSelection(TabLogs)

	m.sourceItems = SortSources(m.snap.Sources, m.healthSortKey, m.healthSortReverse)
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
