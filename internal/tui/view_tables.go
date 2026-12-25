package tui

import (
	"fmt"
	"strconv"
	"strings"
	"time"

	"charm.land/lipgloss/v2"
)

type tableCol struct {
	title string
	width int
	right bool
}

type tableCell struct {
	text  string
	style lipgloss.Style
}

func (m Model) renderTableTab(w int, tab TabID) string {
	if m.isSplitLayout() {
		return m.renderSplitTableTab(w, tab)
	}
	parts := make([]string, 0, 5)
	if !m.detailZoomed {
		parts = append(parts, m.renderTableLeftPane(w, tab))
	}
	if outerH := m.detailOuterHeight(); outerH > 0 {
		title, rightMeta, borderCol := m.detailCardChrome(tab)
		body := m.padDetailViewportContent(m.detailVP.View(), max(1, w-4))
		parts = append(parts, m.renderTitledBox(title, rightMeta, body, w, outerH, borderCol))
	}
	return strings.Join(parts, "\n")
}

func (m Model) renderSplitTableTab(w int, tab TabID) string {
	leftW := m.tablePaneWidth()
	rightW := m.detailOuterWidth()
	availH := m.detailOuterHeight()

	leftLines := strings.Split(m.renderTableLeftPane(leftW, tab), "\n")
	if len(leftLines) > availH {
		leftLines = leftLines[:availH]
	}
	for len(leftLines) < availH {
		leftLines = append(leftLines, "")
	}

	title, rightMeta, borderCol := m.detailCardChrome(tab)
	body := m.padDetailViewportContent(m.detailVP.View(), max(1, rightW-4))
	rightLines := strings.Split(m.renderTitledBox(title, rightMeta, body, rightW, availH, borderCol), "\n")

	out := make([]string, availH)
	for i := range availH {
		l := truncateANSIOrPlain(leftLines[i], leftW)
		if lw := lipgloss.Width(l); lw < leftW {
			l += strings.Repeat(" ", leftW-lw)
		}
		r := ""
		if i < len(rightLines) {
			r = rightLines[i]
		}
		out[i] = truncateANSIOrPlain(l+" "+r, w)
	}
	return strings.Join(out, "\n")
}

func (m Model) renderTableLeftPane(w int, tab TabID) string {
	parts := make([]string, 0, 3)
	parts = append(parts, m.renderFilterStrip(w, tab))
	if m.searchBarVisible() {
		parts = append(parts, " "+m.search[tab].View())
	}
	switch tab {
	case TabLoops:
		parts = append(parts, m.renderLoopsTable(w))
	case TabEvents:
		parts = append(parts, m.renderEventsTable(w))
	case TabLogs:
		parts = append(parts, m.renderLogsTable(w))
	case TabHealth:
	}
	return strings.Join(parts, "\n")
}

func (m Model) renderFilterStrip(w int, tab TabID) string {
	var chips []string
	countTxt := ""
	switch tab {
	case TabLoops:
		stateLbl := fmt.Sprintf("%s (%d)", m.stateFilter, m.stateCountFor(m.stateFilter))
		chips = append(chips,
			m.renderFilterChip("state", stateLbl, m.stateFilter != "all"),
			m.renderFilterChip("group", m.groupFilter, m.groupFilter != "all"),
			m.renderFilterChip("mode", m.modeFilter, m.modeFilter != "all"),
		)
		if m.poolFilter != "all" {
			chips = append(chips, m.renderFilterChip("pool", m.poolFilter, true))
		}
		arrow := "↑"
		if m.sortReverse {
			arrow = "↓"
		}
		chips = append(chips, m.renderFilterChip("sort", m.sortKey+" "+arrow, m.sortKey != "urgency" || m.sortReverse))
		countTxt = formatRange(m.tableScroll[tab], m.tableBodyHeight(), len(m.loopItems), len(m.snap.Loops))
		if w >= 112 {
			summary := m.formatStateSummaryCounts()
			if summary != "" {
				countTxt = summary + "  " + countTxt
			}
		}
	case TabEvents:
		chips = append(chips,
			m.renderFilterChip("kind", m.eventKind, m.eventKind != "all"),
			m.renderFilterChip("source", m.eventSource, m.eventSource != "all"),
		)
		countTxt = formatRange(m.tableScroll[tab], m.tableBodyHeight(), len(m.eventItems), len(m.snap.EventItems))
	case TabLogs:
		scope := "all"
		if m.logErrorsOnly {
			scope = "errors"
		}
		chips = append(chips,
			m.renderFilterChip("scope", scope, m.logErrorsOnly),
			m.renderFilterChip("loop", m.logLoop, m.logLoop != "all"),
		)
		countTxt = formatRange(m.tableScroll[tab], m.tableBodyHeight(), len(m.logItems), len(m.snap.LogItems))
	case TabHealth:
	}
	if !m.searchBarVisible() {
		chips = append(chips, m.theme.MutedStyle.Render("/ search"))
	}
	left := " " + strings.Join(chips, m.theme.MutedStyle.Render(" · "))
	right := m.theme.MutedStyle.Render(countTxt) + " "
	if lipgloss.Width(left)+2+lipgloss.Width(right) > w {
		return truncateANSIOrPlain(left, w)
	}
	return joinLeftRight(left, right, w)
}

func (m Model) stateCountFor(stateFilter string) int {
	sc := m.snap.StateCounts
	switch stateFilter {
	case "attention":
		return sc.Attention
	case "running":
		return sc.Running
	case "ok":
		return sc.OK
	case "paused":
		return sc.Paused
	case "idle":
		return sc.Idle
	case "disabled":
		return sc.Disabled
	default:
		return sc.All
	}
}

func (m Model) formatStateSummaryCounts() string {
	sc := m.snap.StateCounts
	if sc.All == 0 {
		return ""
	}
	return fmt.Sprintf("attn:%d run:%d ok:%d", sc.Attention, sc.Running, sc.OK)
}

func (m Model) renderLoopsTable(w int) string {
	cols := loopColumns(w, m.loopItems, m.snap.LoadedAt)
	header := m.renderTableHeader(cols, w)
	bodyH := m.tableBodyHeight()
	if len(m.loopItems) == 0 {
		return header + "\n" + m.renderEmptyRows("No loops match the current filter · press esc or f to reset.", w, bodyH)
	}
	start := min(m.tableScroll[TabLoops], max(0, len(m.loopItems)-1))
	end := min(len(m.loopItems), start+bodyH)
	lines := make([]string, 0, bodyH+1)
	lines = append(lines, header)
	for i := start; i < end; i++ {
		r := m.loopItems[i]
		cells := m.loopRowCells(r, cols)
		lines = append(lines, m.renderTableRow(cols, cells, w, i == m.cursorIdx[TabLoops]))
	}
	for len(lines) < bodyH+1 {
		lines = append(lines, "")
	}
	return strings.Join(lines, "\n")
}

type loopColMetrics struct {
	maxName   int
	maxGroup  int
	hasGroup  bool
	maxStatus int
	maxTrig   int
	maxWhen   int
	maxDur    int
	maxRF     int
}

func measureLoopMetrics(items []LoopItem, now time.Time) loopColMetrics {
	var met loopColMetrics
	for _, r := range items {
		met.maxName = max(met.maxName, stringDisplayWidth(r.Name))
		if r.Group != "" {
			met.hasGroup = true
			met.maxGroup = max(met.maxGroup, stringDisplayWidth(r.Group))
		}
		met.maxStatus = max(met.maxStatus, stringDisplayWidth(stateLabelWithGlyph(r.DisplayState)))
		met.maxTrig = max(met.maxTrig, stringDisplayWidth(r.Trigger))
		met.maxWhen = max(met.maxWhen, stringDisplayWidth(FormatAge(r.WhenTS, now, r.DisplayState == "running")))
		met.maxDur = max(met.maxDur, stringDisplayWidth(FormatMillis(r.DurationMs)))
		met.maxRF = max(met.maxRF, stringDisplayWidth(loopRFText(r)))
	}
	return met
}

func loopRFText(r LoopItem) string {
	if r.Runs > 0 || r.Failures > 0 {
		return fmt.Sprintf("%d/%d", r.Runs, r.Failures)
	}
	return "-"
}

func clampWidth(val, minW, maxW int) int {
	return max(minW, min(maxW, val))
}

func shrinkTextCol(cur, minW, deficit int) (next, rem int) {
	if deficit <= 0 || cur <= minW {
		return cur, deficit
	}
	cut := min(cur-minW, deficit)
	return cur - cut, deficit - cut
}

func loopUsedWidth(nameW, groupW, statusW, trigW, whenW, durW, rfW int, showGroup, showTrig bool) int {
	colCount := 6 // LOOP, STATUS, WHEN, DUR, RUNS/F, DETAIL
	used := nameW + statusW + whenW + durW + rfW
	if showGroup {
		colCount++
		used += groupW
	}
	if showTrig {
		colCount++
		used += trigW
	}
	// Lead marker (2) + inter-column gaps (2 each) + right margin (1).
	return 2 + (colCount-1)*2 + 1 + used
}

func loopColumns(w int, items []LoopItem, now time.Time) []tableCol {
	met := measureLoopMetrics(items, now)
	statusW := clampWidth(met.maxStatus, len("STATUS"), 12)
	whenW := clampWidth(met.maxWhen, len("WHEN"), 10)
	durW := clampWidth(met.maxDur, len("DUR"), 9)
	rfW := clampWidth(met.maxRF, len("RUNS/F"), 13)

	nameW := clampWidth(met.maxName, 8, 28)
	showGroup := met.hasGroup && w >= 96
	groupW := 0
	if showGroup {
		groupW = clampWidth(met.maxGroup, 5, 14)
	}
	showTrig := w >= 82
	trigW := 0
	if showTrig {
		trigW = clampWidth(met.maxTrig, 8, 26)
	}

	minDetail := 16
	if w < 80 {
		minDetail = 10
	}
	used := loopUsedWidth(nameW, groupW, statusW, trigW, whenW, durW, rfW, showGroup, showTrig)
	deficit := minDetail - (w - used)
	if deficit > 0 && showTrig {
		trigW, deficit = shrinkTextCol(trigW, 12, deficit)
	}
	if deficit > 0 {
		nameW, deficit = shrinkTextCol(nameW, 14, deficit)
	}
	if deficit > 0 && showGroup {
		showGroup = false
		groupW = 0
		used = loopUsedWidth(nameW, groupW, statusW, trigW, whenW, durW, rfW, showGroup, showTrig)
		deficit = minDetail - (w - used)
	}
	if deficit > 0 && showTrig {
		showTrig = false
		trigW = 0
	}
	used = loopUsedWidth(nameW, groupW, statusW, trigW, whenW, durW, rfW, showGroup, showTrig)
	detailW := max(1, w-used)

	cols := make([]tableCol, 0, 8)
	cols = append(cols, tableCol{title: "LOOP", width: nameW})
	if showGroup {
		cols = append(cols, tableCol{title: "GROUP", width: groupW})
	}
	cols = append(cols, tableCol{title: "STATUS", width: statusW})
	if showTrig {
		cols = append(cols, tableCol{title: "TRIGGER", width: trigW})
	}
	cols = append(cols,
		tableCol{title: "WHEN", width: whenW, right: true},
		tableCol{title: "DUR", width: durW, right: true},
		tableCol{title: "RUNS/F", width: rfW, right: true},
		tableCol{title: "DETAIL", width: detailW},
	)
	return cols
}

func (m Model) loopRowCells(r LoopItem, cols []tableCol) []tableCell {
	now := m.snap.LoadedAt
	whenS := FormatAge(r.WhenTS, now, r.DisplayState == "running")
	durS := FormatMillis(r.DurationMs)
	rfS := loopRFText(r)
	nameStyle := m.theme.BoldStyle
	detStyle := m.theme.TextStyle
	switch {
	case !r.Enabled:
		nameStyle = m.theme.MutedStyle
		detStyle = m.theme.MutedStyle
	case r.Severity == "err":
		detStyle = m.theme.ErrStyle
	case r.Severity == "warn":
		detStyle = m.theme.WarnStyle
	}
	rfStyle := m.theme.MutedStyle
	switch {
	case r.ConsecutiveFailures > 0:
		rfStyle = m.theme.ErrStyle
	case r.Failures > 0:
		rfStyle = m.theme.WarnStyle
	case r.Runs > 0:
		rfStyle = m.theme.TextStyle
	}
	whenStyle := m.theme.MutedStyle
	if r.DisplayState == "running" {
		whenStyle = m.theme.RunStyle
	}
	cells := make([]tableCell, 0, len(cols))
	for _, c := range cols {
		switch c.title {
		case "LOOP":
			cells = append(cells, tableCell{text: r.Name, style: nameStyle})
		case "GROUP":
			g := r.Group
			if g == "" {
				g = "-"
			}
			cells = append(cells, tableCell{text: g, style: m.theme.MutedStyle})
		case "STATUS":
			cells = append(cells, tableCell{text: stateLabelWithGlyph(r.DisplayState), style: m.severityStyle(r.Severity)})
		case "TRIGGER":
			cells = append(cells, tableCell{text: r.Trigger, style: m.theme.MutedStyle})
		case "WHEN":
			cells = append(cells, tableCell{text: whenS, style: whenStyle})
		case "DUR":
			cells = append(cells, tableCell{text: durS, style: m.theme.MutedStyle})
		case "RUNS/F":
			cells = append(cells, tableCell{text: rfS, style: rfStyle})
		case "DETAIL":
			cells = append(cells, tableCell{text: r.Detail, style: detStyle})
		}
	}
	return cells
}

func eventColumns(w int, items []EventItem) []tableCol {
	var maxSeq, maxKind, maxSrc int
	for _, ev := range items {
		maxSeq = max(maxSeq, len(strconv.Itoa(ev.Seq)))
		maxKind = max(maxKind, stringDisplayWidth(ev.Kind))
		maxSrc = max(maxSrc, stringDisplayWidth(ev.Source))
	}
	seqW := clampWidth(maxSeq, 3, 9)
	timeW := 8
	kindW := clampWidth(maxKind, 6, 22)
	srcW := clampWidth(maxSrc, 6, 26)
	used := 2 + 4*2 + 1 + seqW + timeW + kindW + srcW
	if deficit := 16 - (w - used); deficit > 0 {
		srcW, _ = shrinkTextCol(srcW, 12, deficit)
		used = 2 + 4*2 + 1 + seqW + timeW + kindW + srcW
	}
	return []tableCol{
		{title: "SEQ", width: seqW, right: true},
		{title: "TIME", width: timeW},
		{title: "KIND", width: kindW},
		{title: "SOURCE", width: srcW},
		{title: "PAYLOAD", width: max(10, w-used)},
	}
}

func (m Model) renderEventsTable(w int) string {
	cols := eventColumns(w, m.eventItems)
	header := m.renderTableHeader(cols, w)
	bodyH := m.tableBodyHeight()
	if len(m.eventItems) == 0 {
		return header + "\n" + m.renderEmptyRows("No events recorded yet · press f or esc to clear filters.", w, bodyH)
	}
	start := min(m.tableScroll[TabEvents], max(0, len(m.eventItems)-1))
	end := min(len(m.eventItems), start+bodyH)
	lines := make([]string, 0, bodyH+1)
	lines = append(lines, header)
	for i := start; i < end; i++ {
		ev := m.eventItems[i]
		cells := []tableCell{
			{text: strconv.Itoa(ev.Seq), style: m.theme.MutedStyle},
			{text: ev.Clock, style: m.theme.MutedStyle},
			{text: ev.Kind, style: m.theme.KindStyle},
			{text: ev.Source, style: m.theme.TextStyle},
			{text: ev.Preview, style: m.theme.MutedStyle},
		}
		lines = append(lines, m.renderTableRow(cols, cells, w, i == m.cursorIdx[TabEvents]))
	}
	for len(lines) < bodyH+1 {
		lines = append(lines, "")
	}
	return strings.Join(lines, "\n")
}

func logColumns(w int, items []LogItem) []tableCol {
	var maxLoop, maxSev, maxExit, maxDur int
	for _, lg := range items {
		maxLoop = max(maxLoop, stringDisplayWidth(lg.Loop))
		maxSev = max(maxSev, stringDisplayWidth(lg.Severity))
		if lg.HasExit {
			maxExit = max(maxExit, len(strconv.Itoa(lg.ExitCode)))
		}
		if lg.HasDur {
			maxDur = max(maxDur, stringDisplayWidth(FormatMillis(lg.DurationMs)))
		}
	}
	timeW := 8
	loopW := clampWidth(maxLoop, 8, 26)
	sevW := clampWidth(maxSev, 3, 8)
	exitW := clampWidth(maxExit, 4, 6)
	durW := clampWidth(maxDur, 4, 9)
	used := 2 + 5*2 + 1 + timeW + loopW + sevW + exitW + durW
	if deficit := 16 - (w - used); deficit > 0 {
		loopW, _ = shrinkTextCol(loopW, 14, deficit)
		used = 2 + 5*2 + 1 + timeW + loopW + sevW + exitW + durW
	}
	return []tableCol{
		{title: "TIME", width: timeW},
		{title: "LOOP", width: loopW},
		{title: "SEV", width: sevW},
		{title: "EXIT", width: exitW, right: true},
		{title: "DUR", width: durW, right: true},
		{title: "MESSAGE", width: max(10, w-used)},
	}
}

func (m Model) renderLogsTable(w int) string {
	cols := logColumns(w, m.logItems)
	header := m.renderTableHeader(cols, w)
	bodyH := m.tableBodyHeight()
	if len(m.logItems) == 0 {
		return header + "\n" + m.renderEmptyRows("No log entries match the current filter · press f or esc to clear.", w, bodyH)
	}
	start := min(m.tableScroll[TabLogs], max(0, len(m.logItems)-1))
	end := min(len(m.logItems), start+bodyH)
	lines := make([]string, 0, bodyH+1)
	lines = append(lines, header)
	for i := start; i < end; i++ {
		lg := m.logItems[i]
		exitS := ""
		exitStyle := m.theme.MutedStyle
		if lg.HasExit {
			exitS = strconv.Itoa(lg.ExitCode)
			if lg.ExitCode != 0 && lg.ExitCode != 10 && lg.ExitCode != 75 {
				exitStyle = m.theme.ErrStyle
			}
		}
		durS := "-"
		if lg.HasDur {
			durS = FormatMillis(lg.DurationMs)
		}
		sevStyle := m.theme.MutedStyle
		msgStyle := m.theme.TextStyle
		if lg.IsError {
			sevStyle = m.theme.ErrStyle.Bold(true)
			msgStyle = m.theme.ErrStyle
		}
		cells := []tableCell{
			{text: lg.Clock, style: m.theme.MutedStyle},
			{text: lg.Loop, style: m.theme.BoldStyle},
			{text: lg.Severity, style: sevStyle},
			{text: exitS, style: exitStyle},
			{text: durS, style: m.theme.MutedStyle},
			{text: lg.Preview, style: msgStyle},
		}
		lines = append(lines, m.renderTableRow(cols, cells, w, i == m.cursorIdx[TabLogs]))
	}
	for len(lines) < bodyH+1 {
		lines = append(lines, "")
	}
	return strings.Join(lines, "\n")
}

func (m Model) renderTableHeader(cols []tableCol, w int) string {
	var b strings.Builder
	b.WriteString("  ")
	used := 2
	for i, c := range cols {
		if i > 0 {
			b.WriteString("  ")
			used += 2
		}
		txt := TruncateDisplay(c.title, c.width)
		if c.right {
			txt = padLeft(txt, c.width)
		} else {
			txt = padRight(txt, c.width)
		}
		b.WriteString(txt)
		used += c.width
	}
	if used < w {
		b.WriteString(strings.Repeat(" ", w-used))
	}
	return m.theme.TableHeader.Render(truncateANSIOrPlain(b.String(), w))
}

func (m Model) renderTableRow(cols []tableCol, cells []tableCell, w int, selected bool) string {
	var b strings.Builder
	if selected {
		b.WriteString(m.theme.RowSelected.Render("▎ "))
	} else {
		b.WriteString("  ")
	}
	used := 2
	for i, c := range cols {
		if i > 0 {
			if selected {
				b.WriteString(m.theme.RowSelected.Render("  "))
			} else {
				b.WriteString("  ")
			}
			used += 2
		}
		txt := TruncateDisplay(cells[i].text, c.width)
		if c.right {
			txt = padLeft(txt, c.width)
		} else {
			txt = padRight(txt, c.width)
		}
		if selected {
			st := cells[i].style.Background(m.theme.AccentBG).Bold(true)
			b.WriteString(st.Render(txt))
		} else {
			b.WriteString(cells[i].style.Render(txt))
		}
		used += c.width
	}
	if used < w {
		pad := strings.Repeat(" ", w-used)
		if selected {
			b.WriteString(m.theme.RowSelected.Render(pad))
		} else {
			b.WriteString(pad)
		}
	}
	return truncateANSIOrPlain(b.String(), w)
}

func (m Model) renderEmptyRows(msg string, w, bodyH int) string {
	lines := make([]string, bodyH)
	mid := bodyH / 2
	for i := range lines {
		if i == mid {
			lines[i] = lipgloss.PlaceHorizontal(w, lipgloss.Center, m.theme.MutedStyle.Render(msg))
		}
	}
	return strings.Join(lines, "\n")
}
