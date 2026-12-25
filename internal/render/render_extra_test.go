package render_test

import (
	"bytes"
	"strings"
	"testing"
	"time"

	"github.com/fmind/brain-framework/v41/internal/config"
	"github.com/fmind/brain-framework/v41/internal/markdown"
	"github.com/fmind/brain-framework/v41/internal/records"
	"github.com/fmind/brain-framework/v41/internal/render"
	"github.com/fmind/brain-framework/v41/internal/retrieve"
	"github.com/fmind/brain-framework/v41/internal/runtime"
	"github.com/fmind/brain-framework/v41/internal/state"
)

func TestAllFormattersAndWatchStream(t *testing.T) {
	p := render.ColorNone
	pColor := render.ColorANSI

	if got := render.FormatBuild(records.BuildResult{OK: false, Built: 1, Problems: []string{"bad"}, IndexWarning: "warn"}, pColor); !strings.Contains(got, "failed") || !strings.Contains(got, "warn") {
		t.Fatalf("FormatBuild: %q", got)
	}
	if got := render.FormatIngest(records.IngestResult{Source: "items", Mode: "upsert", DryRun: true, Added: 2, IndexWarning: "iw"}, p); !strings.Contains(got, "dry-run") || !strings.Contains(got, "iw") {
		t.Fatalf("FormatIngest: %q", got)
	}
	qOut := render.FormatQuery(retrieve.QueryResult{
		Brain: "b", Engine: "fts5", Count: 1, Total: 2, Truncated: true, UnbuiltNotes: []string{"u.md"}, IndexWarning: "w",
		Items: []retrieve.QueryItem{{Ref: "concepts/a.md", Anchor: "s", Kind: "note", Title: "A", Score: 1.5, Snippet: "matched snippet"}},
	}, p)
	if !strings.Contains(qOut, "concepts/a.md#s") || !strings.Contains(qOut, "1.50") || !strings.Contains(qOut, "truncated") || !strings.Contains(qOut, "unbuilt=1") || !strings.Contains(qOut, "matched snippet") {
		t.Fatalf("FormatQuery: %q", qOut)
	}
	if got := render.FormatQuery(retrieve.QueryResult{Brain: "b", Engine: "scan"}, p); !strings.Contains(got, "no matches") {
		t.Fatalf("FormatQuery empty: %q", got)
	}

	if got := render.FormatRead(retrieve.ReadEnvelope{Ref: "x", Text: "rawbody"}, true); got != "rawbody" {
		t.Fatalf("FormatRead raw: %q", got)
	}
	if got := render.FormatRead(retrieve.ReadEnvelope{Kind: "meta", Ref: "a.md", Bytes: 10, Meta: map[string]any{"type": "concept"}}, false); !strings.Contains(got, "concept") {
		t.Fatalf("FormatRead meta: %q", got)
	}
	if got := render.FormatRead(retrieve.ReadEnvelope{Kind: "outline", Headings: []retrieve.OutlineHeading{{Level: 2, ID: "s", Title: "Sec", Lines: 3, Bytes: 40}}}, false); !strings.Contains(got, "Sec") {
		t.Fatalf("FormatRead outline: %q", got)
	}
	if got := render.FormatRead(retrieve.ReadEnvelope{Kind: "links", Links: []markdown.ResolvedLink{{ID: 1, Kind: "record", Ref: "i:1", Label: "Bug"}}}, false); !strings.Contains(got, "i:1") {
		t.Fatalf("FormatRead links: %q", got)
	}
	if got := render.FormatRead(retrieve.ReadEnvelope{
		Kind: "section", Ref: "a.md", Anchor: "s", Text: "body", Truncated: true,
		Subheadings: []markdown.SubheadingMetric{{ID: "sub", Title: "Sub", Lines: 4, Bytes: 50}},
	}, false); !strings.Contains(got, "a.md#s") || !strings.Contains(got, "[truncated]") || !strings.Contains(got, "#sub Sub") {
		t.Fatalf("FormatRead section: %q", got)
	}
	if got := render.FormatBatchRead(retrieve.BatchReadResult{Results: []retrieve.ReadEnvelope{
		{OK: false, Ref: "miss", Error: "nope"},
		{OK: true, Kind: "outline", Ref: "a.md", Headings: []retrieve.OutlineHeading{{Level: 1, ID: "top", Title: "Top", Lines: 2, Bytes: 10}}},
	}}, 300); !strings.Contains(got, "Top") || len(got) > 300 {
		t.Fatalf("FormatBatchRead budgeted outline: len=%d %q", len(got), got)
	}
	if got := render.FormatBatchRead(retrieve.BatchReadResult{Results: []retrieve.ReadEnvelope{{OK: false, Ref: "miss", Error: "nope"}, {OK: true, Ref: "a.md", Text: "hi"}}}, 0); !strings.Contains(got, "error") {
		t.Fatalf("FormatBatchRead unbounded: %q", got)
	}

	revOut := render.FormatReview(retrieve.ReviewResult{
		Brain: "b", StaleCount: 2, TotalTasksOpen: 1, Truncated: true,
		Stale:    []retrieve.StaleItem{{Ref: "a.md", Status: "stable", Reasons: []string{"due"}, NewerCount: 2, Newer: []string{"issues:1"}, NewerTruncated: true}},
		DueTasks: []retrieve.DueTask{{Ref: "a.md", Text: "Task", Due: "2026-01-01", Overdue: true}},
	}, pColor)
	if !strings.Contains(revOut, "a.md") || !strings.Contains(revOut, "2026-01-01!") || !strings.Contains(revOut, "truncated") || !strings.Contains(revOut, "issues:1") {
		t.Fatalf("FormatReview: %q", revOut)
	}
	chkOut := render.FormatCheck(retrieve.CheckResult{
		OK: false, Notes: 1, Records: 2, ErrorCount: 1, WarningCount: 1, AdvisoryCount: 1,
		Errors:     []retrieve.CheckIssue{{Kind: "broken_link", Ref: "a.md", Message: "missing", Hint: "fix ref"}},
		Warnings:   []retrieve.CheckIssue{{Kind: "citation", Ref: "a.md", Message: "uncited"}},
		Advisories: []retrieve.CheckIssue{{Kind: "scale", Message: "large"}},
	}, p)
	if !strings.Contains(chkOut, "failed") || !strings.Contains(chkOut, "broken_link") || !strings.Contains(chkOut, "hint: fix ref") || !strings.Contains(chkOut, "advisory[scale]") {
		t.Fatalf("FormatCheck: %q", chkOut)
	}
	stOut := render.FormatStatus(retrieve.StatusResult{
		OK: true, Brain: "b", Notes: 1, Records: 2, InsideBrain: true, WatchRunning: true,
		Sources:      []retrieve.SourceCount{{Source: "items", Records: 2}},
		IndexStale:   true,
		UnbuiltNotes: []string{"a.md"},
		Orphans:      state.OrphanSet{States: []string{"old"}},
		Loops:        []retrieve.LoopStatusRow{{Name: "l1", Mode: "cycle", Status: "failed", Reasons: []string{"failed"}, Trigger: "every 5m", Error: "boom"}, {Name: "l2", Mode: "cycle", Paused: true}},
	}, p)
	if !strings.Contains(stOut, "attention") || !strings.Contains(stOut, "watch_running=true") || !strings.Contains(stOut, "items=2") || !strings.Contains(stOut, "boom") || !strings.Contains(stOut, "paused") || !strings.Contains(stOut, "orphans: 1") {
		t.Fatalf("FormatStatus: %q", stOut)
	}
	if got := render.FormatRun(runtime.RunResult{OK: false, Failed: 1, Results: []runtime.ExecResult{{Loop: "a", Status: "failed", ExitCode: 1, Error: "err"}}}, p); !strings.Contains(got, "failed") {
		t.Fatalf("FormatRun: %q", got)
	}
	if got := render.FormatEvents(state.ListEventsResult{Count: 1, Total: 3, Truncated: true, Items: []state.Event{{Seq: 1, Kind: "k", Source: "s", Data: map[string]any{"id": "1"}}}}); !strings.Contains(got, `"id":"1"`) || !strings.Contains(got, "truncated: showing 1/3") {
		t.Fatalf("FormatEvents: %q", got)
	}
	if got := render.FormatEvents(state.ListEventsResult{}); !strings.Contains(got, "no events") {
		t.Fatalf("FormatEvents empty: %q", got)
	}
	if got := render.FormatLogs(retrieve.LogsResult{Count: 1, Total: 4, Truncated: true, Items: []map[string]any{{"loop": "a", "run_id": "r1", "exit_code": 1, "duration_ms": 25, "severity": "ERROR", "message": "ok"}}}); !strings.Contains(got, "r1") || !strings.Contains(got, "25ms") || !strings.Contains(got, "truncated: showing 1/4") {
		t.Fatalf("FormatLogs: %q", got)
	}
	if got := render.FormatLogs(retrieve.LogsResult{}); !strings.Contains(got, "no logs") {
		t.Fatalf("FormatLogs empty: %q", got)
	}
	if got := render.FormatExportView(records.ExportViewResult{View: "v", Dest: "/tmp/x", DryRun: true}); !strings.Contains(got, "dry-run") {
		t.Fatalf("FormatExportView dry-run: %q", got)
	}
	if got := render.FormatExportView(records.ExportViewResult{View: "v", Dest: "/tmp/x", Reused: true}); !strings.Contains(got, "reused") {
		t.Fatalf("FormatExportView reused: %q", got)
	}
	stShow := render.FormatStateShow(config.LoopSpec{
		Name: "alpha", Mode: "cycle", Enabled: true, Group: "g1", Pool: "default", Home: "isolated",
		Run: []string{"/bin/true"}, Ingest: &config.IngestSpec{Mode: "upsert", Search: "include"},
		Schedules: []config.ScheduleTrigger{{Raw: "every 5m"}},
		Events:    []config.EventTrigger{{Source: "feed", Kind: "item.added"}},
	}, &state.LoopState{Status: "failed", Error: "boom", Runs: 3})
	if !strings.Contains(stShow, "loop: alpha") || !strings.Contains(stShow, "group=g1") || !strings.Contains(stShow, "every 5m") || !strings.Contains(stShow, "error: boom") {
		t.Fatalf("FormatStateShow: %q", stShow)
	}

	var buf bytes.Buffer
	snap := runtime.WatchSnapshot{Time: time.Date(2026, 1, 1, 0, 0, 0, 0, time.UTC), Brain: "b", Online: false, EventsSeq: 3, Pools: []runtime.PoolUsage{{Name: "default", Active: 1, Limit: 4}}, RecentNotice: "hi"}
	if err := render.FormatWatchSnapshot(&buf, "text", snap); err != nil || !strings.Contains(buf.String(), "offline") {
		t.Fatalf("FormatWatchSnapshot text: %v %q", err, buf.String())
	}
	buf.Reset()
	if err := render.FormatWatchSnapshot(&buf, "jsonl", snap); err != nil || !strings.Contains(buf.String(), `"online":false`) {
		t.Fatalf("FormatWatchSnapshot jsonl: %v %q", err, buf.String())
	}
	ansi := render.FormatWatchANSI(snap, retrieve.StatusResult{OK: true, Brain: "b", Notes: 2, Records: 5}, pColor)
	if !strings.Contains(ansi, "bf watch") || !strings.Contains(ansi, "offline") || !strings.Contains(ansi, "notes=2") {
		t.Fatalf("FormatWatchANSI: %q", ansi)
	}

	if render.ResolveColorProfile("never", false, true) != render.ColorNone {
		t.Fatal("expected never -> ColorNone")
	}
	t.Setenv("NO_COLOR", "")
	t.Setenv("FORCE_COLOR", "1")
	if render.ResolveColorProfile("auto", false, false) != render.ColorANSI {
		t.Fatal("expected FORCE_COLOR=1 -> ColorANSI")
	}
	t.Setenv("FORCE_COLOR", "")
	t.Setenv("TERM", "dumb")
	if render.ResolveColorProfile("auto", false, true) != render.ColorNone {
		t.Fatal("expected TERM=dumb -> ColorNone")
	}
}
