package tui

import (
	"fmt"
	"image/color"
	"slices"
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
	innerW := max(1, totalW-4)
	colGap := 3
	colW := max(1, (innerW-(cols-1)*colGap)/cols)
	barW := 6
	countW := max(3, len(FormatCommaInt(maxRec)))
	nameW := max(1, colW-barW-countW-3)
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
