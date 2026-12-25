package tui

import (
	"fmt"
	"image/color"
	"slices"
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

func (m Model) detailCardChrome(tab TabID) (title, rightMeta string, borderCol color.Color) {
	borderCol = m.theme.Border
	if m.detailZoomed {
		borderCol = m.theme.Primary
	}
	switch tab {
	case TabLoops:
		if r := m.selectedLoop(); r != nil {
			title = fmt.Sprintf("%s · %s · %s", r.Name, r.Mode, r.DisplayState)
			if r.Severity == "err" && !m.detailZoomed {
				borderCol = m.theme.Err
			} else if r.Severity == "warn" && !m.detailZoomed {
				borderCol = m.theme.Warn
			}
		} else {
			title = "loop details"
		}
	case TabEvents:
		if ev := m.selectedEvent(); ev != nil {
			title = fmt.Sprintf("event #%d · %s · %s", ev.Seq, ev.Kind, ev.Source)
		} else {
			title = "event details"
		}
	case TabLogs:
		if lg := m.selectedLog(); lg != nil {
			title = fmt.Sprintf("log · %s · %s", lg.Loop, lg.Severity)
			if lg.IsError && !m.detailZoomed {
				borderCol = m.theme.Err
			}
		} else {
			title = "log details"
		}
	case TabHealth:
		title = "health"
	}
	switch {
	case m.detailZoomed:
		rightMeta = "zoom · esc back · " + scrollMeta(m.detailVP.ScrollPercent())
	case tab == TabLoops && !m.isSplitLayout():
		rightMeta = "L logs · E events · enter zoom · " + scrollMeta(m.detailVP.ScrollPercent())
	case tab == TabLoops:
		rightMeta = "L·E " + scrollMeta(m.detailVP.ScrollPercent())
	default:
		rightMeta = "enter zoom · [/] scroll · " + scrollMeta(m.detailVP.ScrollPercent())
	}
	return title, rightMeta, borderCol
}

func (m Model) padDetailViewportContent(s string, innerW int) string {
	lines := strings.Split(s, "\n")
	out := make([]string, len(lines))
	for i, ln := range lines {
		out[i] = " " + truncateANSIOrPlain(ln, max(1, innerW-1))
	}
	return strings.Join(out, "\n")
}

func (m Model) renderLoopDetailBody(innerW int) string {
	r := m.selectedLoop()
	if r == nil {
		return m.theme.MutedStyle.Render("Select a loop row to inspect status, full errors, and recent logs.")
	}
	wrapW := max(16, innerW-2)
	var lines []string
	meta := []string{
		"trigger=" + r.Trigger,
		fmt.Sprintf("runs=%d  fail=%d", r.Runs, r.Failures),
	}
	if r.ConsecutiveFailures > 0 {
		meta = append(meta, fmt.Sprintf("consec=%d", r.ConsecutiveFailures))
	}
	if r.Group != "" {
		meta = append(meta, "group="+r.Group)
	}
	if r.Pool != "" {
		meta = append(meta, "pool="+r.Pool)
	}
	if r.DurationMs > 0 {
		meta = append(meta, "dur="+FormatMillis(r.DurationMs))
	}
	if r.LastSuccess != "" {
		meta = append(meta, "ok="+FormatAge(r.LastSuccess, m.snap.LoadedAt, false))
	}
	if r.EventSeq > 0 {
		meta = append(meta, fmt.Sprintf("seq=%d", r.EventSeq))
	}
	lines = append(lines, m.theme.MutedStyle.Render(lipgloss.Wrap(strings.Join(meta, "  ·  "), wrapW, " ")))

	if len(r.Reasons) > 1 || (len(r.Reasons) == 1 && r.Error == "") {
		lines = append(lines, m.theme.WarnStyle.Render("reasons: "+strings.Join(r.Reasons, ", ")))
	}
	if r.Error != "" {
		errTxt := lipgloss.Wrap("error: "+r.Error, wrapW, " ")
		lines = append(lines, m.theme.ErrStyle.Bold(true).Render(errTxt))
	}
	if r.BackoffUntil != "" {
		if left := FormatUntil(r.BackoffUntil, m.snap.LoadedAt); left != "" {
			lines = append(lines, m.theme.WarnStyle.Render("backoff: "+left+" (until "+r.BackoffUntil+")"))
		}
	}
	if r.Paused && r.PausedUntil != "" {
		lines = append(lines, m.theme.MutedStyle.Render("paused until: "+r.PausedUntil))
	}
	if r.Description != "" {
		lines = append(lines, m.theme.TextStyle.Render(lipgloss.Wrap(r.Description, wrapW, " ")))
	}
	if r.LastRunSummary != "" {
		lines = append(lines, m.theme.OKStyle.Render("last run: "+r.LastRunSummary))
	}
	if history := m.renderRecentRunHistory(r.Name, 5); history != "" {
		lines = append(lines, history)
	}
	recent := m.recentLogsForLoop(r.Name, 5)
	if len(recent) > 0 {
		lines = append(lines, m.theme.BoldStyle.Render("Recent logs"))
		for _, lg := range recent {
			st := m.theme.MutedStyle
			if lg.IsError {
				st = m.theme.ErrStyle
			}
			row := fmt.Sprintf("  %s  %-5s  %s", lg.Clock, lg.Severity, lg.Preview)
			lines = append(lines, st.Render(TruncateDisplay(row, wrapW)))
		}
	}
	return strings.Join(lines, "\n")
}

func (m Model) renderRecentRunHistory(loopName string, limit int) string {
	runs := m.recentRunsForLoop(loopName, limit)
	if len(runs) == 0 {
		return ""
	}
	dots := make([]string, len(runs))
	for i, kind := range runs {
		switch kind {
		case "err":
			dots[i] = m.theme.ErrStyle.Bold(true).Render("✗")
		case "skip":
			dots[i] = m.theme.MutedStyle.Render("–")
		case "defer":
			dots[i] = m.theme.WarnStyle.Bold(true).Render("↻")
		default:
			dots[i] = m.theme.OKStyle.Bold(true).Render("✓")
		}
	}
	return m.theme.MutedStyle.Render("history: ") + strings.Join(dots, " ") + m.theme.MutedStyle.Render("  (oldest → latest)")
}

func (m Model) recentRunsForLoop(loopName string, limit int) []string {
	var runs []string
	runIdx := map[string]int{}
	for _, lg := range m.snap.LogItems {
		if lg.Loop != loopName {
			continue
		}
		kind := classifyRunLog(lg)
		if lg.RunID != "" {
			if pos, seen := runIdx[lg.RunID]; seen {
				if kind == "err" || (runs[pos] == "ok" && kind == "defer") {
					runs[pos] = kind
				}
				continue
			}
			if len(runs) >= limit {
				break
			}
			runIdx[lg.RunID] = len(runs)
			runs = append(runs, kind)
			continue
		}
		if len(runs) >= limit {
			break
		}
		runs = append(runs, kind)
	}
	slices.Reverse(runs)
	return runs
}

func classifyRunLog(lg LogItem) string {
	switch {
	case lg.IsError:
		return "err"
	case (lg.HasExit && lg.ExitCode == 10) || lg.Message == "loop.skipped":
		return "skip"
	case (lg.HasExit && lg.ExitCode == 75) || lg.Message == "loop.deferred":
		return "defer"
	default:
		return "ok"
	}
}

func (m Model) renderEventDetailBody(innerW int) string {
	ev := m.selectedEvent()
	if ev == nil {
		return m.theme.MutedStyle.Render("Select an event row to inspect its redacted JSON payload.")
	}
	return m.colorizeJSON(ev.PrettyJSON, max(16, innerW-2))
}

func (m Model) renderLogDetailBody(innerW int) string {
	lg := m.selectedLog()
	if lg == nil {
		return m.theme.MutedStyle.Render("Select a log row to inspect its redacted JSON entry.")
	}
	return m.colorizeJSON(lg.PrettyJSON, max(16, innerW-2))
}

func (m Model) colorizeJSON(pretty string, wrapW int) string {
	wrapped := lipgloss.Wrap(pretty, wrapW, " ")
	lines := strings.Split(wrapped, "\n")
	out := make([]string, len(lines))
	for i, ln := range lines {
		if k, v, ok := strings.Cut(ln, ": "); ok && strings.HasPrefix(strings.TrimSpace(k), `"`) {
			out[i] = m.theme.AccentStyle.Render(k) + m.theme.MutedStyle.Render(": ") + m.theme.TextStyle.Render(v)
		} else {
			out[i] = m.theme.TextStyle.Render(ln)
		}
	}
	return strings.Join(out, "\n")
}

func (m Model) renderHealthBody(w int) string {
	if !m.hasSnap {
		return m.theme.MutedStyle.Render(" Loading brain health…")
	}
	padW := max(24, w-2)
	blocks := make([]string, 0, 5)
	if m.snap.Description != "" {
		blocks = append(blocks, " "+m.theme.MutedStyle.Render(TruncateDisplay(m.snap.Description, padW)))
	}
	blocks = append(blocks, m.renderKPIRow(padW), m.renderHealthIssuesCard(padW))
	if len(m.snap.Pools) > 0 {
		blocks = append(blocks, m.renderPoolsCard(padW))
	}
	if len(m.snap.Sources) > 0 {
		blocks = append(blocks, m.renderSourcesCard(padW))
	}
	return indentLines(strings.Join(blocks, "\n\n"), " ")
}

func (m Model) renderKPIRow(totalW int) string {
	noteSub := "all built"
	noteStyle := m.theme.OKStyle
	if len(m.snap.UnbuiltNotes) > 0 {
		noteSub = fmt.Sprintf("%d unbuilt", len(m.snap.UnbuiltNotes))
		noteStyle = m.theme.WarnStyle
	}
	idxSub := "index fresh"
	idxStyle := m.theme.OKStyle
	if m.snap.IndexStale {
		idxSub = "index stale"
		idxStyle = m.theme.WarnStyle
	}
	loopParts := []string{
		fmt.Sprintf("%d run", m.snap.RunningCount),
		fmt.Sprintf("%d attn", m.snap.AttentionCount),
	}
	if len(m.snap.PausedNames) > 0 {
		loopParts = append(loopParts, fmt.Sprintf("%d paused", len(m.snap.PausedNames)))
	}
	loopSub := strings.Join(loopParts, " · ")
	loopStyle := m.theme.MutedStyle
	if m.snap.AttentionCount > 0 {
		loopStyle = m.theme.ErrStyle
	} else if m.snap.RunningCount > 0 {
		loopStyle = m.theme.RunStyle
	}

	cards := []struct {
		label string
		value string
		sub   string
		subSt lipgloss.Style
		bCol  color.Color
	}{
		{"NOTES", FormatCommaInt(m.snap.Notes), noteSub, noteStyle, m.theme.Border},
		{"RECORDS", FormatCommaInt(m.snap.Records), fmt.Sprintf("%d sources", len(m.snap.Sources)), m.theme.MutedStyle, m.theme.Border},
		{"LOOPS", FormatCommaInt(len(m.snap.Loops)), loopSub, loopStyle, kpiBorder(m.snap.AttentionCount > 0, m.theme)},
		{"EVENTS", "#" + FormatCommaInt(m.snap.EventsSeq), idxSub, idxStyle, kpiBorder(m.snap.IndexStale, m.theme)},
	}

	cols := 4
	if totalW < 56 {
		cols = 1
	} else if totalW < 92 {
		cols = 2
	}
	gap := 1
	usableW := totalW - (cols-1)*gap
	baseW := max(14, usableW/cols)
	rem := max(0, usableW-baseW*cols)
	rendered := make([]string, len(cards))
	for i, c := range cards {
		cardW := baseW
		if i%cols < rem {
			cardW++
		}
		body := " " + m.theme.BoldStyle.Render(c.value) + "\n" +
			" " + c.subSt.Render(TruncateDisplay(c.sub, max(8, cardW-4)))
		rendered[i] = m.renderTitledBox(c.label, "", body, cardW, 4, c.bCol)
	}
	var rows []string
	for i := 0; i < len(rendered); i += cols {
		end := min(len(rendered), i+cols)
		rows = append(rows, lipgloss.JoinHorizontal(lipgloss.Top, interleaveStrings(rendered[i:end], strings.Repeat(" ", gap))...))
	}
	return strings.Join(rows, "\n")
}

func (m Model) renderHealthIssuesCard(totalW int) string {
	var lines []string
	borderCol := m.theme.OK
	title := "status"
	innerW := max(18, totalW-4)

	if m.snap.ConfigErr != "" {
		borderCol = m.theme.Err
		title = "attention"
		lines = append(lines, m.theme.ErrStyle.Bold(true).Render(" ✗ config: "+TruncateDisplay(m.snap.ConfigErr, innerW-11)))
	}
	for _, prob := range m.snap.Problems {
		borderCol = m.theme.Err
		title = "attention"
		lines = append(lines, m.theme.ErrStyle.Render(" ✗ "+TruncateDisplay(prob, innerW-3)))
	}
	for _, lp := range m.snap.Loops {
		if lp.PrimaryReason == "" {
			continue
		}
		if lp.Severity == "err" {
			borderCol = m.theme.Err
		} else if borderCol != m.theme.Err {
			borderCol = m.theme.Warn
		}
		title = "attention"
		rsn := strings.Join(lp.Reasons, ",")
		msg := fmt.Sprintf(" %s  %s  [%s]", stateLabelWithGlyph(lp.DisplayState), lp.Name, rsn)
		lines = append(lines, m.severityStyle(lp.Severity).Render(TruncateDisplay(msg, innerW)))
		if lp.Error != "" {
			lines = append(lines, m.theme.MutedStyle.Render("     "+TruncateDisplay(lp.Error, innerW-5)))
		}
	}
	if m.snap.IndexStale {
		if borderCol == m.theme.OK {
			borderCol = m.theme.Warn
		}
		lines = append(lines, m.theme.WarnStyle.Render(" ▲ search index stale · run bf build"))
	}
	if len(m.snap.UnbuiltNotes) > 0 {
		if borderCol == m.theme.OK {
			borderCol = m.theme.Warn
		}
		lines = append(lines, m.theme.WarnStyle.Render(fmt.Sprintf(" ▲ %d unbuilt note(s) · run bf build", len(m.snap.UnbuiltNotes))))
	}
	if n := m.snap.Orphans.Total(); n > 0 {
		if borderCol == m.theme.OK {
			borderCol = m.theme.Warn
		}
		lines = append(lines, m.theme.WarnStyle.Render(fmt.Sprintf(" ▲ %d orphan artifact(s) · run bf state prune", n)))
	}
	if len(m.snap.PausedNames) > 0 {
		lines = append(lines, m.theme.MutedStyle.Render(" ❚ paused: "+TruncateDisplay(strings.Join(m.snap.PausedNames, ", "), innerW-11)))
	}
	if len(lines) == 0 {
		lines = append(lines, m.theme.OKStyle.Render(" ✓ No issues detected · brain index and loops look healthy."))
	}
	return m.renderTitledBox(title, "", strings.Join(lines, "\n"), totalW, len(lines)+2, borderCol)
}

func (m Model) renderPoolsCard(totalW int) string {
	nameW := 8
	for _, p := range m.snap.Pools {
		nameW = max(nameW, stringDisplayWidth(p.Name))
	}
	nameW = min(24, nameW)
	barW := min(24, max(10, totalW-nameW-20))
	lines := make([]string, 0, len(m.snap.Pools))
	for _, p := range m.snap.Pools {
		st := m.theme.MutedStyle
		if p.Limit > 0 && p.Active >= p.Limit {
			st = m.theme.WarnStyle
		} else if p.Active > 0 {
			st = m.theme.RunStyle
		}
		pct := 0
		if p.Limit > 0 {
			pct = (p.Active * 100) / p.Limit
		}
		meter := m.renderBarMeter(p.Active, max(1, p.Limit), barW, st)
		line := fmt.Sprintf(" %s  %s  %d/%d  %3d%%",
			padRight(TruncateDisplay(p.Name, nameW), nameW), meter, p.Active, p.Limit, pct)
		lines = append(lines, line)
	}
	return m.renderTitledBox("concurrency pools", "", strings.Join(lines, "\n"), totalW, len(lines)+2, m.theme.Border)
}

func (m Model) renderSourcesCard(totalW int) string {
	cols := 3
	if totalW < 74 {
		cols = 1
	} else if totalW < 114 {
		cols = 2
	}
	maxRec := 1
	for _, sc := range m.snap.Sources {
		if sc.Records > maxRec {
			maxRec = sc.Records
		}
	}
	innerW := max(20, totalW-4)
	colGap := 3
	colW := max(20, (innerW-(cols-1)*colGap)/cols)
	barW := 6
	countW := max(3, len(FormatCommaInt(maxRec)))
	nameW := max(8, colW-barW-countW-3)
	rowsCount := (len(m.snap.Sources) + cols - 1) / cols
	lines := make([]string, 0, rowsCount)
	for r := range rowsCount {
		parts := make([]string, 0, cols)
		for c := range cols {
			idx := r + c*rowsCount
			if idx >= len(m.snap.Sources) {
				parts = append(parts, strings.Repeat(" ", colW))
				continue
			}
			sc := m.snap.Sources[idx]
			name := padRight(TruncateDisplay(sc.Source, nameW), nameW)
			cnt := padLeft(FormatCommaInt(sc.Records), countW)
			bar := m.renderBarMeter(sc.Records, maxRec, barW, m.theme.AccentStyle)
			parts = append(parts, name+" "+cnt+" "+bar)
		}
		lines = append(lines, " "+strings.Join(parts, strings.Repeat(" ", colGap)))
	}
	meta := fmt.Sprintf("%d sources · sorted by records", len(m.snap.Sources))
	return m.renderTitledBox("sources", meta, strings.Join(lines, "\n"), totalW, len(lines)+2, m.theme.Border)
}

func (m Model) selectedLoop() *LoopItem {
	idx := m.cursorIdx[TabLoops]
	if idx < 0 || idx >= len(m.loopItems) {
		return nil
	}
	return &m.loopItems[idx]
}

func (m Model) selectedEvent() *EventItem {
	idx := m.cursorIdx[TabEvents]
	if idx < 0 || idx >= len(m.eventItems) {
		return nil
	}
	return &m.eventItems[idx]
}

func (m Model) selectedLog() *LogItem {
	idx := m.cursorIdx[TabLogs]
	if idx < 0 || idx >= len(m.logItems) {
		return nil
	}
	return &m.logItems[idx]
}

func (m Model) recentLogsForLoop(loopName string, limit int) []LogItem {
	var out []LogItem
	for _, lg := range m.snap.LogItems {
		if lg.Loop == loopName {
			out = append(out, lg)
			if len(out) >= limit {
				break
			}
		}
	}
	return out
}

func (m Model) severityStyle(sev string) lipgloss.Style {
	switch sev {
	case "err":
		return m.theme.ErrStyle.Bold(true)
	case "warn":
		return m.theme.WarnStyle.Bold(true)
	case "run":
		return m.theme.RunStyle.Bold(true)
	case "ok":
		return m.theme.OKStyle
	default:
		return m.theme.MutedStyle
	}
}

func stateLabelWithGlyph(state string) string {
	switch state {
	case "failed":
		return "✗ failed"
	case "crashed":
		return "☠ crashed"
	case "dead-ltr":
		return "⊘ dead-ltr"
	case "missed":
		return "⚠ missed"
	case "degraded":
		return "⚠ degraded"
	case "overdue":
		return "▲ overdue"
	case "deferred":
		return "↻ deferred"
	case "running":
		return "● running"
	case "ok":
		return "✓ ok"
	case "paused":
		return "❚ paused"
	case "disabled":
		return "○ disabled"
	default:
		return "◌ " + state
	}
}

func formatRange(scroll, bodyH, shown, total int) string {
	if shown == 0 {
		if total == 0 {
			return "0"
		}
		return fmt.Sprintf("0/%d", total)
	}
	end := min(shown, scroll+bodyH)
	base := fmt.Sprintf("%d-%d/%d", scroll+1, end, shown)
	if shown < total {
		return fmt.Sprintf("%s (of %d)", base, total)
	}
	return base
}

func kpiBorder(alert bool, th Theme) color.Color {
	if alert {
		return th.Warn
	}
	return th.Border
}

func interleaveStrings(items []string, sep string) []string {
	if len(items) <= 1 {
		return slices.Clone(items)
	}
	out := make([]string, 0, len(items)*2-1)
	for i, it := range items {
		if i > 0 {
			out = append(out, sep)
		}
		out = append(out, it)
	}
	return out
}

func indentLines(s, prefix string) string {
	lines := strings.Split(s, "\n")
	for i, ln := range lines {
		if ln != "" {
			lines[i] = prefix + ln
		}
	}
	return strings.Join(lines, "\n")
}
