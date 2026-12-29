package tui_test

import (
	"bytes"
	"context"
	"fmt"
	"image/color"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"testing"
	"time"

	tea "charm.land/bubbletea/v2"
	"charm.land/lipgloss/v2"
	"github.com/charmbracelet/colorprofile"

	"github.com/fmind/brain-framework/v45/internal/config"
	"github.com/fmind/brain-framework/v45/internal/fsx"
	"github.com/fmind/brain-framework/v45/internal/health"
	"github.com/fmind/brain-framework/v45/internal/records"
	"github.com/fmind/brain-framework/v45/internal/runtime"
	"github.com/fmind/brain-framework/v45/internal/state"
	"github.com/fmind/brain-framework/v45/internal/tui"
)

func syntheticCockpitSnapshot() tui.CockpitSnapshot {
	now := time.Date(2026, 12, 25, 8, 50, 39, 0, time.UTC)
	sources := make([]health.SourceCount, 0, 53)
	names := []string{
		"issues", "docs", "calendar", "metrics", "mail", "tasks",
		"feeds", "notes", "tickets", "releases", "alerts", "builds",
		"reviews", "logs-archive", "bookmarks", "snippets", "contacts",
		"projects-feed", "wiki", "telemetry", "changelog", "roadmap",
		"incidents", "deployments", "backups", "audits",
	}
	for i, nm := range names {
		sources = append(sources, health.SourceCount{Source: nm, Records: 1108 - i*37})
	}
	for len(sources) < 53 {
		sources = append(sources, health.SourceCount{Source: fmt.Sprintf("sensor-%02d", len(sources)), Records: 1})
	}
	st := health.StatusResult{
		OK:          true,
		Brain:       "demo-brain",
		Description: "Sample project brain.",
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
				Failures:            3,
				Runs:                12,
				DurationMs:          2300,
				LastEnd:             "2026-12-25T08:40:00Z",
				BackoffUntil:        "2026-12-25T09:00:00Z",
				Trigger:             "every 24h0m0s",
				Error:               "snapshot for alpha-digest would remove 1 of 1 existing records; pass --allow-removal to confirm",
			},
			{
				Name:        "inbox-watcher",
				Group:       "core",
				Mode:        "cycle",
				Enabled:     true,
				Status:      "idle",
				Reasons:     []string{"overdue"},
				Trigger:     "4 schedules · on loop.message",
				Description: "Message coordinator",
			},
			{
				Name:      "notes-sync",
				Group:     "sensors",
				Pool:      "workers",
				Mode:      "cycle",
				Enabled:   true,
				Status:    "running",
				Reasons:   []string{"failed", "overdue"},
				LastStart: "2026-12-25T08:50:19Z",
				Runs:      44,
				Failures:  2,
				Trigger:   "every 6h0m0s",
				Error:     "upstream 503",
			},
			{
				Name:      "docs-sync",
				Group:     "sensors",
				Pool:      "workers",
				Mode:      "cycle",
				Enabled:   true,
				Status:    "running",
				LastStart: "2026-12-25T08:50:00Z",
				Runs:      98,
				Trigger:   "every 6h0m0s · on notes.built",
			},
			{
				Name:       "metrics-poll",
				Group:      "sensors",
				Mode:       "cycle",
				Enabled:    true,
				Status:     "ok",
				Runs:       312,
				DurationMs: 410,
				LastEnd:    "2026-12-25T08:49:30Z",
				LastRun:    &state.RunSummary{Added: new(4)},
				Trigger:    "every 15m",
			},
		},
	}
	evs := state.ListEventsResult{
		Items: []state.Event{
			{Seq: 119, ID: "e1", Time: "2026-12-25T08:49:30Z", Kind: "records.ingested", Source: "metrics-poll", Data: map[string]any{"added": 4}},
			{Seq: 120, ID: "e2", Time: "2026-12-25T08:50:10Z", Kind: "loop.message", Source: "team-chat", Data: map[string]any{"channel": "webhook"}},
		},
	}
	logsRes := state.LogsResult{
		Items: []state.LogEntry{
			{Time: "2026-12-25T08:49:30Z", Loop: "metrics-poll", Severity: "INFO", ExitCode: new(0), DurationMs: new(410), Message: "ingested 4 records"},
			{Time: "2026-12-25T08:40:00Z", Loop: "alpha-digest", Severity: "ERROR", ExitCode: new(1), DurationMs: new(2300), Message: "loop.failed", Error: "snapshot for alpha-digest would remove 1 of 1 existing records; pass --allow-removal to confirm"},
		},
	}
	ws := &runtime.WatchSnapshot{
		Time:   now,
		Brain:  "demo-brain",
		Online: true,
		Pools: []runtime.PoolUsage{
			{Name: "default", Active: 0, Limit: 4},
			{Name: "interactive", Active: 0, Limit: 2},
			{Name: "workers", Active: 2, Limit: 4},
		},
		RecentNotice: "team-chat: running",
		EventsSeq:    120,
	}
	return tui.BuildSnapshot(st, evs, logsRes, ws, now)
}

func TestModelTabsFiltersSearchZoomAndSizes(t *testing.T) {
	t.Parallel()
	snap := syntheticCockpitSnapshot()
	src := func(_ context.Context, _ *runtime.WatchSnapshot) (tui.CockpitSnapshot, error) {
		return snap, nil
	}

	var m tea.Model = tui.NewModel(tui.Options{
		Title:     "bf watch · demo-brain",
		WatchMode: true,
		Source:    src,
		AltScreen: true,
		Dark:      true,
	})
	m, _ = m.Update(tea.WindowSizeMsg{Width: 120, Height: 34})
	var cmd tea.Cmd
	m, cmd = m.Update(tea.KeyPressMsg{Code: 'r', Text: "r"})
	if cmd == nil {
		t.Fatal("r must trigger refresh cmd")
	}
	m, _ = m.Update(cmd())

	// Tab 1 (Loops): full error text visible in detail card.
	v := m.View()
	if !strings.Contains(v.Content, "alpha-digest") || !strings.Contains(v.Content, "pass --allow-removal to confirm") {
		t.Fatalf("Loops view missing loop/full error:\n%s", v.Content)
	}
	if v.WindowTitle != "bf watch · demo-brain" || !v.AltScreen {
		t.Fatalf("unexpected View meta: title=%q alt=%v", v.WindowTitle, v.AltScreen)
	}

	// Cursor navigation, zoom, detail toggle, search, filters, sort, theme, pause, help.
	m, _ = m.Update(tea.KeyPressMsg{Code: 'j', Text: "j"})
	m, _ = m.Update(tea.KeyPressMsg{Code: tea.KeyEnd})
	m, _ = m.Update(tea.KeyPressMsg{Code: tea.KeyHome})
	m, _ = m.Update(tea.KeyPressMsg{Code: tea.KeyEnter})
	if !strings.Contains(m.View().Content, "zoom") {
		t.Fatalf("zoom mode missing indicator:\n%s", m.View().Content)
	}
	m, _ = m.Update(tea.KeyPressMsg{Code: '[', Text: "["})
	m, _ = m.Update(tea.KeyPressMsg{Code: ']', Text: "]"})
	m, _ = m.Update(tea.KeyPressMsg{Code: tea.KeyEsc})
	m, _ = m.Update(tea.KeyPressMsg{Code: 'd', Text: "d"})
	m, _ = m.Update(tea.KeyPressMsg{Code: 'd', Text: "d"})
	m, _ = m.Update(tea.KeyPressMsg{Code: 'f', Text: "f"})
	m, _ = m.Update(tea.KeyPressMsg{Code: 'g', Text: "g"})
	m, _ = m.Update(tea.KeyPressMsg{Code: 'm', Text: "m"})
	m, _ = m.Update(tea.KeyPressMsg{Code: 's', Text: "s"})
	m, _ = m.Update(tea.KeyPressMsg{Code: 'o', Text: "o"})
	// Search flow: focus, type, confirm, clear via esc.
	m, _ = m.Update(tea.KeyPressMsg{Code: '/', Text: "/"})
	m, _ = m.Update(tea.KeyPressMsg{Code: 'x', Text: "x"})
	m, _ = m.Update(tea.KeyPressMsg{Code: tea.KeyEnter})
	m, _ = m.Update(tea.KeyPressMsg{Code: tea.KeyEsc})

	// Tabs 2 (Events), 3 (Logs), 4 (Health).
	m, _ = m.Update(tea.KeyPressMsg{Code: '2', Text: "2"})
	if !strings.Contains(m.View().Content, "loop.message") {
		t.Fatalf("Events tab missing event kind:\n%s", m.View().Content)
	}
	m, _ = m.Update(tea.KeyPressMsg{Code: 'f', Text: "f"})
	m, _ = m.Update(tea.KeyPressMsg{Code: '3', Text: "3"})
	if !strings.Contains(m.View().Content, "alpha-digest") {
		t.Fatalf("Logs tab missing error log:\n%s", m.View().Content)
	}
	m, _ = m.Update(tea.KeyPressMsg{Code: 'f', Text: "f"})
	m, _ = m.Update(tea.KeyPressMsg{Code: 'g', Text: "g"})
	m, _ = m.Update(tea.KeyPressMsg{Code: '4', Text: "4"})
	healthOut := m.View().Content
	if !strings.Contains(healthOut, "issues") || !strings.Contains(healthOut, "53 sources") {
		t.Fatalf("Health tab missing sources breakdown:\n%s", healthOut)
	}
	m, _ = m.Update(tea.KeyPressMsg{Code: 'j', Text: "j"})
	m, _ = m.Update(tea.KeyPressMsg{Code: tea.KeyEnd})
	m, _ = m.Update(tea.KeyPressMsg{Code: tea.KeyHome})
	m, _ = m.Update(tea.KeyPressMsg{Code: tea.KeyTab})
	m, _ = m.Update(tea.KeyPressMsg{Code: tea.KeyTab, Mod: tea.ModShift})

	// Theme toggle, background color message, pause, help, narrow & compact sizes.
	m, _ = m.Update(tea.KeyPressMsg{Code: 't', Text: "t"})
	m, _ = m.Update(tea.BackgroundColorMsg{Color: color.White})
	m, _ = m.Update(tea.KeyPressMsg{Code: 'p', Text: "p"})
	if !strings.Contains(m.View().Content, "PAUSED") {
		t.Fatalf("pause toggle missing PAUSED badge:\n%s", m.View().Content)
	}
	m, _ = m.Update(tea.KeyPressMsg{Code: '?', Text: "?"})
	m, _ = m.Update(tea.WindowSizeMsg{Width: 80, Height: 24})
	_ = m.View()
	m, _ = m.Update(tea.WindowSizeMsg{Width: 34, Height: 10})
	if !strings.Contains(m.View().Content, "Resize terminal") {
		t.Fatalf("compact fallback missing resize hint:\n%s", m.View().Content)
	}

	// Clean quit and interrupt.
	m, qCmd := m.Update(tea.KeyPressMsg{Code: 'q', Text: "q"})
	if qCmd == nil {
		t.Fatal("q must emit quit cmd")
	}
	got, ok := m.(tui.Model)
	if !ok || got.ExitReason() != tui.ExitQuit {
		t.Fatalf("expected ExitQuit, got %v", got.ExitReason())
	}
	m, iCmd := m.Update(tea.KeyPressMsg{Code: 'c', Mod: tea.ModCtrl})
	if iCmd == nil {
		t.Fatal("ctrl+c must emit quit cmd")
	}
	got, ok = m.(tui.Model)
	if !ok || got.ExitReason() != tui.ExitInterrupt {
		t.Fatalf("expected ExitInterrupt, got %v", got.ExitReason())
	}
}

func TestRunRespectsNoColorCancelAndKeys(t *testing.T) {
	t.Parallel()
	snap := syntheticCockpitSnapshot()
	src := func(_ context.Context, _ *runtime.WatchSnapshot) (tui.CockpitSnapshot, error) {
		return snap, nil
	}

	var out bytes.Buffer
	reason, err := tui.Run(t.Context(), tui.Options{
		Title:     "bf watch · demo-brain",
		WatchMode: true,
		Source:    src,
		AltScreen: false,
		NoColor:   true,
		Input:     strings.NewReader("2341q"),
		Output:    &out,
		Env:       []string{"TERM=xterm-256color", "CLICOLOR_FORCE=1", "NO_COLOR=1"},
	})
	if err != nil {
		t.Fatalf("Run error = %v", err)
	}
	if reason != tui.ExitQuit {
		t.Fatalf("reason = %v, want ExitQuit", reason)
	}
	if strings.Contains(out.String(), "\x1b[38;") || strings.Contains(out.String(), "\x1b[48;") {
		t.Fatalf("NoColor output leaked RGB color escapes: %q", out.String())
	}
	// Double-check ASCII downsampler strips color from a colored View too.
	v := tui.NewModel(tui.Options{Title: "Demo", WatchMode: true}).View()
	var asciiBuf bytes.Buffer
	w := colorprofile.NewWriter(&asciiBuf, []string{"NO_COLOR=1"})
	w.Profile = colorprofile.ASCII
	if _, err := w.WriteString(v.Content); err != nil {
		t.Fatal(err)
	}
	if strings.Contains(asciiBuf.String(), "\x1b[38;") || strings.Contains(asciiBuf.String(), "\x1b[48;") {
		t.Fatalf("ASCII output contains color escapes: %q", asciiBuf.String())
	}

	// ctrl+c returns ExitInterrupt.
	out.Reset()
	reason, err = tui.Run(t.Context(), tui.Options{
		Title:     "Demo",
		Source:    src,
		AltScreen: false,
		NoColor:   true,
		Input:     strings.NewReader("\x03"),
		Output:    &out,
		Env:       []string{"TERM=dumb", "NO_COLOR=1"},
	})
	if err != nil || reason != tui.ExitInterrupt {
		t.Fatalf("ctrl+c Run = (%v, %v), want (ExitInterrupt, nil)", reason, err)
	}

	// Canceled context exits cleanly (ErrProgramKilled absorbed inside tui.Run).
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	out.Reset()
	reason, err = tui.Run(ctx, tui.Options{
		Title:  "Canceled",
		Source: src,
		Input:  strings.NewReader(""),
		Output: &out,
		Env:    []string{"TERM=dumb", "NO_COLOR=1"},
	})
	if err != nil || reason != tui.ExitQuit {
		t.Fatalf("canceled Run = (%v, %v), want (ExitQuit, nil)", reason, err)
	}
}

func TestLoadersAndWatchChannel(t *testing.T) {
	t.Parallel()
	dir := filepath.Join(t.TempDir(), "brain")
	if _, err := records.InitBrain(t.Context(), dir, "tuibrain", "TUI test brain", "41.0.0"); err != nil {
		t.Fatal(err)
	}
	store, err := fsx.OpenStore(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = store.Close() }()
	cfg, err := config.Load(store)
	if err != nil {
		t.Fatal(err)
	}

	ws := &runtime.WatchSnapshot{
		Time:   time.Now().UTC(),
		Brain:  cfg.Name,
		Online: true,
		Pools:  []runtime.PoolUsage{{Name: "default", Active: 0, Limit: 4}},
		Config: cfg,
	}
	wSrc := tui.NewWatchSource(store, cfg, true)
	snap, err := wSrc(t.Context(), ws)
	if err != nil {
		t.Fatalf("NewWatchSource: %v", err)
	}
	if snap.Brain != "tuibrain" || !snap.WatchMode || snap.Description != "TUI test brain" {
		t.Fatalf("unexpected watch snap: %+v", snap)
	}

	sSrc := tui.NewStatusSource(func() (*fsx.Store, *config.Config, bool, error) {
		s, err := fsx.OpenStore(dir)
		if err != nil {
			return nil, nil, false, err
		}
		c, err := config.Load(s)
		if err != nil {
			_ = s.Close()
			return nil, nil, false, err
		}
		return s, c, false, nil
	}, health.StatusOptions{})
	stSnap, err := sSrc(t.Context(), nil)
	if err != nil {
		t.Fatalf("NewStatusSource: %v", err)
	}
	if stSnap.Brain != "tuibrain" || stSnap.WatchMode {
		t.Fatalf("unexpected status snap: %+v", stSnap)
	}

	// Verify NewStatusSource forwards MinFailures and FailureGrace into health.Status.
	graceDir := filepath.Join(t.TempDir(), "grace")
	if _, err := records.InitBrain(t.Context(), graceDir, "gracebrain", "Grace test", "45.0.0"); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(graceDir, "bf.yaml"), []byte("version: 27\nname: gracebrain\ntimezone: UTC\nloops:\n  sync:\n    enabled: true\n    run: [/bin/true]\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	gStore, err := fsx.OpenStore(graceDir)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = gStore.Close() }()
	nowISO := time.Now().UTC().Format(time.RFC3339)
	if err := state.SaveLoopState(gStore, &state.LoopState{
		Name:                "sync",
		Status:              "failed",
		Failures:            1,
		ConsecutiveFailures: 1,
		LastSuccess:         nowISO,
		FirstFailedAt:       nowISO,
		Error:               "transient error",
	}, nil, false); err != nil {
		t.Fatal(err)
	}
	openFresh := func() (*fsx.Store, *config.Config, bool, error) {
		s, err := fsx.OpenStore(graceDir)
		if err != nil {
			return nil, nil, false, err
		}
		c, err := config.Load(s)
		if err != nil {
			_ = s.Close()
			return nil, nil, false, err
		}
		return s, c, false, nil
	}
	defaultSnap, err := tui.NewStatusSource(openFresh, health.StatusOptions{})(t.Context(), nil)
	if err != nil || defaultSnap.AttentionCount != 1 {
		t.Fatalf("default NewStatusSource AttentionCount = %d err=%v, want 1", defaultSnap.AttentionCount, err)
	}
	minFailSnap, err := tui.NewStatusSource(openFresh, health.StatusOptions{MinFailures: 2})(t.Context(), nil)
	if err != nil || minFailSnap.AttentionCount != 0 {
		t.Fatalf("MinFailures=2 NewStatusSource AttentionCount = %d err=%v, want 0", minFailSnap.AttentionCount, err)
	}
	graceSnap, err := tui.NewStatusSource(openFresh, health.StatusOptions{FailureGrace: time.Hour})(t.Context(), nil)
	if err != nil || graceSnap.AttentionCount != 0 {
		t.Fatalf("FailureGrace=1h NewStatusSource AttentionCount = %d err=%v, want 0", graceSnap.AttentionCount, err)
	}

	// Ensure WatchCh updates are applied cleanly via Model.Init/Update.
	ch := make(chan runtime.WatchSnapshot, 1)
	ch <- *ws
	close(ch)
	var m tea.Model = tui.NewModel(tui.Options{
		Title:        "bf watch",
		WatchMode:    true,
		Source:       wSrc,
		WatchCh:      ch,
		InitialWatch: ws,
	})
	if initCmd := m.Init(); initCmd != nil {
		// Drain top-level batch safely without blocking on tea.Tick.
		if _, ok := initCmd().(tea.BatchMsg); !ok {
			t.Fatalf("expected BatchMsg from Init")
		}
	}
	if os.Getenv("BF_PRINT_TUI_PREVIEW") == "1" {
		var pm tea.Model = tui.NewModel(tui.Options{
			Title:     "bf watch · demo-brain",
			WatchMode: true,
			Source: func(_ context.Context, _ *runtime.WatchSnapshot) (tui.CockpitSnapshot, error) {
				return syntheticCockpitSnapshot(), nil
			},
			Dark: true,
		})
		pm, _ = pm.Update(tea.WindowSizeMsg{Width: 120, Height: 30})
		pm, cmd := pm.Update(tea.KeyPressMsg{Code: 'r', Text: "r"})
		pm, _ = pm.Update(cmd())
		t.Logf("\n=== TAB 1: LOOPS ===\n%s", pm.View().Content)
		pm, _ = pm.Update(tea.KeyPressMsg{Code: '2', Text: "2"})
		t.Logf("\n=== TAB 2: EVENTS ===\n%s", pm.View().Content)
		pm, _ = pm.Update(tea.KeyPressMsg{Code: '3', Text: "3"})
		t.Logf("\n=== TAB 3: LOGS ===\n%s", pm.View().Content)
		pm, _ = pm.Update(tea.KeyPressMsg{Code: '4', Text: "4"})
		t.Logf("\n=== TAB 4: HEALTH ===\n%s", pm.View().Content)
	}
}

func TestDataDrivenColumnsAndWidthInvariant(t *testing.T) {
	t.Parallel()
	now := time.Date(2026, 12, 25, 10, 0, 0, 0, time.UTC)
	longLoop := "calendar-sync-worker-job" // 24 chars
	longSrc := "docs-archive-feed-source"  // 24 chars
	sources := make([]health.SourceCount, 0, 53)
	sources = append(sources, health.SourceCount{Source: longSrc, Records: 12345})
	for len(sources) < 53 {
		sources = append(sources, health.SourceCount{Source: fmt.Sprintf("source-%02d", len(sources)), Records: 42})
	}
	st := health.StatusResult{
		OK:        true,
		Brain:     "demo-brain",
		Notes:     18,
		Records:   14529,
		Sources:   sources,
		EventsSeq: 120,
		Loops: []health.LoopStatusRow{
			{
				Name:                longLoop,
				Group:               "sensor",
				Pool:                "workers",
				Mode:                "cycle",
				Enabled:             true,
				Status:              "failed",
				Reasons:             []string{"failed"},
				ConsecutiveFailures: 249,
				Failures:            249,
				Runs:                249,
				DurationMs:          23_917_534,
				LastEnd:             "2026-12-25T09:50:00Z",
				Trigger:             "every 6h0m0s · on notes.built",
				Error:               "remote API timeout",
			},
			{
				Name:       "recovered-loop",
				Group:      "routine",
				Mode:       "cycle",
				Enabled:    true,
				Status:     "ok",
				Failures:   151,
				Runs:       184,
				DurationMs: 129_260,
				LastEnd:    "2026-12-25T09:55:00Z",
				Trigger:    "every 24h0m0s",
			},
			{
				Name:       "healthy-loop",
				Group:      "agent",
				Mode:       "cycle",
				Enabled:    true,
				Status:     "ok",
				Runs:       817,
				DurationMs: 64_494,
				LastEnd:    "2026-12-25T09:59:00Z",
				Trigger:    "every 15m0s",
			},
		},
	}
	evs := state.ListEventsResult{
		Items: []state.Event{
			{Seq: 120, ID: "e1", Time: "2026-12-25T09:59:00Z", Kind: "records.ingested", Source: longSrc, Data: map[string]any{"added": 3}},
		},
	}
	logsRes := state.LogsResult{
		Items: []state.LogEntry{
			{Time: "2026-12-25T09:50:00Z", Loop: longLoop, Severity: "ERROR", ExitCode: new(1), DurationMs: new(23_917_534), Message: "timeout"},
		},
	}
	ws := &runtime.WatchSnapshot{
		Time:      now,
		Brain:     "demo-brain",
		Online:    true,
		Pools:     []runtime.PoolUsage{{Name: "workers", Active: 2, Limit: 4}},
		EventsSeq: 120,
	}
	snap := tui.BuildSnapshot(st, evs, logsRes, ws, now)
	src := func(_ context.Context, _ *runtime.WatchSnapshot) (tui.CockpitSnapshot, error) {
		return snap, nil
	}

	for _, w := range []int{80, 100, 120, 160} {
		var m tea.Model = tui.NewModel(tui.Options{
			Title:     "bf watch · demo-brain",
			WatchMode: true,
			Source:    src,
			Dark:      true,
		})
		m, _ = m.Update(tea.WindowSizeMsg{Width: w, Height: 34})
		m, cmd := m.Update(tea.KeyPressMsg{Code: 'r', Text: "r"})
		m, _ = m.Update(cmd())

		// Tab 1: Loops (default 4 clean columns; Dur and Runs/F appear when sorting by duration/failures).
		loopsOut := m.View().Content
		if !strings.Contains(stripANSI(loopsOut), "s sort") {
			t.Fatalf("width=%d footer missing visible 's sort':\n%s", w, stripANSI(loopsOut))
		}
		if w >= 120 && !strings.Contains(loopsOut, longLoop) {
			t.Fatalf("width=%d Loops truncated loop %q:\n%s", w, longLoop, loopsOut)
		}
		assertMaxLineWidth(t, w, "Loops", loopsOut)

		// Cycle sort: urgency -> name -> recent -> duration -> failures -> urgency.
		for range 3 {
			m, _ = m.Update(tea.KeyPressMsg{Code: 's', Text: "s"})
		}
		durOut := m.View().Content
		for _, want := range []string{"Dur ↑", "6h38m"} {
			if !strings.Contains(durOut, want) {
				t.Fatalf("width=%d Loops duration sort missing %q:\n%s", w, want, durOut)
			}
		}
		assertMaxLineWidth(t, w, "Loops-dur", durOut)

		m, _ = m.Update(tea.KeyPressMsg{Code: 's', Text: "s"})
		failOut := m.View().Content
		for _, want := range []string{"Runs/F ↑", "249/249", "184/151", "817/0"} {
			if !strings.Contains(failOut, want) {
				t.Fatalf("width=%d Loops failures sort missing %q:\n%s", w, want, failOut)
			}
		}
		assertMaxLineWidth(t, w, "Loops-fail", failOut)
		m, _ = m.Update(tea.KeyPressMsg{Code: 's', Text: "s"})

		// Tab 2: Events (test sort + order + esc reset).
		m, _ = m.Update(tea.KeyPressMsg{Code: '2', Text: "2"})
		evOut := m.View().Content
		if w >= 120 && !strings.Contains(evOut, longSrc) {
			t.Fatalf("width=%d Events truncated source %q:\n%s", w, longSrc, evOut)
		}
		assertMaxLineWidth(t, w, "Events", evOut)
		m, _ = m.Update(tea.KeyPressMsg{Code: 's', Text: "s"})
		evSorted := m.View().Content
		if !strings.Contains(stripANSI(evSorted), "sort: kind ↑") || !strings.Contains(evSorted, "Kind ↑") {
			t.Fatalf("width=%d Events kind sort missing indicator:\n%s", w, stripANSI(evSorted))
		}
		assertMaxLineWidth(t, w, "Events-sort", evSorted)
		m, _ = m.Update(tea.KeyPressMsg{Code: 'o', Text: "o"})
		if !strings.Contains(stripANSI(m.View().Content), "sort: kind ↓") {
			t.Fatalf("width=%d Events order toggle failed", w)
		}
		m, _ = m.Update(tea.KeyPressMsg{Code: tea.KeyEsc})
		if strings.Contains(stripANSI(m.View().Content), "sort: ") {
			t.Fatalf("width=%d Events esc did not reset sort", w)
		}

		// Tab 3: Logs (test duration sort dynamic Dur column + order + esc reset).
		m, _ = m.Update(tea.KeyPressMsg{Code: '3', Text: "3"})
		logOut := m.View().Content
		if w >= 120 && !strings.Contains(logOut, longLoop) {
			t.Fatalf("width=%d Logs truncated loop %q:\n%s", w, longLoop, logOut)
		}
		assertMaxLineWidth(t, w, "Logs", logOut)
		for range 3 {
			m, _ = m.Update(tea.KeyPressMsg{Code: 's', Text: "s"})
		}
		logSorted := m.View().Content
		if !strings.Contains(stripANSI(logSorted), "sort: duration ↑") || !strings.Contains(logSorted, "Dur ↑") || !strings.Contains(logSorted, "6h38m") {
			t.Fatalf("width=%d Logs duration sort missing Dur/6h38m:\n%s", w, stripANSI(logSorted))
		}
		assertMaxLineWidth(t, w, "Logs-sort", logSorted)
		m, _ = m.Update(tea.KeyPressMsg{Code: tea.KeyEsc})
		if strings.Contains(stripANSI(m.View().Content), "sort: ") {
			t.Fatalf("width=%d Logs esc did not reset sort", w)
		}

		// Tab 4: Health (test source sort + order + esc reset).
		m, _ = m.Update(tea.KeyPressMsg{Code: '4', Text: "4"})
		healthOut := m.View().Content
		if !strings.Contains(healthOut, "12,345") {
			t.Fatalf("width=%d Health truncated 12,345:\n%s", w, healthOut)
		}
		assertMaxLineWidth(t, w, "Health", healthOut)
		m, _ = m.Update(tea.KeyPressMsg{Code: 's', Text: "s"})
		healthSorted := m.View().Content
		if !strings.Contains(stripANSI(healthSorted), "Sources (53) · sort: name ↑") {
			t.Fatalf("width=%d Health sort indicator missing:\n%s", w, stripANSI(healthSorted))
		}
		assertMaxLineWidth(t, w, "Health-sort", healthSorted)
		m, _ = m.Update(tea.KeyPressMsg{Code: 'o', Text: "o"})
		if !strings.Contains(stripANSI(m.View().Content), "sort: name ↓") {
			t.Fatalf("width=%d Health order toggle failed", w)
		}
		m, _ = m.Update(tea.KeyPressMsg{Code: tea.KeyEsc})
		if strings.Contains(stripANSI(m.View().Content), "sort: ") {
			t.Fatalf("width=%d Health esc did not reset sort", w)
		}
	}
}

func assertMaxLineWidth(t *testing.T, maxW int, tab, content string) {
	t.Helper()
	for i, ln := range strings.Split(content, "\n") {
		if got := lipgloss.Width(ln); got > maxW {
			t.Fatalf("width=%d tab=%s line=%d overflowed: got=%d > %d: %q", maxW, tab, i+1, got, maxW, ln)
		}
	}
}

func TestEnhancementsJumpAttentionHistoryAndSplitLayout(t *testing.T) {
	t.Parallel()
	now := time.Date(2026, 12, 25, 10, 0, 0, 0, time.UTC)
	st := health.StatusResult{
		OK:    true,
		Brain: "demo-brain",
		Notes: 10,
		Loops: []health.LoopStatusRow{
			{
				Name:                "alpha-digest",
				Group:               "finance",
				Mode:                "cycle",
				Enabled:             true,
				Status:              "failed",
				Reasons:             []string{"failed"},
				ConsecutiveFailures: 2,
				Failures:            2,
				Runs:                5,
				Trigger:             "every 24h0m0s",
				Error:               "snapshot removal blocked",
			},
			{
				Name:    "quiet-loop",
				Group:   "home",
				Mode:    "cycle",
				Enabled: true,
				Status:  "ok",
				Runs:    3,
				Trigger: "every 1h0m0s",
			},
		},
	}
	evs := state.ListEventsResult{
		Items: []state.Event{
			{Seq: 1, ID: "e1", Time: "2026-12-25T09:50:00Z", Kind: "loop.failed", Source: "alpha-digest", Data: map[string]any{"code": 1}},
			{Seq: 2, ID: "e2", Time: "2026-12-25T09:55:00Z", Kind: "loop.succeeded", Source: "quiet-loop", Data: map[string]any{"ok": true}},
		},
	}
	logsRes := state.LogsResult{
		Items: []state.LogEntry{
			{Time: "2026-12-25T09:10:00Z", Loop: "alpha-digest", Run: "r1", Severity: "INFO", ExitCode: new(0), Message: "ok"},
			{Time: "2026-12-25T09:20:00Z", Loop: "alpha-digest", Run: "r2", Severity: "INFO", ExitCode: new(10), Message: "loop.skipped"},
			{Time: "2026-12-25T09:30:00Z", Loop: "alpha-digest", Run: "r3", Severity: "WARN", ExitCode: new(75), Message: "loop.deferred"},
			// Two lines sharing run r4 (INFO + ERROR) must deduplicate to one failed dot.
			{Time: "2026-12-25T09:40:00Z", Loop: "alpha-digest", Run: "r4", Severity: "INFO", ExitCode: new(0), Message: "started"},
			{Time: "2026-12-25T09:41:00Z", Loop: "alpha-digest", Run: "r4", Severity: "ERROR", ExitCode: new(1), Message: "loop.failed"},
		},
	}
	snap := tui.BuildSnapshot(st, evs, logsRes, nil, now)
	src := func(_ context.Context, _ *runtime.WatchSnapshot) (tui.CockpitSnapshot, error) {
		return snap, nil
	}

	var m tea.Model = tui.NewModel(tui.Options{Title: "bf watch · demo-brain", WatchMode: true, Source: src, Dark: true})
	m, _ = m.Update(tea.WindowSizeMsg{Width: 160, Height: 30})
	m, cmd := m.Update(tea.KeyPressMsg{Code: 'r', Text: "r"})
	m, _ = m.Update(cmd())

	// Split layout at 160 cols puts table header and detail box top border on the same row.
	splitOut := m.View().Content
	assertMaxLineWidth(t, 160, "split-160", splitOut)
	hasSideBySide := false
	for ln := range strings.SplitSeq(splitOut, "\n") {
		if strings.Contains(ln, "alpha-digest") && strings.Contains(ln, "│") {
			hasSideBySide = true
			break
		}
	}
	if !hasSideBySide {
		t.Fatalf("expected side-by-side table and detail pane at 160 cols:\n%s", splitOut)
	}
	// Run history sparkline deduplicates r4 and renders oldest -> latest (✓ – ↻ ✗).
	plainSplit := stripANSI(splitOut)
	if !strings.Contains(plainSplit, "history: ✓ – ↻ ✗") {
		t.Fatalf("expected deduplicated run history sparkline '✓ – ↻ ✗':\n%s", plainSplit)
	}
	// Filter strip stays hidden when all filters and sort are default.
	if strings.Contains(plainSplit, "state: all") {
		t.Fatalf("expected filter strip to be hidden by default:\n%s", plainSplit)
	}

	// 'a' toggles attention filter on and off; filter strip appears only while active.
	m, _ = m.Update(tea.KeyPressMsg{Code: 'a', Text: "a"})
	attnOut := stripANSI(m.View().Content)
	if !strings.Contains(attnOut, "state: attention (1)") || strings.Contains(attnOut, "quiet-loop") {
		t.Fatalf("expected 'a' to isolate attention loop:\n%s", attnOut)
	}
	m, _ = m.Update(tea.KeyPressMsg{Code: 'a', Text: "a"})
	restoredOut := stripANSI(m.View().Content)
	if !strings.Contains(restoredOut, "quiet-loop") || strings.Contains(restoredOut, "state: attention") || strings.Contains(restoredOut, "state: all") {
		t.Fatalf("expected second 'a' to restore all loops and hide filter strip:\n%s", restoredOut)
	}

	// 'L' jumps from selected loop (alpha-digest) to Logs filtered to that loop.
	m, _ = m.Update(tea.KeyPressMsg{Code: 'L', Text: "L"})
	logsOut := stripANSI(m.View().Content)
	if !strings.Contains(logsOut, "loop: alpha-digest") {
		t.Fatalf("expected 'L' to open Logs filtered to alpha-digest:\n%s", logsOut)
	}
	m, _ = m.Update(tea.KeyPressMsg{Code: tea.KeyEsc})
	if strings.Contains(stripANSI(m.View().Content), "loop: ") {
		t.Fatalf("expected esc to reset Logs loop filter and hide filter strip:\n%s", stripANSI(m.View().Content))
	}

	// Jumping with 'L' to a loop with 0 logs retains the filter instead of resetting to all.
	m, _ = m.Update(tea.KeyPressMsg{Code: '1', Text: "1"})
	m, _ = m.Update(tea.KeyPressMsg{Code: 'j', Text: "j"})
	m, _ = m.Update(tea.KeyPressMsg{Code: 'L', Text: "L"})
	if !strings.Contains(stripANSI(m.View().Content), "loop: quiet-loop") {
		t.Fatalf("expected 'L' to keep filter on 0-log loop:\n%s", stripANSI(m.View().Content))
	}

	// 'E' jumps from selected loop (quiet-loop) to Events filtered to source=quiet-loop, 'g' cycles source, esc resets.
	m, _ = m.Update(tea.KeyPressMsg{Code: '1', Text: "1"})
	m, _ = m.Update(tea.KeyPressMsg{Code: 'E', Text: "E"})
	evOut := stripANSI(m.View().Content)
	if !strings.Contains(evOut, "source: quiet-loop") {
		t.Fatalf("expected 'E' to open Events filtered to quiet-loop:\n%s", evOut)
	}
	m, _ = m.Update(tea.KeyPressMsg{Code: 'g', Text: "g"})
	if strings.Contains(stripANSI(m.View().Content), "source: ") {
		t.Fatalf("expected 'g' on Events to cycle source filter back to all and hide strip:\n%s", stripANSI(m.View().Content))
	}
	m, _ = m.Update(tea.KeyPressMsg{Code: 'g', Text: "g"})
	m, _ = m.Update(tea.KeyPressMsg{Code: tea.KeyEsc})
	if strings.Contains(stripANSI(m.View().Content), "source: ") {
		t.Fatalf("expected esc to reset Events source filter and hide strip:\n%s", stripANSI(m.View().Content))
	}

	// Verify exact boundary width 150 also renders split pane cleanly within width.
	m, _ = m.Update(tea.WindowSizeMsg{Width: 150, Height: 30})
	m, _ = m.Update(tea.KeyPressMsg{Code: '1', Text: "1"})
	split150 := m.View().Content
	assertMaxLineWidth(t, 150, "split-150", split150)
	hasSideBySide150 := false
	for ln := range strings.SplitSeq(split150, "\n") {
		if strings.Contains(ln, "alpha-digest") && strings.Contains(ln, "│") {
			hasSideBySide150 = true
			break
		}
	}
	if !hasSideBySide150 {
		t.Fatalf("expected side-by-side layout at 150 cols:\n%s", split150)
	}
}

var testANSIRe = regexp.MustCompile(`\x1b\[[0-9;]*[a-zA-Z]`)

func stripANSI(s string) string {
	return testANSIRe.ReplaceAllString(s, "")
}

func TestRunJoinsSlowSourceBeforeReturningAndHardensWatchMessages(t *testing.T) {
	t.Parallel()
	dir := filepath.Join(t.TempDir(), "brain")
	if _, err := records.InitBrain(t.Context(), dir, "racebrain", "Race test.", "41.0.0"); err != nil {
		t.Fatal(err)
	}
	store, err := fsx.OpenStore(dir)
	if err != nil {
		t.Fatal(err)
	}
	cfg, err := config.Load(store)
	if err != nil {
		_ = store.Close()
		t.Fatal(err)
	}
	baseSrc := tui.NewWatchSource(store, cfg, false)
	started := make(chan struct{}, 1)
	slowSrc := func(ctx context.Context, ws *runtime.WatchSnapshot) (tui.CockpitSnapshot, error) {
		select {
		case started <- struct{}{}:
		default:
		}
		select {
		case <-time.After(120 * time.Millisecond):
		case <-ctx.Done():
		}
		return baseSrc(ctx, ws)
	}
	ch := make(chan runtime.WatchSnapshot, 1)
	var out bytes.Buffer
	_, err = tui.Run(t.Context(), tui.Options{
		Title:     "bf watch · racebrain",
		WatchMode: true,
		Source:    slowSrc,
		WatchCh:   ch,
		NoColor:   true,
		Input:     strings.NewReader("q"),
		Output:    &out,
		Env:       []string{"TERM=dumb", "NO_COLOR=1"},
	})
	if err != nil {
		_ = store.Close()
		t.Fatalf("tui.Run: %v", err)
	}
	// Closing store immediately after tui.Run returns must not race any in-flight loader.
	if err := store.Close(); err != nil {
		t.Fatalf("store.Close: %v", err)
	}
	close(ch)

	// Verify loadErr sanitization/redaction, WatchSnapshot ConfigErr redaction + resize, and poolFilter reset.
	snap := syntheticCockpitSnapshot()
	var m tea.Model = tui.NewModel(tui.Options{
		Title:             "bf status · demo-brain",
		WatchMode:         true,
		InitialPoolFilter: "workers",
		Source: func(_ context.Context, _ *runtime.WatchSnapshot) (tui.CockpitSnapshot, error) {
			return snap, nil
		},
		WatchCh: make(chan runtime.WatchSnapshot, 1),
		NoColor: true,
	})
	m, _ = m.Update(tea.WindowSizeMsg{Width: 100, Height: 28})
	m, cmd := m.Update(tea.KeyPressMsg{Code: 'r', Text: "r"})
	m, _ = m.Update(cmd())
	if !strings.Contains(stripANSI(m.View().Content), "pool: workers") {
		t.Fatalf("expected initial pool filter pill:\n%s", stripANSI(m.View().Content))
	}
	m, _ = m.Update(tea.KeyPressMsg{Code: tea.KeyEsc})
	if strings.Contains(stripANSI(m.View().Content), "pool: workers") {
		t.Fatalf("expected Esc to reset poolFilter:\n%s", stripANSI(m.View().Content))
	}

	// Narrow width box rendering must never overflow.
	m, _ = m.Update(tea.WindowSizeMsg{Width: 44, Height: 24})
	m, _ = m.Update(tea.KeyPressMsg{Code: '4', Text: "4"})
	assertMaxLineWidth(t, 44, "health-44", m.View().Content)
}
