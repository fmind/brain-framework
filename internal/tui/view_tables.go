package tui

import (
	"fmt"
	"strings"
	"time"

	"charm.land/lipgloss/v2"
)

type tableCol struct {
	key    string
	title  string
	width  int
	right  bool
	sorted bool
}

type tableCell struct {
	text  string
	style lipgloss.Style
}

func (m Model) renderTableTab(w int, tab TabID) string {
	if m.isSplitLayout() {
		return m.renderSplitTableTab(w, tab)
	}
	parts := make([]string, 0, 2)
	if !m.detailZoomed {
		parts = append(parts, m.renderTableLeftPane(w, tab))
	}
	if outerH := m.detailOuterHeight(); outerH > 0 {
		title, rightMeta, ruleCol := m.detailCardChrome(tab)
		body := m.padDetailViewportContent(m.detailVP.View(), max(1, w-1))
		parts = append(parts, m.renderDetailSection(title, rightMeta, body, w, outerH, ruleCol))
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

	title, rightMeta, ruleCol := m.detailCardChrome(tab)
	rightLines := strings.Split(m.renderSplitDetailPane(title, rightMeta, m.detailVP.View(), rightW, availH, ruleCol), "\n")
	sep := m.theme.BorderStyle.Render("│") + " "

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
		out[i] = truncateANSIOrPlain(l+sep+r, w)
	}
	return strings.Join(out, "\n")
}

func (m Model) renderTableLeftPane(w int, tab TabID) string {
	parts := make([]string, 0, 3)
	if m.filterStripVisible(tab) {
		parts = append(parts, m.renderFilterStrip(w, tab))
	}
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
	chips, countTxt := m.activeFilterChips(tab)
	chips = append(chips, m.theme.MutedStyle.Render("esc clear"))
	left := " " + strings.Join(chips, m.theme.MutedStyle.Render(" · "))
	right := m.theme.MutedStyle.Render(countTxt) + " "
	if lipgloss.Width(left)+2+lipgloss.Width(right) > w {
		return truncateANSIOrPlain(left, w)
	}
	return joinLeftRight(left, right, w)
}

func (m Model) activeFilterChips(tab TabID) ([]string, string) {
	var chips []string
	switch tab {
	case TabLoops:
		if m.stateFilter != "all" {
			chips = append(chips, m.renderFilterChip("state", fmt.Sprintf("%s (%d)", m.stateFilter, m.stateCountFor(m.stateFilter))))
		}
		if m.groupFilter != "all" {
			chips = append(chips, m.renderFilterChip("group", m.groupFilter))
		}
		if m.modeFilter != "all" {
			chips = append(chips, m.renderFilterChip("mode", m.modeFilter))
		}
		if m.poolFilter != "all" {
			chips = append(chips, m.renderFilterChip("pool", m.poolFilter))
		}
		chips = m.appendSortChip(chips, m.sortKey, "urgency", m.sortReverse)
		return chips, formatRange(m.tableScroll[tab], m.tableBodyHeight(), len(m.loopItems), len(m.snap.Loops))
	case TabEvents:
		if m.eventKind != "all" {
			chips = append(chips, m.renderFilterChip("kind", m.eventKind))
		}
		if m.eventSource != "all" {
			chips = append(chips, m.renderFilterChip("source", m.eventSource))
		}
		chips = m.appendSortChip(chips, m.eventSortKey, "recent", m.eventSortReverse)
		return chips, formatRange(m.tableScroll[tab], m.tableBodyHeight(), len(m.eventItems), len(m.snap.EventItems))
	case TabLogs:
		if m.logErrorsOnly {
			chips = append(chips, m.renderFilterChip("scope", "errors"))
		}
		if m.logLoop != "all" {
			chips = append(chips, m.renderFilterChip("loop", m.logLoop))
		}
		chips = m.appendSortChip(chips, m.logSortKey, "recent", m.logSortReverse)
		return chips, formatRange(m.tableScroll[tab], m.tableBodyHeight(), len(m.logItems), len(m.snap.LogItems))
	case TabHealth:
		return nil, ""
	}
	return nil, ""
}

func (m Model) appendSortChip(chips []string, key, defaultKey string, rev bool) []string {
	if key == defaultKey && !rev {
		return chips
	}
	return append(chips, m.renderFilterChip("sort", key+" "+sortArrow(rev)))
}

func (m Model) tableRangeHint(tab TabID, shown, total int) string {
	if m.filterStripVisible(tab) {
		return ""
	}
	if shown > m.tableBodyHeight() || shown < total {
		return formatRange(m.tableScroll[tab], m.tableBodyHeight(), shown, total)
	}
	return ""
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

func (m Model) renderLoopsTable(w int) string {
	cols := loopColumns(w, m.loopItems, m.snap.LoadedAt, m.sortKey, m.sortReverse)
	header := m.renderTableHeader(cols, w, m.tableRangeHint(TabLoops, len(m.loopItems), len(m.snap.Loops)))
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
	maxStatus int
	maxWhen   int
	maxDur    int
	maxRF     int
}

func measureLoopMetrics(items []LoopItem, now time.Time) loopColMetrics {
	var met loopColMetrics
	for _, r := range items {
		met.maxName = max(met.maxName, stringDisplayWidth(r.Name))
		met.maxStatus = max(met.maxStatus, stringDisplayWidth(stateLabelWithGlyph(r.DisplayState)))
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

func shrinkTextCol(cur, minW, deficit int) int {
	if deficit <= 0 || cur <= minW {
		return cur
	}
	return cur - min(cur-minW, deficit)
}

func loopUsedWidth(nameW, statusW, whenW, durW, rfW int, showDur, showRF bool) int {
	colCount := 4 // LOOP, STATUS, WHEN, DETAIL
	used := nameW + statusW + whenW
	if showDur {
		colCount++
		used += durW
	}
	if showRF {
		colCount++
		used += rfW
	}
	// Lead marker (2) + inter-column gaps (2 each) + right margin (1).
	return 2 + (colCount-1)*2 + 1 + used
}

func loopColumns(w int, items []LoopItem, now time.Time, sortKey string, sortRev bool) []tableCol {
	met := measureLoopMetrics(items, now)
	statusW := clampWidth(met.maxStatus, len("Status"), 12)
	whenW := clampWidth(met.maxWhen, len("When"), 10)
	showDur := sortKey == "duration"
	durW := 0
	if showDur {
		durW = clampWidth(met.maxDur, len("Dur"), 9)
	}
	showRF := sortKey == "failures"
	rfW := 0
	if showRF {
		rfW = clampWidth(met.maxRF, len("Runs/F"), 13)
	}
	nameW := clampWidth(met.maxName, 8, 28)

	minDetail := 16
	if w < 80 {
		minDetail = 10
	}
	used := loopUsedWidth(nameW, statusW, whenW, durW, rfW, showDur, showRF)
	if deficit := minDetail - (w - used); deficit > 0 {
		nameW = shrinkTextCol(nameW, 14, deficit)
	}

	cols := make([]tableCol, 0, 5)
	cols = append(cols,
		tableCol{key: "loop", title: "Loop", width: nameW},
		tableCol{key: "status", title: "Status", width: statusW},
		tableCol{key: "when", title: "When", width: whenW, right: true},
	)
	if showDur {
		cols = append(cols, tableCol{key: "dur", title: "Dur", width: durW, right: true})
	}
	if showRF {
		cols = append(cols, tableCol{key: "rf", title: "Runs/F", width: rfW, right: true})
	}
	cols = append(cols, tableCol{key: "detail", title: "Detail"})
	return applySortAndFitLast(cols, w, activeLoopSortCol(sortKey, sortRev), sortRev)
}

func sortArrow(rev bool) string {
	if rev {
		return "↓"
	}
	return "↑"
}

func applySortAndFitLast(cols []tableCol, w int, activeKey string, rev bool) []tableCol {
	if activeKey != "" {
		for i := range cols {
			if cols[i].key != activeKey {
				continue
			}
			cols[i].title += " " + sortArrow(rev)
			cols[i].width = max(cols[i].width, stringDisplayWidth(cols[i].title))
			cols[i].sorted = true
			break
		}
	}
	used := 2 + (len(cols)-1)*2 + 1
	for _, c := range cols[:len(cols)-1] {
		used += c.width
	}
	cols[len(cols)-1].width = max(1, w-used)
	return cols
}

func activeLoopSortCol(sortKey string, rev bool) string {
	if sortKey == "urgency" && !rev {
		return ""
	}
	switch sortKey {
	case "name":
		return "loop"
	case "recent":
		return "when"
	case "duration":
		return "dur"
	case "failures":
		return "rf"
	default:
		return "status"
	}
}

func activeEventSortCol(sortKey string, rev bool) string {
	if sortKey == "recent" && !rev {
		return ""
	}
	switch sortKey {
	case "kind":
		return "kind"
	case "source":
		return "source"
	default:
		return "time"
	}
}

func activeLogSortCol(sortKey string, rev bool) string {
	if sortKey == "recent" && !rev {
		return ""
	}
	switch sortKey {
	case "loop":
		return "loop"
	case "severity":
		return "sev"
	case "duration":
		return "dur"
	default:
		return "time"
	}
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
		switch c.key {
		case "loop":
			cells = append(cells, tableCell{text: r.Name, style: nameStyle})
		case "status":
			cells = append(cells, tableCell{text: stateLabelWithGlyph(r.DisplayState), style: m.severityStyle(r.Severity)})
		case "when":
			cells = append(cells, tableCell{text: whenS, style: whenStyle})
		case "dur":
			cells = append(cells, tableCell{text: durS, style: m.theme.MutedStyle})
		case "rf":
			cells = append(cells, tableCell{text: rfS, style: rfStyle})
		case "detail":
			cells = append(cells, tableCell{text: r.Detail, style: detStyle})
		}
	}
	return cells
}

func clockFourColumns(w int, titles [3]string, col1, col2 [3]int, shrinkSecond bool, shrinkMin int) []tableCol {
	timeW := 8
	w1 := clampWidth(col1[0], col1[1], col1[2])
	w2 := clampWidth(col2[0], col2[1], col2[2])
	used := 2 + 3*2 + 1 + timeW + w1 + w2
	if deficit := 16 - (w - used); deficit > 0 {
		if shrinkSecond {
			w2 = shrinkTextCol(w2, shrinkMin, deficit)
		} else {
			w1 = shrinkTextCol(w1, shrinkMin, deficit)
		}
		used = 2 + 3*2 + 1 + timeW + w1 + w2
	}
	return []tableCol{
		{key: "time", title: "Time", width: timeW},
		{key: "col1", title: titles[0], width: w1},
		{key: "col2", title: titles[1], width: w2},
		{key: "col3", title: titles[2], width: max(10, w-used)},
	}
}

func eventColumns(w int, items []EventItem, sortKey string, sortRev bool) []tableCol {
	var maxKind, maxSrc int
	for _, ev := range items {
		maxKind = max(maxKind, stringDisplayWidth(ev.Kind))
		maxSrc = max(maxSrc, stringDisplayWidth(ev.Source))
	}
	cols := clockFourColumns(w, [3]string{"Kind", "Source", "Payload"}, [3]int{maxKind, 6, 22}, [3]int{maxSrc, 6, 26}, true, 12)
	cols[1].key = "kind"
	cols[2].key = "source"
	cols[3].key = "payload"
	return applySortAndFitLast(cols, w, activeEventSortCol(sortKey, sortRev), sortRev)
}

func (m Model) renderEventsTable(w int) string {
	cols := eventColumns(w, m.eventItems, m.eventSortKey, m.eventSortReverse)
	header := m.renderTableHeader(cols, w, m.tableRangeHint(TabEvents, len(m.eventItems), len(m.snap.EventItems)))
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

func logColumns(w int, items []LogItem, sortKey string, sortRev bool) []tableCol {
	var maxLoop, maxSev, maxDur int
	showDur := sortKey == "duration"
	for _, lg := range items {
		maxLoop = max(maxLoop, stringDisplayWidth(lg.Loop))
		maxSev = max(maxSev, stringDisplayWidth(lg.Severity))
		if showDur && lg.HasDur {
			maxDur = max(maxDur, stringDisplayWidth(FormatMillis(lg.DurationMs)))
		}
	}
	cols := clockFourColumns(w, [3]string{"Loop", "Sev", "Message"}, [3]int{maxLoop, 8, 26}, [3]int{maxSev, 3, 8}, false, 14)
	cols[1].key = "loop"
	cols[2].key = "sev"
	cols[3].key = "msg"
	if showDur {
		durW := clampWidth(maxDur, len("Dur"), 9)
		cols = []tableCol{
			cols[0],
			cols[1],
			cols[2],
			{key: "dur", title: "Dur", width: durW, right: true},
			cols[3],
		}
	}
	return applySortAndFitLast(cols, w, activeLogSortCol(sortKey, sortRev), sortRev)
}

func (m Model) renderLogsTable(w int) string {
	cols := logColumns(w, m.logItems, m.logSortKey, m.logSortReverse)
	header := m.renderTableHeader(cols, w, m.tableRangeHint(TabLogs, len(m.logItems), len(m.snap.LogItems)))
	bodyH := m.tableBodyHeight()
	if len(m.logItems) == 0 {
		return header + "\n" + m.renderEmptyRows("No log entries match the current filter · press f or esc to clear.", w, bodyH)
	}
	start := min(m.tableScroll[TabLogs], max(0, len(m.logItems)-1))
	end := min(len(m.logItems), start+bodyH)
	lines := make([]string, 0, bodyH+1)
	lines = append(lines, header)
	for i := start; i < end; i++ {
		lines = append(lines, m.renderTableRow(cols, m.logRowCells(m.logItems[i], cols), w, i == m.cursorIdx[TabLogs]))
	}
	for len(lines) < bodyH+1 {
		lines = append(lines, "")
	}
	return strings.Join(lines, "\n")
}

func (m Model) logRowCells(lg LogItem, cols []tableCol) []tableCell {
	sevStyle := m.theme.MutedStyle
	msgStyle := m.theme.TextStyle
	if lg.IsError {
		sevStyle = m.theme.ErrStyle.Bold(true)
		msgStyle = m.theme.ErrStyle
	}
	durS := "-"
	if lg.HasDur {
		durS = FormatMillis(lg.DurationMs)
	}
	cells := make([]tableCell, 0, len(cols))
	for _, c := range cols {
		switch c.key {
		case "time":
			cells = append(cells, tableCell{text: lg.Clock, style: m.theme.MutedStyle})
		case "loop":
			cells = append(cells, tableCell{text: lg.Loop, style: m.theme.BoldStyle})
		case "sev":
			cells = append(cells, tableCell{text: lg.Severity, style: sevStyle})
		case "dur":
			cells = append(cells, tableCell{text: durS, style: m.theme.MutedStyle})
		case "msg":
			cells = append(cells, tableCell{text: lg.Preview, style: msgStyle})
		}
	}
	return cells
}

func (m Model) renderTableHeader(cols []tableCol, w int, rangeHint string) string {
	var b strings.Builder
	b.WriteString(m.theme.TableHeader.Render("  "))
	for i, c := range cols {
		if i > 0 {
			b.WriteString(m.theme.TableHeader.Render("  "))
		}
		txt := TruncateDisplay(c.title, c.width)
		if i < len(cols)-1 {
			if c.right {
				txt = padLeft(txt, c.width)
			} else {
				txt = padRight(txt, c.width)
			}
		}
		if c.sorted {
			b.WriteString(m.theme.AccentStyle.Render(txt))
		} else {
			b.WriteString(m.theme.TableHeader.Render(txt))
		}
	}
	left := truncateANSIOrPlain(b.String(), w)
	if rangeHint != "" {
		right := m.theme.MutedStyle.Render(rangeHint) + " "
		if lipgloss.Width(left)+2+lipgloss.Width(right) <= w {
			return joinLeftRight(left, right, w)
		}
	}
	return left
}

func (m Model) renderTableRow(cols []tableCol, cells []tableCell, w int, selected bool) string {
	var b strings.Builder
	if selected {
		b.WriteString(m.theme.RowMarker.Render("▎ "))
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
			b.WriteString(cells[i].style.Background(m.theme.AccentBG).Render(txt))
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
