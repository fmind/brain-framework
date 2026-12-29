package tui_test

import (
	"fmt"
	"image/color"
	"strings"
	"testing"
	"time"

	"github.com/fmind/brain-framework/v45/internal/health"
	"github.com/fmind/brain-framework/v45/internal/runtime"
	"github.com/fmind/brain-framework/v45/internal/state"
	"github.com/fmind/brain-framework/v45/internal/tui"
)

func TestDetectInitialDark(t *testing.T) {
	t.Parallel()
	cases := []struct {
		name string
		env  []string
		want bool
	}{
		{"empty", nil, true},
		{"light white bg", []string{"COLORFGBG=0;15"}, false},
		{"light triple", []string{"COLORFGBG=0;default;7"}, false},
		{"dark black bg", []string{"COLORFGBG=15;0"}, true},
		{"dark bright black", []string{"COLORFGBG=15;8"}, true},
		{"invalid", []string{"COLORFGBG=foo;bar"}, true},
	}
	for _, tc := range cases {
		if got := tui.DetectInitialDark(tc.env); got != tc.want {
			t.Fatalf("%s: DetectInitialDark(%v) = %v, want %v", tc.name, tc.env, got, tc.want)
		}
	}
}

func TestBuildSnapshotSanitizesRedactsAndSortsSources(t *testing.T) {
	t.Parallel()
	now := time.Date(2026, 12, 25, 8, 50, 39, 0, time.UTC)
	sources := make([]health.SourceCount, 0, 53)
	for i := range 53 {
		sources = append(sources, health.SourceCount{Source: fmt.Sprintf("src-%02d", i), Records: (i % 7) + 1})
	}
	sources[12] = health.SourceCount{Source: "mail-archive", Records: 1108}
	sources[20] = health.SourceCount{Source: "docs-catalog", Records: 963}

	st := health.StatusResult{
		OK:          true,
		Brain:       "demo-brain",
		Description: "Sample brain \x1b[31mspoof\x1b[0m",
		Root:        "/tmp/demo-brain",
		Notes:       18,
		Records:     420,
		Sources:     sources,
		EventsSeq:   120,
		Loops: []health.LoopStatusRow{
			{
				Name:                "alpha-digest",
				Group:               "core",
				Pool:                "default",
				Mode:                "cycle",
				Enabled:             true,
				Status:              "failed",
				Reasons:             []string{"failed"},
				ConsecutiveFailures: 2,
				Failures:            4,
				Runs:                10,
				DurationMs:          1420,
				LastEnd:             "2026-12-25T08:45:00Z",
				BackoffUntil:        "2026-12-25T08:55:39Z",
				Trigger:             "every 24h0m0s",
				Error:               "snapshot failed token=sk-1234567890abcdefghijklmnop \x1b[31mboom",
			},
			{
				Name:        "inbox-watcher",
				Mode:        "cycle",
				Enabled:     true,
				Status:      "idle",
				Reasons:     []string{"overdue"},
				Trigger:     "4 schedules · on loop.message",
				Description: "Message coordinator",
			},
			{
				Name:      "notes-sync",
				Mode:      "cycle",
				Pool:      "workers",
				Enabled:   true,
				Status:    "running",
				Reasons:   []string{"failed", "overdue"},
				LastStart: "2026-12-25T08:50:19Z",
				Trigger:   "every 6h0m0s",
				Error:     "previous run timed out",
			},
			{
				Name:        "docs-sync",
				Mode:        "cycle",
				Pool:        "workers",
				Enabled:     true,
				Status:      "running",
				LastStart:   "2026-12-25T08:50:00Z",
				Trigger:     "every 6h0m0s · on notes.built",
				Description: "Sync documentation",
			},
			{
				Name:       "metrics-poll",
				Mode:       "cycle",
				Enabled:    true,
				Status:     "ok",
				Runs:       24,
				DurationMs: 850,
				LastEnd:    "2026-12-25T08:49:00Z",
				LastRun:    &state.RunSummary{Added: new(3), Updated: new(1)},
				Trigger:    "every 15m",
			},
			{
				Name:        "paused-loop",
				Mode:        "cycle",
				Enabled:     true,
				Paused:      true,
				PausedUntil: "2026-12-25T09:50:39Z",
				Status:      "paused",
				Trigger:     "every 1h",
			},
			{
				Name:        "disabled-loop",
				Mode:        "cycle",
				Enabled:     false,
				Status:      "idle",
				Description: "Turned off",
			},
			{
				Name:    "crashed-loop",
				Mode:    "daemon",
				Enabled: true,
				Status:  "crashed",
				Reasons: []string{"crashed"},
				Trigger: "daemon",
			},
			{
				Name:         "dead-loop",
				Mode:         "cycle",
				Enabled:      true,
				Status:       "idle",
				Reasons:      []string{"dead_lettered"},
				DeadLettered: 2,
			},
			{
				Name:         "missed-loop",
				Mode:         "cycle",
				Enabled:      true,
				Status:       "idle",
				Reasons:      []string{"events_missed"},
				EventsMissed: 5,
			},
			{
				Name:    "degraded-loop",
				Mode:    "cycle",
				Enabled: true,
				Status:  "ok",
				Reasons: []string{"degraded"},
				LastRun: &state.RunSummary{Incomplete: true, IncompleteMissed: new(2)},
			},
			{
				Name:    "deferred-loop",
				Mode:    "cycle",
				Enabled: true,
				Status:  "deferred",
				Error:   "offline",
			},
		},
		UnbuiltNotes: []string{"concepts/draft.md"},
		Orphans:      state.OrphanSet{States: []string{"old-loop"}},
		Problems:     []string{"problem \x1b[32mgreen"},
	}
	evs := state.ListEventsResult{
		Items: []state.Event{
			{Seq: 1, ID: "e1", Time: "2026-12-25T08:40:00Z", Kind: "loop.message", Source: "team-chat", Data: map[string]any{"text": "hi \x1b[31mred", "api_key": "secret-value"}},
			{Seq: 2, ID: "e2", Time: "2026-12-25T08:49:00Z", Kind: "records.ingested", Source: "metrics-poll", Data: map[string]any{"count": 4}},
		},
	}
	logsRes := state.LogsResult{
		Items: []state.LogEntry{
			{Time: "2026-12-25T08:40:00Z", Loop: "metrics-poll", Severity: "INFO", ExitCode: new(0), DurationMs: new(850), Message: "ok"},
			{Time: "2026-12-25T08:45:00Z", Loop: "alpha-digest", Severity: "ERROR", ExitCode: new(1), DurationMs: new(1420), Message: "loop.failed", Error: "snapshot error \x1b[31mred"},
		},
	}
	ws := &runtime.WatchSnapshot{
		Time:         now,
		Brain:        "demo-brain",
		Online:       true,
		EventsSeq:    121,
		Pools:        []runtime.PoolUsage{{Name: "default", Active: 0, Limit: 4}, {Name: "workers", Active: 2, Limit: 4}},
		RecentNotice: "team-chat: running \x1b[33mwarn",
	}

	snap := tui.BuildSnapshot(st, evs, logsRes, ws, now)
	if !snap.WatchMode || !snap.Online || snap.OK || !snap.HasAttention || !snap.HasRunning {
		t.Fatalf("unexpected flags: watch=%v online=%v ok=%v attn=%v run=%v", snap.WatchMode, snap.Online, snap.OK, snap.HasAttention, snap.HasRunning)
	}
	if snap.EventsSeq != 121 || len(snap.Sources) != 53 {
		t.Fatalf("eventsSeq=%d sources=%d", snap.EventsSeq, len(snap.Sources))
	}
	if snap.Sources[0].Source != "mail-archive" || snap.Sources[1].Source != "docs-catalog" {
		t.Fatalf("sources not sorted desc: %+v", snap.Sources[:3])
	}
	if strings.Contains(snap.Description, "\x1b[") || strings.Contains(snap.RecentNotice, "\x1b[") || strings.Contains(snap.Problems[0], "\x1b[") {
		t.Fatalf("raw ANSI leaked into snapshot fields: desc=%q notice=%q probs=%v", snap.Description, snap.RecentNotice, snap.Problems)
	}
	// Events and logs must be newest-first.
	if len(snap.EventItems) != 2 || snap.EventItems[0].Seq != 2 {
		t.Fatalf("events not newest-first: %+v", snap.EventItems)
	}
	if len(snap.LogItems) != 2 || !snap.LogItems[0].IsError || snap.LogItems[0].Loop != "alpha-digest" {
		t.Fatalf("logs not newest-first: %+v", snap.LogItems)
	}
	if strings.Contains(snap.EventItems[1].Preview, "\x1b[") || strings.Contains(snap.LogItems[0].Preview, "\x1b[") {
		t.Fatalf("raw ANSI leaked into event/log preview: ev=%q log=%q", snap.EventItems[1].Preview, snap.LogItems[0].Preview)
	}

	// Verify urgency order and all filters/sorts.
	ordered := tui.SortLoops(snap.Loops, "urgency", false)
	if ordered[0].Name != "alpha-digest" || ordered[len(ordered)-1].Name != "disabled-loop" {
		t.Fatalf("unexpected urgency order: first=%s last=%s", ordered[0].Name, ordered[len(ordered)-1].Name)
	}
	for _, key := range []string{"name", "recent", "duration", "failures"} {
		asc := tui.SortLoops(snap.Loops, key, false)
		desc := tui.SortLoops(snap.Loops, key, true)
		if len(asc) != len(desc) || asc[0].Name == desc[0].Name {
			t.Fatalf("sort key %s reverse did not reorder: %s vs %s", key, asc[0].Name, desc[0].Name)
		}
	}
	if got := tui.FilterLoops(snap.Loops, "", "attention", "all", "all", "all"); len(got) != snap.AttentionCount {
		t.Fatalf("attention filter count=%d want %d", len(got), snap.AttentionCount)
	}
	if got := tui.FilterLoops(snap.Loops, "alpha", "all", "core", "cycle", "default"); len(got) != 1 || got[0].Name != "alpha-digest" {
		t.Fatalf("combined filter mismatch: %+v", got)
	}
	if got := tui.FilterLoops(snap.Loops, "", "paused", "all", "all", "all"); len(got) != 1 || got[0].Name != "paused-loop" {
		t.Fatalf("paused filter mismatch: %+v", got)
	}
	if got := tui.FilterLoops(snap.Loops, "", "ok", "all", "all", "all"); len(got) != 1 || got[0].Name != "metrics-poll" {
		t.Fatalf("ok filter mismatch: %+v", got)
	}
	if got := tui.FilterLoops(snap.Loops, "", "running", "all", "all", "all"); len(got) != 2 {
		t.Fatalf("running filter count=%d want 2", len(got))
	}
	if got := tui.FilterLoops(snap.Loops, "", "disabled", "all", "all", "all"); len(got) != 1 {
		t.Fatalf("disabled filter count=%d want 1", len(got))
	}
	if got := tui.FilterLoops(snap.Loops, "", "idle", "all", "all", "all"); len(got) != 0 {
		t.Fatalf("idle filter count=%d want 0", len(got))
	}
	if got := tui.FilterEvents(snap.EventItems, "metrics-poll", "records.ingested", "metrics-poll"); len(got) != 1 {
		t.Fatalf("FilterEvents mismatch: %+v", got)
	}
	if got := tui.FilterEvents(snap.EventItems, "", "all", "team-chat"); len(got) != 1 || got[0].Seq != 1 {
		t.Fatalf("FilterEvents source mismatch: %+v", got)
	}
	if snap.StateCounts.All != len(snap.Loops) || snap.StateCounts.Attention != snap.AttentionCount || snap.StateCounts.Running != 2 || snap.StateCounts.OK != 1 || snap.StateCounts.Paused != 1 || snap.StateCounts.Disabled != 1 {
		t.Fatalf("unexpected StateCounts: %+v", snap.StateCounts)
	}
	if len(snap.EventSources) != 2 || snap.EventSources[0] != "metrics-poll" || snap.EventSources[1] != "team-chat" {
		t.Fatalf("unexpected EventSources: %+v", snap.EventSources)
	}
	if got := tui.FilterLogs(snap.LogItems, "snapshot", "alpha-digest", true); len(got) != 1 {
		t.Fatalf("FilterLogs mismatch: %+v", got)
	}
	// Verify compactTrigger cleaned redundant zero units.
	for _, lp := range snap.Loops {
		if lp.Name == "alpha-digest" && lp.Trigger != "every 24h" {
			t.Fatalf("alpha-digest trigger = %q, want %q", lp.Trigger, "every 24h")
		}
		if lp.Name == "docs-sync" && lp.Trigger != "every 6h · on notes.built" {
			t.Fatalf("docs-sync trigger = %q, want %q", lp.Trigger, "every 6h · on notes.built")
		}
	}
}

func TestFormatHelpersAndUnicodeTruncation(t *testing.T) {
	t.Parallel()
	now := time.Date(2026, 12, 25, 10, 0, 0, 0, time.UTC)
	if got := tui.FormatCoarseDuration(-5); got != "0s" {
		t.Fatalf("FormatCoarseDuration(-5) = %q", got)
	}
	if got := tui.FormatCoarseDuration(90_000); got != "1d" {
		t.Fatalf("FormatCoarseDuration(90000) = %q", got)
	}
	if got := tui.FormatCoarseDuration(7200); got != "2h" {
		t.Fatalf("FormatCoarseDuration(7200) = %q", got)
	}
	if got := tui.FormatCoarseDuration(180); got != "3m" {
		t.Fatalf("FormatCoarseDuration(180) = %q", got)
	}
	if got := tui.FormatAge("2026-12-25T09:59:58Z", now, false); got != "now" {
		t.Fatalf("FormatAge now = %q", got)
	}
	if got := tui.FormatAge("2026-12-25T09:59:40Z", now, true); got != "up 20s" {
		t.Fatalf("FormatAge live = %q", got)
	}
	if got := tui.FormatAge("invalid", now, false); got != "-" {
		t.Fatalf("FormatAge invalid = %q", got)
	}
	if got := tui.FormatUntil("2026-12-25T10:15:00Z", now); got != "15m left" {
		t.Fatalf("FormatUntil = %q", got)
	}
	if got := tui.FormatMillis(0); got != "-" {
		t.Fatalf("FormatMillis(0) = %q", got)
	}
	if got := tui.FormatMillis(450); got != "450ms" {
		t.Fatalf("FormatMillis(450) = %q", got)
	}
	if got := tui.FormatMillis(1500); got != "1.5s" {
		t.Fatalf("FormatMillis(1500) = %q", got)
	}
	if got := tui.FormatMillis(125_000); got != "2m05s" {
		t.Fatalf("FormatMillis(125000) = %q", got)
	}
	if got := tui.FormatMillis(23_917_534); got != "6h38m" {
		t.Fatalf("FormatMillis(23917534) = %q, want 6h38m", got)
	}
	if got := tui.FormatMillis(93_600_000); got != "1d02h" {
		t.Fatalf("FormatMillis(93600000) = %q, want 1d02h", got)
	}
	if got := tui.FormatCommaInt(4134); got != "4,134" {
		t.Fatalf("FormatCommaInt(4134) = %q", got)
	}
	if got := tui.FormatCommaInt(-1234567); got != "-1,234,567" {
		t.Fatalf("FormatCommaInt(-1234567) = %q", got)
	}
	if got := tui.TruncateDisplay("日本語テスト", 7); got != "日本語…" {
		t.Fatalf("TruncateDisplay CJK = %q", got)
	}
	if got := tui.TruncateDisplay("café", 4); got != "café" {
		t.Fatalf("TruncateDisplay accented = %q", got)
	}
	if got := tui.TruncateDisplay("abcdef", 1); got != "…" {
		t.Fatalf("TruncateDisplay width=1 = %q", got)
	}
}

func TestCompactDurationAndLogKeyStabilityAndTZSort(t *testing.T) {
	t.Parallel()
	now := time.Date(2026, 12, 25, 10, 0, 0, 0, time.UTC)
	st := health.StatusResult{
		OK:    true,
		Brain: "demo-brain",
		Loops: []health.LoopStatusRow{
			{Name: "t10s", Enabled: true, Mode: "cycle", Trigger: "every 10s"},
			{Name: "t30s", Enabled: true, Mode: "cycle", Trigger: "every 30s"},
			{Name: "t1m0s", Enabled: true, Mode: "cycle", Trigger: "every 1m0s"},
			{Name: "t1m30s", Enabled: true, Mode: "cycle", Trigger: "every 1m30s"},
			{Name: "t24h0m0s", Enabled: true, Mode: "cycle", Trigger: "every 24h0m0s"},
		},
	}
	wantTriggers := map[string]string{
		"t10s":     "every 10s",
		"t30s":     "every 30s",
		"t1m0s":    "every 1m",
		"t1m30s":   "every 1m30s",
		"t24h0m0s": "every 24h",
	}
	logs1 := state.LogsResult{
		Items: []state.LogEntry{
			{Time: "2026-12-25T10:00:00+02:00", Loop: "alpha", Run: "r1", Message: "older-utc"},
			{Time: "2026-12-25T09:00:00Z", Loop: "alpha", Run: "r2", Message: "newer-utc"},
		},
	}
	snap1 := tui.BuildSnapshot(st, state.ListEventsResult{}, logs1, nil, now)
	for _, lp := range snap1.Loops {
		if lp.Trigger != wantTriggers[lp.Name] {
			t.Fatalf("%s trigger = %q, want %q", lp.Name, lp.Trigger, wantTriggers[lp.Name])
		}
	}
	if len(snap1.LogItems) != 2 || snap1.LogItems[0].RunID != "r2" || snap1.LogItems[1].RunID != "r1" {
		t.Fatalf("logs not sorted by instant: %+v", snap1.LogItems)
	}
	oldKey := snap1.LogItems[0].Key
	logs2 := state.LogsResult{
		Items: append(logs1.Items, state.LogEntry{Time: "2026-12-25T09:30:00Z", Loop: "alpha", Run: "r3", Message: "newest"}),
	}
	snap2 := tui.BuildSnapshot(st, state.ListEventsResult{}, logs2, nil, now)
	if snap2.LogItems[1].Key != oldKey {
		t.Fatalf("LogItem.Key shifted after prepend: %q vs %q", snap2.LogItems[1].Key, oldKey)
	}
}

func TestSortHelpersAndFmindThemeTokens(t *testing.T) {
	t.Parallel()
	light := tui.DefaultTheme(false)
	dark := tui.DefaultTheme(true)
	if light.IsDark || !dark.IsDark {
		t.Fatalf("unexpected theme polarity: light=%v dark=%v", light.IsDark, dark.IsDark)
	}
	wantLight := map[string]struct {
		got  color.Color
		want string
	}{
		"primary":  {light.Primary, "#174EA6"},
		"focus":    {light.Focus, "#4285F4"},
		"accentBG": {light.AccentBG, "#D2E3FC"},
		"muted":    {light.Muted, "#595D62"},
		"border":   {light.Border, "#9AA0A6"},
		"ok":       {light.OK, "#0D652D"},
		"err":      {light.Err, "#A50E0E"},
		"warn":     {light.Warn, "#934900"},
		"run":      {light.Run, "#00636D"},
	}
	for name, tc := range wantLight {
		if got := hexColor(tc.got); got != tc.want {
			t.Fatalf("light %s = %s, want %s", name, got, tc.want)
		}
	}
	if hexColor(dark.Primary) == hexColor(light.Primary) || hexColor(dark.AccentBG) == hexColor(light.AccentBG) {
		t.Fatalf("dark theme did not adapt from light tokens")
	}

	events := []tui.EventItem{
		{Seq: 1, Time: "2026-12-25T08:00:00Z", Kind: "records.ingested", Source: "z-src"},
		{Seq: 2, Time: "2026-12-25T08:05:00Z", Kind: "loop.failed", Source: "a-src"},
	}
	if got := tui.SortEvents(events, "recent", false); got[0].Seq != 2 {
		t.Fatalf("SortEvents recent desc = %+v", got)
	}
	if got := tui.SortEvents(events, "recent", true); got[0].Seq != 1 {
		t.Fatalf("SortEvents recent asc = %+v", got)
	}
	if got := tui.SortEvents(events, "kind", false); got[0].Kind != "loop.failed" {
		t.Fatalf("SortEvents kind = %+v", got)
	}
	if got := tui.SortEvents(events, "source", false); got[0].Source != "a-src" {
		t.Fatalf("SortEvents source = %+v", got)
	}

	logs := []tui.LogItem{
		{Key: "info-fast", Time: "2026-12-25T09:00:00Z", Loop: "zeta", Severity: "INFO", DurationMs: 50, HasDur: true},
		{Key: "warn-nodur", Time: "2026-12-25T08:00:00Z", Loop: "beta", Severity: "WARN"},
		{Key: "err-slow", Time: "2026-12-25T07:00:00Z", Loop: "alpha", Severity: "ERROR", IsError: true, DurationMs: 1200, HasDur: true},
		{Key: "other-mid", Time: "2026-12-25T06:00:00Z", Loop: "gamma", Severity: "DEBUG", DurationMs: 300, HasDur: true},
	}
	if got := tui.SortLogs(logs, "recent", false); got[0].Key != "info-fast" {
		t.Fatalf("SortLogs recent = %+v", got)
	}
	if got := tui.SortLogs(logs, "loop", false); got[0].Key != "err-slow" || got[3].Key != "info-fast" {
		t.Fatalf("SortLogs loop = %+v", got)
	}
	if got := tui.SortLogs(logs, "severity", false); got[0].Key != "err-slow" || got[1].Key != "warn-nodur" || got[2].Key != "info-fast" || got[3].Key != "other-mid" {
		t.Fatalf("SortLogs severity = %+v", got)
	}
	if got := tui.SortLogs(logs, "duration", false); got[0].Key != "err-slow" || got[3].Key != "warn-nodur" {
		t.Fatalf("SortLogs duration = %+v", got)
	}
	if got := tui.SortLogs(logs, "duration", true); got[0].Key != "warn-nodur" || got[3].Key != "err-slow" {
		t.Fatalf("SortLogs duration rev = %+v", got)
	}

	sources := []tui.SourceItem{
		{Source: "zebra", Records: 500},
		{Source: "alpha", Records: 10},
	}
	if got := tui.SortSources(sources, "records", false); got[0].Source != "zebra" {
		t.Fatalf("SortSources records = %+v", got)
	}
	if got := tui.SortSources(sources, "name", false); got[0].Source != "alpha" {
		t.Fatalf("SortSources name = %+v", got)
	}
	if got := tui.SortSources(sources, "name", true); got[0].Source != "zebra" {
		t.Fatalf("SortSources name rev = %+v", got)
	}
}

func hexColor(c color.Color) string {
	if c == nil {
		return ""
	}
	r, g, b, _ := c.RGBA()
	return fmt.Sprintf("#%02X%02X%02X", r>>8, g>>8, b>>8)
}

func TestSnapshotHealthAttentionStatesRenderWarn(t *testing.T) {
	t.Parallel()
	now := time.Date(2026, 12, 29, 10, 0, 0, 0, time.UTC)
	st := health.StatusResult{
		OK:    false,
		Brain: "snap-brain",
		Loops: []health.LoopStatusRow{
			{
				Name:    "shrink-lp",
				Enabled: true,
				Mode:    "cycle",
				Status:  "ok",
				Reasons: []string{"shrinking"},
				LastRun: &state.RunSummary{Removed: new(42)},
			},
			{
				Name:    "empty-lp",
				Enabled: true,
				Mode:    "cycle",
				Status:  "ok",
				Reasons: []string{"empty_snapshot"},
			},
		},
	}
	snap := tui.BuildSnapshot(st, state.ListEventsResult{}, state.LogsResult{}, nil, now)
	if snap.AttentionCount != 2 {
		t.Fatalf("AttentionCount = %d, want 2", snap.AttentionCount)
	}
	byName := map[string]tui.LoopItem{}
	for _, lp := range snap.Loops {
		byName[lp.Name] = lp
	}
	if lp := byName["shrink-lp"]; lp.DisplayState != "shrinking" || lp.Severity != "warn" || !strings.Contains(lp.Detail, "shrinking snapshot") {
		t.Fatalf("shrink-lp = %+v, want shrinking/warn", lp)
	}
	if lp := byName["empty-lp"]; lp.DisplayState != "empty-snap" || lp.Severity != "warn" || !strings.Contains(lp.Detail, "empty snapshot") {
		t.Fatalf("empty-lp = %+v, want empty-snap/warn", lp)
	}
}

func TestSuppressedFailureRespectsGraceInTUI(t *testing.T) {
	t.Parallel()
	now := time.Date(2026, 12, 29, 10, 0, 0, 0, time.UTC)
	st := health.StatusResult{
		OK:    true,
		Brain: "grace-brain",
		Loops: []health.LoopStatusRow{
			{
				Name:                "flaky",
				Enabled:             true,
				Mode:                "cycle",
				Status:              "failed",
				ConsecutiveFailures: 1,
				Failures:            1,
				Reasons:             nil, // suppressed by --min-failures / --failure-grace
			},
		},
	}
	snap := tui.BuildSnapshot(st, state.ListEventsResult{}, state.LogsResult{}, nil, now)
	if snap.AttentionCount != 0 || len(snap.Loops) != 1 || snap.Loops[0].PrimaryReason != "" || snap.Loops[0].Severity == "err" {
		t.Fatalf("suppressed failure must not trigger TUI error attention: %+v", snap.Loops)
	}
}
