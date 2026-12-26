package tui

import (
	"fmt"
	"strings"

	"charm.land/lipgloss/v2"
)

func (m Model) renderHealthBody(w int) string {
	if !m.hasSnap {
		return m.theme.MutedStyle.Render(" Loading brain health…")
	}
	padW := max(24, w-2)
	blocks := make([]string, 0, 5)
	if m.snap.Description != "" {
		blocks = append(blocks, m.theme.MutedStyle.Render(TruncateDisplay(m.snap.Description, padW)))
	}
	blocks = append(blocks, m.renderKPISummary(padW), m.renderHealthIssuesSection(padW))
	if len(m.snap.Pools) > 0 {
		blocks = append(blocks, m.renderPoolsSection(padW))
	}
	if len(m.snap.Sources) > 0 {
		blocks = append(blocks, m.renderSourcesSection(padW))
	}
	return indentLines(strings.Join(blocks, "\n\n"), " ")
}

func (m Model) renderKPISummary(padW int) string {
	noteSub := "all built"
	noteStyle := m.theme.MutedStyle
	if len(m.snap.UnbuiltNotes) > 0 {
		noteSub = fmt.Sprintf("%d unbuilt", len(m.snap.UnbuiltNotes))
		noteStyle = m.theme.WarnStyle
	}
	idxSub := "index fresh"
	idxStyle := m.theme.MutedStyle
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
	loopStyle := m.theme.MutedStyle
	if m.snap.AttentionCount > 0 {
		loopStyle = m.theme.ErrStyle
	} else if m.snap.RunningCount > 0 {
		loopStyle = m.theme.RunStyle
	}

	items := [4]string{
		m.theme.BoldStyle.Render(FormatCommaInt(m.snap.Notes)) + " " + m.theme.TextStyle.Render("notes") + " " + noteStyle.Render("("+noteSub+")"),
		m.theme.BoldStyle.Render(FormatCommaInt(m.snap.Records)) + " " + m.theme.TextStyle.Render("records") + " " + m.theme.MutedStyle.Render(fmt.Sprintf("(%d sources)", len(m.snap.Sources))),
		m.theme.BoldStyle.Render(FormatCommaInt(len(m.snap.Loops))) + " " + m.theme.TextStyle.Render("loops") + " " + loopStyle.Render("("+strings.Join(loopParts, ", ")+")"),
		m.theme.BoldStyle.Render("#"+FormatCommaInt(m.snap.EventsSeq)) + " " + m.theme.TextStyle.Render("events") + " " + idxStyle.Render("("+idxSub+")"),
	}

	if padW >= 96 {
		oneLine := strings.Join(items[:], "   ")
		if lipgloss.Width(oneLine) <= padW {
			return oneLine
		}
	}
	if padW >= 52 {
		col0W := max(lipgloss.Width(items[0]), lipgloss.Width(items[2]))
		pad0 := strings.Repeat(" ", max(0, col0W-lipgloss.Width(items[0])))
		pad2 := strings.Repeat(" ", max(0, col0W-lipgloss.Width(items[2])))
		row1 := items[0] + pad0 + "   " + items[1]
		row2 := items[2] + pad2 + "   " + items[3]
		if lipgloss.Width(row1) <= padW && lipgloss.Width(row2) <= padW {
			return row1 + "\n" + row2
		}
	}
	lines := make([]string, len(items))
	for i, it := range items {
		lines[i] = truncateANSIOrPlain(it, padW)
	}
	return strings.Join(lines, "\n")
}

func (m Model) renderHealthIssuesSection(padW int) string {
	var lines []string
	hasAttention := false

	if m.snap.ConfigErr != "" {
		hasAttention = true
		lines = append(lines, m.theme.ErrStyle.Bold(true).Render(TruncateDisplay("✗ config: "+m.snap.ConfigErr, padW)))
	}
	for _, prob := range m.snap.Problems {
		hasAttention = true
		lines = append(lines, m.theme.ErrStyle.Render(TruncateDisplay("✗ "+prob, padW)))
	}
	for _, lp := range m.snap.Loops {
		if lp.PrimaryReason == "" {
			continue
		}
		hasAttention = true
		rsn := strings.Join(lp.Reasons, ",")
		msg := fmt.Sprintf("%s  %s  [%s]", stateLabelWithGlyph(lp.DisplayState), lp.Name, rsn)
		lines = append(lines, m.severityStyle(lp.Severity).Render(TruncateDisplay(msg, padW)))
		if lp.Error != "" {
			lines = append(lines, m.theme.MutedStyle.Render("    "+TruncateDisplay(lp.Error, max(8, padW-4))))
		}
	}
	if m.snap.IndexStale {
		hasAttention = true
		lines = append(lines, m.theme.WarnStyle.Render(TruncateDisplay("▲ search index stale · run bf build", padW)))
	}
	if len(m.snap.UnbuiltNotes) > 0 {
		hasAttention = true
		lines = append(lines, m.theme.WarnStyle.Render(TruncateDisplay(fmt.Sprintf("▲ %d unbuilt note(s) · run bf build", len(m.snap.UnbuiltNotes)), padW)))
	}
	if n := m.snap.Orphans.Total(); n > 0 {
		hasAttention = true
		lines = append(lines, m.theme.WarnStyle.Render(TruncateDisplay(fmt.Sprintf("▲ %d orphan artifact(s) · run bf state prune", n), padW)))
	}
	if len(m.snap.PausedNames) > 0 {
		lines = append(lines, m.theme.MutedStyle.Render(TruncateDisplay("❚ paused: "+strings.Join(m.snap.PausedNames, ", "), padW)))
	}

	title := "Status"
	if hasAttention {
		title = "Attention"
	}
	if len(lines) == 0 {
		lines = append(lines, m.theme.OKStyle.Render("✓ No issues detected."))
	}
	return m.theme.AccentStyle.Render(title) + "\n" + strings.Join(lines, "\n")
}

func (m Model) renderPoolsSection(padW int) string {
	nameW := 8
	for _, p := range m.snap.Pools {
		nameW = max(nameW, stringDisplayWidth(p.Name))
	}
	nameW = min(24, nameW)
	lines := make([]string, 0, len(m.snap.Pools)+1)
	lines = append(lines, m.theme.AccentStyle.Render("Pools"))
	for _, p := range m.snap.Pools {
		line := fmt.Sprintf("%s  %d/%d", padRight(TruncateDisplay(p.Name, nameW), nameW), p.Active, p.Limit)
		if p.Active > 0 {
			st := m.theme.RunStyle
			if p.Limit > 0 && p.Active >= p.Limit {
				st = m.theme.WarnStyle
			}
			line += "  " + m.renderBarMeter(p.Active, max(1, p.Limit), 8, st)
		} else {
			line = m.theme.MutedStyle.Render(line)
		}
		lines = append(lines, truncateANSIOrPlain(line, padW))
	}
	return strings.Join(lines, "\n")
}

func (m Model) renderSourcesSection(padW int) string {
	sources := m.sourceItems
	if len(sources) == 0 {
		sources = m.snap.Sources
	}
	cols := 3
	if padW < 52 {
		cols = 1
	} else if padW < 84 {
		cols = 2
	}
	maxRec := 1
	for _, sc := range sources {
		if sc.Records > maxRec {
			maxRec = sc.Records
		}
	}
	colGap := 3
	colW := max(1, (padW-(cols-1)*colGap)/cols)
	countW := max(3, len(FormatCommaInt(maxRec)))
	nameW := max(1, colW-countW-2)
	rowsCount := (len(sources) + cols - 1) / cols
	lines := make([]string, 0, rowsCount+1)
	header := m.theme.AccentStyle.Render(fmt.Sprintf("Sources (%d)", len(sources)))
	if m.healthSortKey != "records" || m.healthSortReverse {
		header += m.theme.MutedStyle.Render(fmt.Sprintf(" · sort: %s %s", m.healthSortKey, sortArrow(m.healthSortReverse)))
	}
	lines = append(lines, truncateANSIOrPlain(header, padW))
	for r := range rowsCount {
		parts := make([]string, 0, cols)
		for c := range cols {
			idx := r + c*rowsCount
			if idx >= len(sources) {
				parts = append(parts, strings.Repeat(" ", colW))
				continue
			}
			sc := sources[idx]
			name := padRight(TruncateDisplay(sc.Source, nameW), nameW)
			cnt := padLeft(FormatCommaInt(sc.Records), countW)
			parts = append(parts, name+"  "+m.theme.MutedStyle.Render(cnt))
		}
		lines = append(lines, truncateANSIOrPlain(strings.Join(parts, strings.Repeat(" ", colGap)), padW))
	}
	return strings.Join(lines, "\n")
}
