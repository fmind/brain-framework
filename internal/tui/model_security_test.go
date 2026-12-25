package tui

import (
	"context"
	"errors"
	"strings"
	"testing"

	tea "charm.land/bubbletea/v2"

	"github.com/fmind/brain-framework/v41/internal/runtime"
)

func TestLoadErrAndWatchMsgRedactSanitizeAndResize(t *testing.T) {
	t.Parallel()
	src := func(_ context.Context, _ *runtime.WatchSnapshot) (CockpitSnapshot, error) {
		return CockpitSnapshot{
			Brain:    "demo",
			OK:       true,
			statusOK: true,
		}, nil
	}
	ch := make(chan runtime.WatchSnapshot, 1)
	m := NewModel(Options{
		Title:     "bf watch · demo",
		WatchMode: true,
		Source:    src,
		WatchCh:   ch,
		NoColor:   true,
	})
	mAny, _ := m.Update(tea.WindowSizeMsg{Width: 100, Height: 28})
	m = mustModel(t, mAny)
	mAny, cmd := m.Update(tea.KeyPressMsg{Code: 'r', Text: "r"})
	m = mustModel(t, mAny)
	mAny, _ = m.Update(cmd())
	m = mustModel(t, mAny)

	hBefore := m.detailVP.Height()
	// Deliver watch message with ANSI escape and secret-like token in ConfigErr and RecentNotice.
	mAny, _ = m.Update(watchSnapshotMsg{
		ok: true,
		snap: runtime.WatchSnapshot{
			Online:       true,
			ConfigErr:    "bad key token=sk-1234567890abcdefghijklmnop \x1b[31mboom",
			RecentNotice: "notice api_key=secret999999999 \x1b]0;evil\x07",
		},
	})
	m = mustModel(t, mAny)
	if strings.Contains(m.snap.ConfigErr, "\x1b") || strings.Contains(m.snap.ConfigErr, "sk-1234567890") {
		t.Fatalf("ConfigErr not sanitized/redacted: %q", m.snap.ConfigErr)
	}
	if strings.Contains(m.snap.RecentNotice, "\x1b") || strings.Contains(m.snap.RecentNotice, "secret999999999") {
		t.Fatalf("RecentNotice not sanitized/redacted: %q", m.snap.RecentNotice)
	}
	if m.snap.OK || !m.snap.HasAttention {
		t.Fatalf("expected ConfigErr to clear OK and set HasAttention: ok=%v attn=%v", m.snap.OK, m.snap.HasAttention)
	}
	if hAfter := m.detailVP.Height(); hAfter != hBefore-1 && hBefore > 1 {
		t.Fatalf("expected detailVP height to shrink for ConfigErr banner: before=%d after=%d", hBefore, hAfter)
	}

	// Deliver load error with ANSI escape and secret token.
	mAny, _ = m.Update(snapshotLoadedMsg{
		err: errors.New("load fail token=sk-1234567890abcdefghijklmnop \x1b[31mred"),
	})
	m = mustModel(t, mAny)
	if strings.Contains(m.loadErrText, "\x1b") || strings.Contains(m.loadErrText, "sk-1234567890") {
		t.Fatalf("loadErrText not sanitized/redacted: %q", m.loadErrText)
	}
	// View() contains lipgloss styling escapes (NoColor downsamples in Run), so check injected CSI/OSC payloads are absent and escaped.
	if out := m.View().Content; strings.Contains(out, "sk-1234567890") || strings.Contains(out, "\x1b[31m") || strings.Contains(out, "\x1b]0;evil") || !strings.Contains(out, `\x1b[31mred`) {
		t.Fatalf("rendered footer leaked unredacted secret or raw injected escape: %q", out)
	}

	// Closed watch channel returns nil cmd (no spin loop).
	_, closedCmd := m.Update(watchSnapshotMsg{ok: false})
	if closedCmd != nil {
		t.Fatal("expected nil cmd on closed watchSnapshotMsg")
	}

	// handleSnapshotLoaded resizes viewports when ConfigErr appears and clears.
	m2 := NewModel(Options{Title: "bf status · demo", NoColor: true})
	m2 = mustModel(t, firstModel(m2.Update(tea.WindowSizeMsg{Width: 100, Height: 28})))
	m2 = mustModel(t, firstModel(m2.Update(snapshotLoadedMsg{snap: CockpitSnapshot{Brain: "demo", OK: true, statusOK: true}})))
	hNoErr := m2.detailVP.Height()
	m2 = mustModel(t, firstModel(m2.Update(snapshotLoadedMsg{snap: CockpitSnapshot{Brain: "demo", ConfigErr: "bad bf.yaml"}})))
	hWithErr := m2.detailVP.Height()
	if hWithErr != hNoErr-1 && hNoErr > 1 {
		t.Fatalf("expected handleSnapshotLoaded to shrink detailVP for ConfigErr: before=%d after=%d", hNoErr, hWithErr)
	}
	m2 = mustModel(t, firstModel(m2.Update(snapshotLoadedMsg{snap: CockpitSnapshot{Brain: "demo", OK: true, statusOK: true}})))
	if hCleared := m2.detailVP.Height(); hCleared != hNoErr {
		t.Fatalf("expected handleSnapshotLoaded to restore detailVP after ConfigErr cleared: got=%d want=%d", hCleared, hNoErr)
	}
}

func firstModel(m tea.Model, _ tea.Cmd) tea.Model { return m }

func mustModel(t *testing.T, v tea.Model) Model {
	t.Helper()
	m, ok := v.(Model)
	if !ok {
		t.Fatalf("unexpected tea.Model type %T", v)
	}
	return m
}
