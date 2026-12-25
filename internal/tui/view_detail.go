package tui

import (
	"fmt"
	"image/color"
	"slices"
	"strings"

	"charm.land/lipgloss/v2"
)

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
	return m.colorizeJSON(ev.Pretty(), max(16, innerW-2))
}

func (m Model) renderLogDetailBody(innerW int) string {
	lg := m.selectedLog()
	if lg == nil {
		return m.theme.MutedStyle.Render("Select a log row to inspect its redacted JSON entry.")
	}
	return m.colorizeJSON(lg.Pretty(), max(16, innerW-2))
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

func indentLines(s, prefix string) string {
	lines := strings.Split(s, "\n")
	for i, ln := range lines {
		if ln != "" {
			lines[i] = prefix + ln
		}
	}
	return strings.Join(lines, "\n")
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
