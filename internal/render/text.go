package render

import (
	"fmt"
	"slices"
	"strconv"
	"strings"

	"github.com/fmind/brain-framework/v45/internal/config"
	"github.com/fmind/brain-framework/v45/internal/eval"
	"github.com/fmind/brain-framework/v45/internal/health"
	"github.com/fmind/brain-framework/v45/internal/model"
	"github.com/fmind/brain-framework/v45/internal/records"
	"github.com/fmind/brain-framework/v45/internal/retrieve"
	"github.com/fmind/brain-framework/v45/internal/runtime"
	"github.com/fmind/brain-framework/v45/internal/state"
)

// FormatBuild renders bf build summary text.
func FormatBuild(res records.BuildResult, p ColorProfile) string {
	var b strings.Builder
	status := Colorize(p, "32", "ok")
	if !res.OK {
		status = Colorize(p, "31", "failed")
	}
	fmt.Fprintf(&b, "build %s: built=%d reused=%d removed=%d total=%d\n", status, res.Built, res.Reused, res.Removed, res.Total)
	for _, prob := range res.Problems {
		fmt.Fprintf(&b, "  error: %s\n", SanitizeLine(prob))
	}
	if res.IndexWarning != "" {
		fmt.Fprintf(&b, "  warning: %s\n", SanitizeLine(res.IndexWarning))
	}
	return b.String()
}

// FormatIngest renders bf ingest summary text.
func FormatIngest(res records.IngestResult, p ColorProfile) string {
	tag := Colorize(p, "32", "ok")
	if res.DryRun {
		tag = Colorize(p, "33", "dry-run")
	}
	var b strings.Builder
	fmt.Fprintf(&b, "ingest %s (%s/%s): added=%d updated=%d unchanged=%d removed=%d forgotten=%d total=%d\n",
		tag, SanitizeLine(res.Source), SanitizeLine(res.Mode),
		res.Added, res.Updated, res.Unchanged, res.Removed, res.Forgotten, res.Total)
	if res.IndexWarning != "" {
		fmt.Fprintf(&b, "  warning: %s\n", SanitizeLine(res.IndexWarning))
	}
	return b.String()
}

// FormatQuery renders bf query results as a display-width-aware table with optional snippets.
func FormatQuery(res retrieve.QueryResult, p ColorProfile) string {
	var b strings.Builder
	fmt.Fprintf(&b, "brain=%s engine=%s count=%d/%d", SanitizeLine(res.Brain), SanitizeLine(res.Engine), res.Count, res.Total)
	if res.Truncated {
		b.WriteString(" truncated")
	}
	if len(res.UnbuiltNotes) > 0 {
		fmt.Fprintf(&b, " unbuilt=%d", len(res.UnbuiltNotes))
	}
	b.WriteByte('\n')
	if res.IndexWarning != "" {
		fmt.Fprintf(&b, "warning: %s\n", SanitizeLine(res.IndexWarning))
	}
	if len(res.Items) == 0 {
		b.WriteString("(no matches)\n")
		return b.String()
	}
	rows := make([][]string, len(res.Items))
	hasSnippets := false
	for i, it := range res.Items {
		ref := it.Ref
		if it.Anchor != "" {
			ref += "#" + it.Anchor
		}
		score := ""
		if it.Score > 0 {
			score = strconv.FormatFloat(it.Score, 'f', 2, 64)
		}
		if it.Snippet != "" {
			hasSnippets = true
		}
		rows[i] = []string{ref, it.Kind, it.Title, score}
	}
	table := FormatTableStyled([]string{"REF", "KIND", "TITLE", "SCORE"}, rows, func(_, col int, s string) string {
		if col == 0 {
			return Colorize(p, "36", s)
		}
		return s
	})
	if !hasSnippets {
		b.WriteString(table)
		return b.String()
	}
	lines := strings.Split(strings.TrimSuffix(table, "\n"), "\n")
	if len(lines) > 0 {
		b.WriteString(lines[0])
		b.WriteByte('\n')
	}
	for i, it := range res.Items {
		if i+1 < len(lines) {
			b.WriteString(lines[i+1])
			b.WriteByte('\n')
		}
		if it.Snippet != "" {
			fmt.Fprintf(&b, "  %s\n", SanitizeLine(it.Snippet))
		}
	}
	return b.String()
}

// FormatReview renders bf review stale notes and due tasks.
func FormatReview(res retrieve.ReviewResult, p ColorProfile) string {
	var b strings.Builder
	fmt.Fprintf(&b, "review brain=%s stale=%d open_tasks=%d", SanitizeLine(res.Brain), res.StaleCount, res.TotalTasksOpen)
	if res.Truncated {
		b.WriteString(" truncated")
	}
	b.WriteByte('\n')
	if len(res.Stale) > 0 {
		rows := make([][]string, len(res.Stale))
		for i, s := range res.Stale {
			newer := strconv.Itoa(s.NewerCount)
			if len(s.Newer) > 0 {
				newer += " (" + strings.Join(s.Newer, ",")
				if s.NewerTruncated {
					newer += ",..."
				}
				newer += ")"
			}
			rows[i] = []string{s.Ref, s.Status, strings.Join(s.Reasons, ","), newer}
		}
		b.WriteString(FormatTableStyled([]string{"REF", "STATUS", "REASONS", "NEWER"}, rows, func(_, col int, s string) string {
			if col == 0 {
				return Colorize(p, "33", s)
			}
			return s
		}))
	}
	if len(res.DueTasks) > 0 {
		b.WriteString("\nDUE TASKS\n")
		rows := make([][]string, len(res.DueTasks))
		for i, t := range res.DueTasks {
			due := t.Due
			if t.Overdue {
				due += "!"
			}
			rows[i] = []string{due, t.Ref, t.Text}
		}
		b.WriteString(FormatTableStyled([]string{"DUE", "REF", "TASK"}, rows, func(row, col int, s string) string {
			if col == 0 && res.DueTasks[row].Overdue {
				return Colorize(p, "31", s)
			}
			return s
		}))
	}
	return b.String()
}

// FormatCheck renders bf check structured errors, warnings, advisories, and hints.
func FormatCheck(res health.CheckResult, p ColorProfile) string {
	var b strings.Builder
	tag := Colorize(p, "32", "ok")
	if !res.OK {
		tag = Colorize(p, "31", "failed")
	}
	fmt.Fprintf(&b, "check %s: notes=%d records=%d errors=%d warnings=%d",
		tag, res.Notes, res.Records, res.ErrorCount, res.WarningCount)
	if res.AdvisoryCount > 0 {
		fmt.Fprintf(&b, " advisories=%d", res.AdvisoryCount)
	}
	b.WriteByte('\n')
	writeCheckIssues(&b, "error", res.Errors)
	writeCheckIssues(&b, "warn", res.Warnings)
	writeCheckIssues(&b, "advisory", res.Advisories)
	return b.String()
}

// FormatEval renders bf eval summary and per-case outcomes.
func FormatEval(res eval.Result, verbose bool, p ColorProfile) string {
	var b strings.Builder
	tag := Colorize(p, "32", "ok")
	if !res.OK {
		tag = Colorize(p, "31", "failed")
	}
	fmt.Fprintf(&b, "eval %s: passed=%d failed=%d skipped=%d total=%d mrr=%.4f file=%s\n",
		tag, res.Passed, res.Failed, res.Skipped, res.Total, res.MRR, SanitizeLine(res.File))
	for _, c := range res.Cases {
		if c.OK && !verbose {
			continue
		}
		label := "PASS"
		color := "32"
		switch {
		case c.Skipped:
			label = "SKIP"
			color = "33"
		case !c.OK:
			label = "FAIL"
			color = "31"
		}
		detail := ""
		if c.Skipped && c.SkipReason != "" {
			detail = " (" + SanitizeLine(c.SkipReason) + ")"
		} else if !c.OK && c.Reason != "" {
			detail = " (" + SanitizeLine(c.Reason) + ")"
		}
		fmt.Fprintf(&b, "  [%s] %s%s\n", Colorize(p, color, label), SanitizeLine(c.Name), detail)
	}
	if res.Baseline != nil {
		writeEvalBaseline(&b, res.Baseline, p)
	}
	return b.String()
}

func writeEvalBaseline(b *strings.Builder, bl *eval.BaselineDiff, p ColorProfile) {
	if !bl.Exists {
		if bl.Updated {
			fmt.Fprintf(b, "  baseline created: %s\n", SanitizeLine(bl.Path))
		} else {
			fmt.Fprintf(b, "  baseline missing: %s\n", SanitizeLine(bl.Path))
		}
		return
	}
	for _, name := range bl.Regressions {
		fmt.Fprintf(b, "  %s %s\n", Colorize(p, "31", "regression:"), SanitizeLine(name))
	}
	for _, rd := range bl.RankDrops {
		fmt.Fprintf(b, "  %s %s (%s: #%d -> #%d)\n", Colorize(p, "33", "rank drop:"), SanitizeLine(rd.Name), SanitizeLine(rd.Ref), rd.Previous, rd.Current)
	}
	if bl.MRRDropped {
		fmt.Fprintf(b, "  %s %.4f -> %.4f (delta %.4f, %d common)\n", Colorize(p, "33", "mrr dropped:"), bl.PreviousMRR, bl.PreviousMRR+bl.MRRDelta, bl.MRRDelta, bl.CommonCases)
	}
	if bl.Updated {
		fmt.Fprintf(b, "  baseline updated: %s\n", SanitizeLine(bl.Path))
	}
}

func writeCheckIssues(b *strings.Builder, label string, issues []health.CheckIssue) {
	for _, iss := range issues {
		prefix := label
		if iss.Kind != "" {
			prefix += "[" + SanitizeLine(iss.Kind) + "]"
		}
		if iss.Ref != "" {
			fmt.Fprintf(b, "  %s %s: %s\n", prefix, SanitizeLine(iss.Ref), SanitizeLine(iss.Message))
		} else {
			fmt.Fprintf(b, "  %s: %s\n", prefix, SanitizeLine(iss.Message))
		}
		if iss.Hint != "" {
			fmt.Fprintf(b, "    hint: %s\n", SanitizeLine(iss.Hint))
		}
	}
}

// FormatStatus renders bf status summary, health indicator, sources, and loop table.
func FormatStatus(res health.StatusResult, p ColorProfile) string {
	var b strings.Builder
	hasIssues := !res.OK || len(res.Attention) > 0 || len(res.UnbuiltNotes) > 0 || res.IndexStale || len(res.Problems) > 0 || res.Orphans.Total() > 0
	tag := Colorize(p, "32", "ok")
	if hasIssues {
		tag = Colorize(p, "31", "attention")
	}
	fmt.Fprintf(&b, "%s %s: notes=%d records=%d sources=%d events=%d inside_brain=%v watch_running=%v\n",
		SanitizeLine(res.Brain), tag, res.Notes, res.Records, len(res.Sources), res.EventsSeq, res.InsideBrain, res.WatchRunning)
	if len(res.Sources) > 0 {
		parts := make([]string, len(res.Sources))
		for i, sc := range res.Sources {
			parts[i] = fmt.Sprintf("%s=%d", SanitizeLine(sc.Source), sc.Records)
		}
		fmt.Fprintf(&b, "  sources: %s\n", strings.Join(parts, " "))
	}
	if len(res.UnbuiltNotes) > 0 {
		fmt.Fprintf(&b, "  unbuilt notes: %d\n", len(res.UnbuiltNotes))
	}
	if res.IndexStale {
		b.WriteString("  search index: stale (run bf build)\n")
	}
	if res.Orphans.Total() > 0 {
		fmt.Fprintf(&b, "  orphans: %d\n", res.Orphans.Total())
	}
	for _, prob := range res.Problems {
		fmt.Fprintf(&b, "  problem: %s\n", SanitizeLine(prob))
	}
	loopRows := res.Loops
	if len(loopRows) == 0 {
		loopRows = res.Attention
	}
	if len(loopRows) > 0 {
		rows := make([][]string, len(loopRows))
		for i, lp := range loopRows {
			st := lp.Status
			if lp.Paused {
				st = "paused"
			}
			rows[i] = []string{lp.Name, lp.Mode, st, strings.Join(lp.Reasons, ","), lp.Trigger, lp.Error}
		}
		b.WriteString(FormatTableStyled([]string{"LOOP", "MODE", "STATUS", "REASONS", "TRIGGER", "ERROR"}, rows, func(row, col int, s string) string {
			if col == 2 && !loopRows[row].Paused && len(loopRows[row].Reasons) > 0 {
				return Colorize(p, "31", s)
			}
			return s
		}))
	}
	return b.String()
}

// FormatRun renders bf run summary table.
func FormatRun(res runtime.RunResult, p ColorProfile) string {
	var b strings.Builder
	tag := Colorize(p, "32", "ok")
	if !res.OK {
		tag = Colorize(p, "31", "failed")
	} else if res.DryRun {
		tag = Colorize(p, "33", "dry-run")
	}
	fmt.Fprintf(&b, "run %s: ran=%d skipped=%d failed=%d\n", tag, res.Ran, res.Skipped, res.Failed)
	rows := make([][]string, len(res.Results))
	for i, r := range res.Results {
		rows[i] = []string{r.Loop, r.Status, strconv.Itoa(r.ExitCode), strconv.Itoa(r.DurationMs) + "ms", r.Error}
	}
	b.WriteString(FormatTable([]string{"LOOP", "STATUS", "EXIT", "DUR", "ERROR"}, rows))
	return b.String()
}

// FormatEvents renders bf events list with compact data payloads and truncation marker.
func FormatEvents(res state.ListEventsResult) string {
	if len(res.Items) == 0 {
		return "(no events)\n"
	}
	rows := make([][]string, len(res.Items))
	for i, ev := range res.Items {
		dataStr := ""
		if len(ev.Data) > 0 {
			if enc, err := model.EncodeJSON(ev.Data); err == nil {
				dataStr = truncateRunesLine(SanitizeLine(string(enc)), 96)
			}
		}
		rows[i] = []string{strconv.Itoa(ev.Seq), ev.Time, ev.Kind, ev.Source, dataStr}
	}
	out := FormatTable([]string{"SEQ", "TIME", "KIND", "SOURCE", "DATA"}, rows)
	if res.Truncated {
		out += fmt.Sprintf("(truncated: showing %d; pass --all or --limit)\n", res.Count)
	}
	return out
}

// FormatLogs renders bf logs list with run ID, exit code, duration, and truncation marker.
func FormatLogs(res state.LogsResult) string {
	if len(res.Items) == 0 {
		return "(no logs)\n"
	}
	rows := make([][]string, len(res.Items))
	for i, it := range res.Items {
		exitStr := formatOptionalInt(it.ExitCode, "")
		durStr := formatOptionalInt(it.DurationMs, "ms")
		msg := it.Message
		if it.DeadLettered {
			msg += formatDeadLetterSuffix(it)
		}
		rows[i] = []string{
			it.EffectiveTime(),
			it.Loop,
			it.EffectiveRunID(),
			it.Severity,
			exitStr,
			durStr,
			msg,
			it.Error,
		}
	}
	out := FormatTable([]string{"TIME", "LOOP", "RUN", "SEV", "EXIT", "DUR", "MESSAGE", "ERROR"}, rows)
	if res.Truncated {
		out += fmt.Sprintf("(truncated: showing %d; pass --all or --limit)\n", res.Count)
	}
	return out
}

func formatDeadLetterSuffix(it state.LogEntry) string {
	var b strings.Builder
	b.WriteString(" dead_lettered")
	if it.DeadLetterCount != nil {
		fmt.Fprintf(&b, "=%d", *it.DeadLetterCount)
	}
	if len(it.EventSeqs) > 0 {
		parts := make([]string, len(it.EventSeqs))
		for i, n := range it.EventSeqs {
			parts[i] = strconv.Itoa(n)
		}
		b.WriteString(" seqs=")
		b.WriteString(strings.Join(parts, ","))
		if it.EventSeqsTruncated {
			b.WriteString(",+...")
		}
	}
	return b.String()
}

func formatOptionalInt(v *int, suffix string) string {
	if v == nil {
		return ""
	}
	return strconv.Itoa(*v) + suffix
}

func truncateRunesLine(s string, maxLen int) string {
	r := []rune(s)
	if len(r) <= maxLen {
		return s
	}
	return string(r[:maxLen-3]) + "..."
}

// FormatExportView renders bf export output.
func FormatExportView(res records.ExportViewResult) string {
	mode := "exported"
	if res.DryRun {
		mode = "dry-run"
	} else if res.Reused {
		mode = "reused"
	}
	return fmt.Sprintf("view %s %s -> %s: notes=%d sources=%d\n",
		SanitizeLine(res.View), mode, SanitizeLine(res.Dest), res.Notes, res.Sources)
}

// FormatStateShow renders resolved loop configuration alongside persisted runtime state.
func FormatStateShow(spec config.LoopSpec, st *state.LoopState) string {
	var b strings.Builder
	fmt.Fprintf(&b, "loop: %s\n", SanitizeLine(spec.Name))
	fmt.Fprintf(&b, "config: mode=%s enabled=%v group=%s pool=%s timeout=%s require_network=%v home=%s\n",
		SanitizeLine(spec.Mode), spec.Enabled, emptyDash(spec.Group), emptyDash(spec.Pool),
		spec.Timeout, spec.RequireNetwork, SanitizeLine(spec.Home))
	if spec.View != "" {
		fmt.Fprintf(&b, "view: %s\n", SanitizeLine(spec.View))
	}
	if len(spec.Run) > 0 {
		fmt.Fprintf(&b, "run: %s\n", SanitizeLine(strings.Join(spec.Run, " ")))
	}
	if spec.Emit != "" {
		fmt.Fprintf(&b, "emit: %s\n", SanitizeLine(spec.Emit))
	}
	if spec.Ingest != nil {
		fmt.Fprintf(&b, "ingest: mode=%s search=%s", SanitizeLine(spec.Ingest.Mode), SanitizeLine(spec.Ingest.Search))
		if spec.Ingest.Schema != "" {
			fmt.Fprintf(&b, " schema=%s", SanitizeLine(spec.Ingest.Schema))
		}
		b.WriteByte('\n')
	}
	if len(spec.Schedules) > 0 {
		parts := make([]string, len(spec.Schedules))
		for i, sc := range spec.Schedules {
			parts[i] = SanitizeLine(sc.Raw)
		}
		fmt.Fprintf(&b, "schedules: %s\n", strings.Join(parts, ", "))
	}
	if len(spec.Events) > 0 {
		parts := make([]string, len(spec.Events))
		for i, ev := range spec.Events {
			parts[i] = SanitizeLine(ev.Source + ":" + ev.Kind)
		}
		fmt.Fprintf(&b, "events: %s\n", strings.Join(parts, ", "))
	}
	if st == nil {
		return b.String()
	}
	fmt.Fprintf(&b, "state: status=%s paused=%v runs=%d skips=%d failures=%d consecutive=%d event_seq=%d\n",
		SanitizeLine(st.Status), st.Paused, st.Runs, st.Skips, st.Failures, st.ConsecutiveFailures, st.EventSeq)
	if st.PausedUntil != "" {
		fmt.Fprintf(&b, "paused_until: %s\n", SanitizeLine(st.PausedUntil))
	}
	if st.LastStart != "" || st.LastEnd != "" || st.LastSuccess != "" {
		fmt.Fprintf(&b, "timing: last_start=%s last_end=%s last_success=%s\n",
			emptyDash(st.LastStart), emptyDash(st.LastEnd), emptyDash(st.LastSuccess))
	}
	if st.Error != "" {
		fmt.Fprintf(&b, "error: %s\n", SanitizeLine(st.Error))
	}
	return b.String()
}

func emptyDash(s string) string {
	if s == "" {
		return "-"
	}
	return SanitizeLine(s)
}

// FormatDoctor renders bf doctor unified health audit output.
func FormatDoctor(res health.DoctorResult, p ColorProfile) string {
	var b strings.Builder
	status := Colorize(p, "32", "ok")
	if !res.OK {
		status = Colorize(p, "31", "failed")
	}
	fmt.Fprintf(&b, "doctor %s: brain=%s errors=%d warnings=%d watch_running=%v\n",
		status, SanitizeLine(res.Brain), res.ErrorCount, res.WarningCount, res.WatchRunning)
	for _, f := range res.Findings {
		label := f.Severity
		if f.Severity == "error" {
			label = Colorize(p, "31", label)
		} else {
			label = Colorize(p, "33", label)
		}
		if f.Ref != "" {
			fmt.Fprintf(&b, "  %s [%s] %s: %s\n", label, SanitizeLine(f.Category), SanitizeLine(f.Ref), SanitizeLine(f.Message))
		} else {
			fmt.Fprintf(&b, "  %s [%s] %s\n", label, SanitizeLine(f.Category), SanitizeLine(f.Message))
		}
		if f.Hint != "" {
			fmt.Fprintf(&b, "    hint: %s\n", SanitizeLine(f.Hint))
		}
	}
	return b.String()
}

// FormatTrackSeen renders bf track seen output in plain text.
func FormatTrackSeen(res state.SeenResult) string {
	switch res.Mode {
	case "check":
		return fmt.Sprintf("seen %s: found=%v count=%d\n", SanitizeLine(res.Loop), res.Found, res.Count)
	case "add":
		label := "seen"
		if res.DryRun {
			label = "would record seen"
		}
		return fmt.Sprintf("%s %s: added=%d count=%d\n", label, SanitizeLine(res.Loop), res.Added, res.Count)
	default:
		if len(res.Entries) == 0 {
			return fmt.Sprintf("(no seen entries for %s)\n", SanitizeLine(res.Loop))
		}
		keys := make([]string, 0, len(res.Entries))
		for k := range res.Entries {
			keys = append(keys, k)
		}
		slices.Sort(keys)
		rows := make([][]string, len(keys))
		for i, k := range keys {
			ent := res.Entries[k]
			rows[i] = []string{SanitizeLine(k), emptyDash(ent.Hash), emptyDash(ent.SeenAt)}
		}
		return FormatTable([]string{"REF", "HASH", "SEEN_AT"}, rows)
	}
}

// FormatTrackDecide renders bf track decide output in plain text.
func FormatTrackDecide(res state.DecideResult) string {
	switch res.Mode {
	case "check":
		return fmt.Sprintf("decide %s: suppressed=%v count=%d\n", SanitizeLine(res.Loop), res.Suppressed, res.Count)
	case "set":
		label := "decide"
		if res.DryRun {
			label = "would update decide"
		}
		return fmt.Sprintf("%s %s: count=%d\n", label, SanitizeLine(res.Loop), res.Count)
	default:
		if len(res.Entries) == 0 {
			return fmt.Sprintf("(no decisions for %s)\n", SanitizeLine(res.Loop))
		}
		keys := make([]string, 0, len(res.Entries))
		for k := range res.Entries {
			keys = append(keys, k)
		}
		slices.Sort(keys)
		rows := make([][]string, len(keys))
		for i, k := range keys {
			ent := res.Entries[k]
			rows[i] = []string{
				SanitizeLine(k),
				SanitizeLine(ent.Action),
				emptyDash(ent.Ref),
				emptyDash(ent.Until),
				emptyDash(ent.Reason),
				emptyDash(ent.UpdatedAt),
			}
		}
		return FormatTable([]string{"KEY", "ACTION", "REF", "UNTIL", "REASON", "UPDATED_AT"}, rows)
	}
}

// FormatTrackCooldown renders bf track cooldown output in plain text.
func FormatTrackCooldown(res state.CooldownResult) string {
	switch res.Mode {
	case "check":
		return fmt.Sprintf("cooldown %s: active=%v count=%d\n", SanitizeLine(res.Loop), res.Active, res.Count)
	case "set":
		label := "cooldown"
		if res.DryRun {
			label = "would set cooldown"
		}
		return fmt.Sprintf("%s %s: count=%d\n", label, SanitizeLine(res.Loop), res.Count)
	default:
		if len(res.Entries) == 0 {
			return fmt.Sprintf("(no cooldown entries for %s)\n", SanitizeLine(res.Loop))
		}
		keys := make([]string, 0, len(res.Entries))
		for k := range res.Entries {
			keys = append(keys, k)
		}
		slices.Sort(keys)
		rows := make([][]string, len(keys))
		for i, k := range keys {
			rows[i] = []string{SanitizeLine(k), SanitizeLine(res.Entries[k])}
		}
		return FormatTable([]string{"KEY", "LAST_SET"}, rows)
	}
}
