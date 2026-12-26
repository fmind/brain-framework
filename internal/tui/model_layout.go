package tui

import (
	"strings"
	"time"

	"charm.land/bubbles/v2/help"
	"charm.land/bubbles/v2/textinput"
	"charm.land/lipgloss/v2"
)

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

func (m Model) filterStripVisible(tab TabID) bool {
	if tab == TabHealth || m.detailZoomed {
		return false
	}
	switch tab {
	case TabLoops:
		return m.stateFilter != "all" || m.groupFilter != "all" || m.modeFilter != "all" || m.poolFilter != "all" || m.sortKey != "urgency" || m.sortReverse
	case TabEvents:
		return m.eventKind != "all" || m.eventSource != "all" || m.eventSortKey != "recent" || m.eventSortReverse
	case TabLogs:
		return m.logErrorsOnly || m.logLoop != "all" || m.logSortKey != "recent" || m.logSortReverse
	case TabHealth:
		return false
	}
	return false
}

func (m Model) isSplitLayout() bool {
	return m.tab != TabHealth && !m.detailHidden && !m.detailZoomed && m.width >= splitLayoutMinWidth
}

func (m Model) detailOuterWidth() int {
	if m.isSplitLayout() {
		return clampWidth(m.width*35/100, 44, 68)
	}
	return m.width
}

func (m Model) tablePaneWidth() int {
	if m.isSplitLayout() {
		return max(40, m.width-m.detailOuterWidth()-2)
	}
	return m.width
}

func (m Model) detailOuterHeight() int {
	if m.tab == TabHealth || m.detailHidden {
		return 0
	}
	avail := m.height - m.chromeHeaderHeight() - m.footerHeight()
	if m.detailZoomed || m.isSplitLayout() {
		return max(2, avail)
	}
	if avail < 9 {
		return 0
	}
	return min(detailCardHeight, max(4, avail/3))
}

func (m Model) tableBodyHeight() int {
	avail := m.height - m.chromeHeaderHeight() - m.footerHeight()
	if m.tab == TabHealth || m.detailZoomed {
		return 0
	}
	if m.filterStripVisible(m.tab) {
		avail--
	}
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
	if detOuter > 1 {
		detW := max(1, m.detailOuterWidth()-2)
		if m.isSplitLayout() {
			detW = max(1, m.detailOuterWidth()-1)
		}
		m.detailVP.SetWidth(detW)
		m.detailVP.SetHeight(max(1, detOuter-1))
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

func helpStyles(th Theme) help.Styles {
	keyStyle := lipgloss.NewStyle().Bold(true).Foreground(th.Primary)
	return help.Styles{
		Ellipsis:       th.MutedStyle,
		ShortKey:       keyStyle,
		ShortDesc:      th.MutedStyle,
		ShortSeparator: th.BorderStyle,
		FullKey:        keyStyle,
		FullDesc:       th.MutedStyle,
		FullSeparator:  th.BorderStyle,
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
	st.Cursor.Color = th.Focus
	return st
}
