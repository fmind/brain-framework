package tui

import (
	"fmt"
	"image/color"
	"strconv"
	"strings"

	"charm.land/lipgloss/v2"
)

func (m Model) renderScreen() string {
	w := max(1, m.width)
	h := max(1, m.height)
	if w < 40 || h < 12 {
		return m.renderCompactFallback(w, h)
	}

	sections := []string{
		m.renderHeader(w),
		m.renderTabBar(w),
		m.theme.BorderStyle.Render(strings.Repeat("─", w)),
	}
	if m.snap.ConfigErr != "" {
		sections = append(sections, m.renderConfigErrorBanner(w))
	}

	switch m.tab {
	case TabLoops:
		sections = append(sections, m.renderTableTab(w, TabLoops))
	case TabEvents:
		sections = append(sections, m.renderTableTab(w, TabEvents))
	case TabLogs:
		sections = append(sections, m.renderTableTab(w, TabLogs))
	case TabHealth:
		sections = append(sections, m.healthVP.View())
	}

	footer := m.renderFooter(w)
	content := strings.Join(sections, "\n")
	lines := strings.Split(content, "\n")
	footerLines := strings.Split(footer, "\n")
	targetBody := max(1, h-len(footerLines))
	if len(lines) > targetBody {
		lines = lines[:targetBody]
	}
	for len(lines) < targetBody {
		lines = append(lines, "")
	}
	lines = append(lines, footerLines...)
	return strings.Join(lines, "\n")
}

func (m Model) renderCompactFallback(w, h int) string {
	title := "bf status"
	if m.opts.WatchMode {
		title = "bf watch"
	}
	status := "HEALTHY"
	if !m.snap.OK {
		status = fmt.Sprintf("ATTN (%d)", m.snap.AttentionCount)
	}
	body := strings.Join([]string{
		m.theme.BrandPill.Render(title) + " " + m.theme.BoldStyle.Render(m.snap.Brain),
		status + fmt.Sprintf("  notes=%d rec=%d", m.snap.Notes, m.snap.Records),
		m.theme.MutedStyle.Render(fmt.Sprintf("Resize terminal (%dx%d) · q quit", w, h)),
	}, "\n")
	return lipgloss.Place(w, h, lipgloss.Left, lipgloss.Top, body)
}

func (m Model) renderHeader(w int) string {
	brand := "bf status"
	if m.opts.WatchMode {
		brand = "bf watch"
	}
	leftParts := []string{m.theme.BrandPill.Render(brand)}
	if m.snap.Brain != "" {
		leftParts = append(leftParts, m.theme.BoldStyle.Render(m.snap.Brain))
	} else if !m.hasSnap {
		leftParts = append(leftParts, m.theme.MutedStyle.Render("loading…"))
	}

	if m.hasSnap {
		leftParts = append(leftParts, m.renderHeaderBadges()...)
	}

	left := strings.Join(leftParts, " ")
	right := m.renderHeaderRight(w)
	if lipgloss.Width(left)+2+lipgloss.Width(right) > w {
		return truncateANSIOrPlain(left, w)
	}
	return joinLeftRight(left, right, w)
}

func (m Model) renderHeaderBadges() []string {
	badges := make([]string, 0, 3)
	if m.snap.OK {
		badges = append(badges, m.theme.BadgeOK.Render("● HEALTHY"))
	} else {
		label := "▲ ATTENTION"
		if n := m.attentionBadgeCount(); n > 0 {
			label = fmt.Sprintf("▲ ATTENTION · %d", n)
		}
		badges = append(badges, m.theme.BadgeErr.Render(label))
	}
	badges = append(badges, m.renderConnectivityBadge())
	if m.snap.RunningCount > 0 {
		badges = append(badges, m.theme.BadgeRun.Render(fmt.Sprintf("%s %d run", m.spinner.View(), m.snap.RunningCount)))
	}
	return badges
}

func (m Model) attentionBadgeCount() int {
	if m.snap.AttentionCount > 0 {
		return m.snap.AttentionCount
	}
	return len(m.snap.Problems)
}

func (m Model) renderConnectivityBadge() string {
	if m.opts.WatchMode {
		if m.snap.Online {
			return m.theme.OKStyle.Render("● online")
		}
		return m.theme.ErrStyle.Render("○ offline")
	}
	if m.snap.WatchRunning {
		return m.theme.OKStyle.Render("◉ watch")
	}
	return m.theme.MutedStyle.Render("○ watch off")
}

func (m Model) renderHeaderRight(w int) string {
	rightParts := make([]string, 0, 3)
	if m.hasSnap && w >= 112 {
		counts := fmt.Sprintf("%s notes · %s rec · %d src · #%d",
			FormatCommaInt(m.snap.Notes), FormatCommaInt(m.snap.Records), len(m.snap.Sources), m.snap.EventsSeq)
		rightParts = append(rightParts, m.theme.MutedStyle.Render(counts))
	}
	rightParts = append(rightParts, m.renderRefreshBadge())
	if !m.snap.LoadedAt.IsZero() && w >= 82 {
		rightParts = append(rightParts, m.theme.MutedStyle.Render(m.snap.LoadedAt.UTC().Format("15:04:05Z")))
	}
	return strings.Join(rightParts, " ")
}

func (m Model) renderRefreshBadge() string {
	if m.paused {
		return m.theme.BadgeWarn.Render("PAUSED")
	}
	rate := fmt.Sprintf("%gs", m.currentInterval().Seconds())
	if m.snap.HasRunning {
		return m.theme.BadgeRun.Render("LIVE " + rate)
	}
	return m.theme.BadgeDim.Render(rate)
}

func (m Model) renderTabBar(w int) string {
	tabs := []struct {
		id    TabID
		label string
		alert int
	}{
		{TabLoops, fmt.Sprintf("1 Loops %d", len(m.snap.Loops)), m.snap.AttentionCount},
		{TabEvents, fmt.Sprintf("2 Events %d", len(m.snap.EventItems)), 0},
		{TabLogs, fmt.Sprintf("3 Logs %d", len(m.snap.LogItems)), 0},
		{TabHealth, "4 Health", len(m.snap.Problems)},
	}
	renderedTabs := make([]string, 0, len(tabs))
	for _, t := range tabs {
		text := t.label
		if t.alert > 0 {
			alertTxt := fmt.Sprintf("!%d", t.alert)
			if t.id == m.tab {
				renderedTabs = append(renderedTabs, m.theme.TabActive.Render(text)+m.theme.BadgeErr.Render(alertTxt))
			} else {
				renderedTabs = append(renderedTabs, m.theme.TabInactive.Render(text)+m.theme.TabAlert.Render(alertTxt))
			}
			continue
		}
		if t.id == m.tab {
			renderedTabs = append(renderedTabs, m.theme.TabActive.Render(text))
		} else {
			renderedTabs = append(renderedTabs, m.theme.TabInactive.Render(text))
		}
	}
	left := strings.Join(renderedTabs, " ")

	poolParts := make([]string, 0, len(m.snap.Pools))
	for _, p := range m.snap.Pools {
		lbl := fmt.Sprintf("%s %d/%d", p.Name, p.Active, p.Limit)
		switch {
		case p.Limit > 0 && p.Active >= p.Limit:
			poolParts = append(poolParts, m.theme.PoolFull.Render(lbl))
		case p.Active > 0:
			poolParts = append(poolParts, m.theme.PoolBusy.Render(lbl))
		default:
			poolParts = append(poolParts, m.theme.PoolIdle.Render(lbl))
		}
	}
	poolsStr := strings.Join(poolParts, " ")
	right := poolsStr
	if m.snap.RecentNotice != "" && poolsStr != "" {
		availNotice := w - lipgloss.Width(left) - lipgloss.Width(poolsStr) - 4
		if availNotice >= 14 {
			right = m.theme.MutedStyle.Render(TruncateDisplay(m.snap.RecentNotice, availNotice)) + " " + poolsStr
		}
	} else if m.snap.RecentNotice != "" {
		availNotice := w - lipgloss.Width(left) - 2
		if availNotice >= 14 {
			right = m.theme.MutedStyle.Render(TruncateDisplay(m.snap.RecentNotice, availNotice))
		}
	}
	if lipgloss.Width(left)+2+lipgloss.Width(right) > w {
		return truncateANSIOrPlain(left, w)
	}
	return joinLeftRight(left, right, w)
}

func (m Model) renderConfigErrorBanner(w int) string {
	msg := " config error: " + TruncateDisplay(m.snap.ConfigErr, max(10, w-16))
	return m.theme.BadgeErr.Width(w).Render(msg)
}

func (m Model) renderFooter(w int) string {
	helpView := m.help.View(m.keys)
	if m.loadErrText == "" || m.help.ShowAll {
		return helpView
	}
	errMsg := m.theme.ErrStyle.Render("refresh: " + TruncateDisplay(m.loadErrText, max(12, w/3)))
	return joinLeftRight(helpView, errMsg, w)
}

func (m Model) renderFilterChip(label, value string, active bool) string {
	txt := label + ": " + value
	if active {
		return m.theme.FilterActive.Render(txt)
	}
	return m.theme.FilterChip.Render(txt)
}

func (m Model) renderTitledBox(title, rightMeta, body string, width, outerHeight int, borderCol color.Color) string {
	innerW := max(1, width-2)
	bStyle := lipgloss.NewStyle().Foreground(borderCol)
	top := buildTitledTopBorder(title, rightMeta, width, borderCol, m.theme)
	bottom := bStyle.Render("╰" + strings.Repeat("─", innerW) + "╯")

	contentLines := strings.Split(body, "\n")
	wantLines := max(1, outerHeight-2)
	if len(contentLines) > wantLines {
		contentLines = contentLines[:wantLines]
	}
	for len(contentLines) < wantLines {
		contentLines = append(contentLines, "")
	}

	var b strings.Builder
	b.WriteString(top)
	b.WriteByte('\n')
	side := bStyle.Render("│")
	for _, ln := range contentLines {
		if lipgloss.Width(ln) > innerW {
			ln = truncateANSIOrPlain(ln, innerW)
		}
		lw := lipgloss.Width(ln)
		pad := ""
		if lw < innerW {
			pad = strings.Repeat(" ", innerW-lw)
		}
		b.WriteString(side)
		b.WriteString(ln)
		b.WriteString(pad)
		b.WriteString(side)
		b.WriteByte('\n')
	}
	b.WriteString(bottom)
	return b.String()
}

func buildTitledTopBorder(title, rightMeta string, width int, borderCol color.Color, th Theme) string {
	bStyle := lipgloss.NewStyle().Foreground(borderCol)
	innerW := max(1, width-2)
	leftSeg := ""
	if title != "" {
		maxT := max(4, innerW-12)
		leftSeg = "─ " + TruncateDisplay(title, maxT) + " "
	}
	rightSeg := ""
	if rightMeta != "" {
		rightSeg = " " + rightMeta + " ─"
	}
	used := lipgloss.Width(leftSeg) + lipgloss.Width(rightSeg)
	if used > innerW {
		rightSeg = ""
		used = lipgloss.Width(leftSeg)
	}
	fill := max(0, innerW-used)
	var b strings.Builder
	b.WriteString(bStyle.Render("╭"))
	if leftSeg != "" {
		b.WriteString(bStyle.Render("─ "))
		tTxt := strings.TrimSuffix(strings.TrimPrefix(leftSeg, "─ "), " ")
		b.WriteString(th.BoldStyle.Render(tTxt))
		b.WriteString(bStyle.Render(" "))
	}
	b.WriteString(bStyle.Render(strings.Repeat("─", fill)))
	if rightSeg != "" {
		mTxt := strings.TrimSuffix(strings.TrimPrefix(rightSeg, " "), " ─")
		b.WriteString(bStyle.Render(" "))
		b.WriteString(th.MutedStyle.Render(mTxt))
		b.WriteString(bStyle.Render(" ─"))
	}
	b.WriteString(bStyle.Render("╮"))
	return b.String()
}

func (m Model) renderBarMeter(value, total, width int, style lipgloss.Style) string {
	if width <= 0 {
		return ""
	}
	filled := 0
	if total > 0 && value > 0 {
		filled = max(1, min(width, (value*width+total/2)/total))
	}
	empty := width - filled
	return style.Render(strings.Repeat("█", filled)) + m.theme.BorderStyle.Render(strings.Repeat("░", empty))
}

func joinLeftRight(left, right string, width int) string {
	lw := lipgloss.Width(left)
	rw := lipgloss.Width(right)
	gap := width - lw - rw
	if gap <= 1 {
		if rw == 0 {
			return left
		}
		return left + " " + right
	}
	return left + strings.Repeat(" ", gap) + right
}

func truncateANSIOrPlain(s string, maxW int) string {
	if lipgloss.Width(s) <= maxW {
		return s
	}
	return lipgloss.NewStyle().MaxWidth(maxW).Render(s)
}

func scrollMeta(percent float64) string {
	return strconv.Itoa(int(percent*100+0.5)) + "%"
}
