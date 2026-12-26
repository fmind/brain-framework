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
	status := "healthy"
	if !m.snap.OK {
		status = fmt.Sprintf("attn (%d)", m.snap.AttentionCount)
	}
	head := m.theme.BoldStyle.Render(title)
	if m.snap.Brain != "" {
		head += m.theme.MutedStyle.Render(" · ") + m.theme.BoldStyle.Render(m.snap.Brain)
	}
	body := strings.Join([]string{
		head,
		status + fmt.Sprintf("  notes=%d rec=%d", m.snap.Notes, m.snap.Records),
		m.theme.MutedStyle.Render(fmt.Sprintf("Resize terminal (%dx%d) · q quit", w, h)),
	}, "\n")
	return lipgloss.Place(w, h, lipgloss.Left, lipgloss.Top, body)
}

func (m Model) renderHeader(w int) string {
	mode := "bf status"
	if m.opts.WatchMode {
		mode = "bf watch"
	}
	var left string
	if m.snap.Brain != "" {
		left = " " + m.theme.AccentStyle.Render(m.snap.Brain) + "  " + m.theme.MutedStyle.Render(mode)
	} else if !m.hasSnap {
		left = " " + m.theme.AccentStyle.Render(mode) + "  " + m.theme.MutedStyle.Render("loading…")
	} else {
		left = " " + m.theme.AccentStyle.Render(mode)
	}

	right := m.renderHeaderRight()
	if right == "" {
		return truncateANSIOrPlain(left, w)
	}
	right += " "
	if lipgloss.Width(left)+2+lipgloss.Width(right) > w {
		return truncateANSIOrPlain(left, w)
	}
	return joinLeftRight(left, right, w)
}

func (m Model) renderHeaderRight() string {
	parts := make([]string, 0, 4)
	if m.hasSnap {
		parts = append(parts, m.renderHeaderStatus())
		if m.snap.RunningCount > 0 {
			parts = append(parts, m.theme.RunStyle.Render(fmt.Sprintf("%s %d running", m.spinner.View(), m.snap.RunningCount)))
		}
		if conn := m.renderAbnormalConnectivity(); conn != "" {
			parts = append(parts, conn)
		}
	}
	if m.paused {
		parts = append(parts, m.theme.WarnStyle.Bold(true).Render("PAUSED"))
	} else {
		parts = append(parts, m.theme.MutedStyle.Render(fmt.Sprintf("%gs", m.currentInterval().Seconds())))
	}
	return strings.Join(parts, m.theme.MutedStyle.Render(" · "))
}

func (m Model) renderHeaderStatus() string {
	if m.snap.OK {
		return m.theme.OKStyle.Render("✓ healthy")
	}
	label := "▲ attention"
	if n := m.attentionBadgeCount(); n > 0 {
		label = fmt.Sprintf("▲ %d attention", n)
	}
	return m.theme.ErrStyle.Bold(true).Render(label)
}

func (m Model) attentionBadgeCount() int {
	if m.snap.AttentionCount > 0 {
		return m.snap.AttentionCount
	}
	return len(m.snap.Problems)
}

func (m Model) renderAbnormalConnectivity() string {
	if m.opts.WatchMode && !m.snap.Online {
		return m.theme.ErrStyle.Render("○ offline")
	}
	if !m.opts.WatchMode && !m.snap.WatchRunning {
		return m.theme.MutedStyle.Render("watch off")
	}
	return ""
}

func (m Model) renderTabBar(w int) string {
	tabs := []struct {
		id    TabID
		label string
	}{
		{TabLoops, tabLabel("1 Loops", len(m.snap.Loops))},
		{TabEvents, tabLabel("2 Events", len(m.snap.EventItems))},
		{TabLogs, tabLabel("3 Logs", len(m.snap.LogItems))},
		{TabHealth, "4 Health"},
	}
	renderedTabs := make([]string, 0, len(tabs))
	for _, t := range tabs {
		if t.id == m.tab {
			renderedTabs = append(renderedTabs, m.theme.TabActive.Render(t.label))
		} else {
			renderedTabs = append(renderedTabs, m.theme.TabInactive.Render(t.label))
		}
	}
	left := " " + strings.Join(renderedTabs, "   ")
	right := m.formatTabBarRight(w, lipgloss.Width(left))
	if right == "" {
		return truncateANSIOrPlain(left, w)
	}
	right += " "
	if lipgloss.Width(left)+2+lipgloss.Width(right) > w {
		return truncateANSIOrPlain(left, w)
	}
	return joinLeftRight(left, right, w)
}

func (m Model) formatTabBarRight(w, leftW int) string {
	poolParts := make([]string, 0, len(m.snap.Pools))
	for _, p := range m.snap.Pools {
		if p.Active <= 0 {
			continue
		}
		lbl := fmt.Sprintf("%s %d/%d", p.Name, p.Active, p.Limit)
		if p.Limit > 0 && p.Active >= p.Limit {
			poolParts = append(poolParts, m.theme.WarnStyle.Bold(true).Render(lbl))
		} else {
			poolParts = append(poolParts, m.theme.RunStyle.Render(lbl))
		}
	}
	poolsStr := strings.Join(poolParts, "  ")
	if m.snap.RecentNotice == "" {
		return poolsStr
	}
	reserve := 3
	if poolsStr != "" {
		reserve = lipgloss.Width(poolsStr) + 5
	}
	availNotice := w - leftW - reserve
	if availNotice < 16 {
		return poolsStr
	}
	notice := m.theme.MutedStyle.Render(TruncateDisplay(m.snap.RecentNotice, availNotice))
	if poolsStr == "" {
		return notice
	}
	return notice + "  " + poolsStr
}

func tabLabel(prefix string, count int) string {
	if count > 0 {
		return fmt.Sprintf("%s %d", prefix, count)
	}
	return prefix
}

func (m Model) renderConfigErrorBanner(w int) string {
	msg := " config error: " + TruncateDisplay(m.snap.ConfigErr, max(10, w-16))
	return m.theme.BadgeErr.Width(w).Render(msg)
}

func (m Model) renderFooter(w int) string {
	helpLines := strings.Split(m.help.View(m.keys), "\n")
	for i, ln := range helpLines {
		helpLines[i] = truncateANSIOrPlain(" "+ln, w)
	}
	if m.loadErrText == "" || m.help.ShowAll {
		return strings.Join(helpLines, "\n")
	}
	left := helpLines[0]
	errMsg := m.theme.ErrStyle.Render("refresh: "+TruncateDisplay(m.loadErrText, max(12, w/3))) + " "
	if lipgloss.Width(left)+2+lipgloss.Width(errMsg) > w {
		availLeft := max(0, w-lipgloss.Width(errMsg)-2)
		left = truncateANSIOrPlain(left, availLeft)
	}
	return joinLeftRight(left, errMsg, w)
}

func (m Model) renderFilterChip(label, value string) string {
	return m.theme.AccentStyle.Render(label + ": " + value)
}

func (m Model) renderDetailSection(title, rightMeta, body string, width, outerHeight int, ruleCol color.Color) string {
	top := buildSectionRule(title, rightMeta, width, ruleCol, m.theme)
	if outerHeight <= 1 {
		return top
	}
	wantLines := outerHeight - 1
	contentLines := strings.Split(body, "\n")
	if len(contentLines) > wantLines {
		contentLines = contentLines[:wantLines]
	}
	for len(contentLines) < wantLines {
		contentLines = append(contentLines, "")
	}
	var b strings.Builder
	b.WriteString(top)
	for _, ln := range contentLines {
		b.WriteByte('\n')
		b.WriteString(truncateANSIOrPlain(ln, width))
	}
	return b.String()
}

func (m Model) renderSplitDetailPane(title, rightMeta, body string, width, outerHeight int, titleCol color.Color) string {
	innerW := max(1, width-1)
	titleStyle := m.theme.BoldStyle
	if titleCol != m.theme.Border {
		titleStyle = lipgloss.NewStyle().Bold(true).Foreground(titleCol)
	}
	header := titleStyle.Render(TruncateDisplay(title, max(4, innerW)))
	if rightMeta != "" {
		meta := m.theme.MutedStyle.Render(rightMeta)
		if lipgloss.Width(header)+2+lipgloss.Width(meta) <= innerW {
			header = joinLeftRight(header, meta, innerW)
		} else {
			header = truncateANSIOrPlain(header, innerW)
		}
	}
	if outerHeight <= 1 {
		return header
	}
	wantLines := outerHeight - 1
	contentLines := strings.Split(body, "\n")
	if len(contentLines) > wantLines {
		contentLines = contentLines[:wantLines]
	}
	for len(contentLines) < wantLines {
		contentLines = append(contentLines, "")
	}
	var b strings.Builder
	b.WriteString(header)
	for _, ln := range contentLines {
		b.WriteByte('\n')
		b.WriteString(truncateANSIOrPlain(ln, innerW))
	}
	return b.String()
}

func buildSectionRule(title, rightMeta string, width int, ruleCol color.Color, th Theme) string {
	bStyle := lipgloss.NewStyle().Foreground(ruleCol)
	leftSeg := ""
	tTxt := ""
	if title != "" {
		tTxt = TruncateDisplay(title, max(4, width-12))
		leftSeg = "─ " + tTxt + " "
	}
	rightSeg := ""
	if rightMeta != "" {
		rightSeg = " " + rightMeta + " ─"
	}
	used := lipgloss.Width(leftSeg) + lipgloss.Width(rightSeg)
	if used > width {
		rightSeg = ""
		used = lipgloss.Width(leftSeg)
	}
	fill := max(0, width-used)
	var b strings.Builder
	if leftSeg != "" {
		b.WriteString(bStyle.Render("─ "))
		b.WriteString(th.BoldStyle.Render(tTxt))
		b.WriteString(bStyle.Render(" "))
	}
	b.WriteString(bStyle.Render(strings.Repeat("─", fill)))
	if rightSeg != "" {
		b.WriteString(bStyle.Render(" "))
		b.WriteString(th.MutedStyle.Render(rightMeta))
		b.WriteString(bStyle.Render(" ─"))
	}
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
