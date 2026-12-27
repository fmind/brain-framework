package loopstate_test

import (
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
	"time"

	"github.com/fmind/brain-framework/v43/loopstate"
)

func TestInstantAndSanitizeLabel(t *testing.T) {
	t.Parallel()

	ts, err := loopstate.Instant("2026-12-26T10:20:30Z")
	if err != nil || ts.UTC().Format(time.RFC3339) != "2026-12-26T10:20:30Z" {
		t.Fatalf("Instant(Z) = (%v, %v)", ts, err)
	}
	if _, err := loopstate.Instant("2026-12-26T10:20:30"); err == nil {
		t.Error("Instant without timezone should fail")
	}

	got := loopstate.SanitizeLabel("hello\n[world]\t<tag>\x00!", 12)
	if got != "hello world" {
		t.Errorf("SanitizeLabel = %q, want %q", got, "hello world")
	}
	if empty := loopstate.SanitizeLabel(123, 20); empty != "" {
		t.Errorf("SanitizeLabel(non-string) = %q, want empty", empty)
	}
	if def := loopstate.SanitizeLabel("  ok  ", 0); def != "ok" {
		t.Errorf("SanitizeLabel(limit=0) = %q, want ok", def)
	}
}

func TestSeenRefsLifecycle(t *testing.T) {
	t.Parallel()

	tmp := t.TempDir()
	brain := filepath.Join(tmp, "brain")
	now := time.Date(2026, 12, 26, 12, 0, 0, 0, time.UTC)

	dir, ok := loopstate.StateDir(brain, "demo", map[string]string{})
	if !ok || !strings.HasSuffix(dir, "/.bf/state/demo") {
		t.Fatalf("StateDir = (%q, %v)", dir, ok)
	}
	if _, ok := loopstate.SeenRefsPath(brain, "", map[string]string{}); ok {
		t.Error("SeenRefsPath with empty loop and no env should return false")
	}

	loopstate.RecordSeenRefs(brain, map[string]string{"item:1": "abc", "item:2": "def"}, "demo", map[string]string{}, now)
	seenPath, ok := loopstate.SeenRefsPath(brain, "demo", map[string]string{})
	if !ok {
		t.Fatal("expected valid seen path")
	}
	if _, err := os.Stat(seenPath); err != nil {
		t.Fatalf("seen file missing: %v", err)
	}

	pruned := loopstate.PruneSeen(map[string]any{
		"fresh":   map[string]any{"hash": "h1", "seen_at": now.Add(-24 * time.Hour).Format(time.RFC3339)},
		"expired": map[string]any{"hash": "h2", "seen_at": now.AddDate(0, 0, -30).Format(time.RFC3339)},
		"bad":     "nope",
		"notz":    map[string]any{"hash": "h3", "seen_at": "2026-12-25T10:00:00"},
	}, now)
	if len(pruned) != 1 || pruned["fresh"]["hash"] != "h1" {
		t.Fatalf("PruneSeen = %#v, want only fresh", pruned)
	}
}

func TestDecisionsLifecycleAndBlocks(t *testing.T) {
	t.Parallel()

	tmp := t.TempDir()
	brain := filepath.Join(tmp, "brain")
	now := time.Date(2026, 12, 26, 12, 0, 0, 0, time.UTC)

	saved := loopstate.RecordDecisions(brain, []map[string]any{
		{"key": "alert:1", "action": "ignore", "reason": "noisy"},
		{"key": "alert:2", "action": "snooze", "days": 7, "reason": "next week"},
		{"key": "alert:3", "action": "bad-action"},
	}, "demo", map[string]string{}, now)
	if len(saved) != 2 {
		t.Fatalf("RecordDecisions saved = %d, want 2 (%+v)", len(saved), saved)
	}

	msg := loopstate.FormatDecisionConfirmation(saved)
	if !strings.Contains(msg, "Saved decisions:") || !strings.Contains(msg, "ignore alert:1") || !strings.Contains(msg, "snooze alert:2 until 2027-01-02") {
		t.Errorf("FormatDecisionConfirmation = %q", msg)
	}
	if empty := loopstate.FormatDecisionConfirmation(nil); empty != "" {
		t.Errorf("empty FormatDecisionConfirmation = %q", empty)
	}

	active := loopstate.LoadActiveDecisions(brain, "demo", map[string]string{}, now)
	if !loopstate.IsSuppressedByDecision("alert:1", "", active) {
		t.Error("alert:1 should be suppressed")
	}
	if !loopstate.IsSuppressedByDecision("", "alert:2", active) {
		t.Error("alert:2 should be suppressed by ref")
	}
	if loopstate.IsSuppressedByDecision("alert:9", "", active) {
		t.Error("alert:9 should not be suppressed")
	}

	// Snooze expires after 7 days.
	later := now.AddDate(0, 0, 8)
	activeLater := loopstate.LoadActiveDecisions(brain, "demo", map[string]string{}, later)
	if loopstate.IsSuppressedByDecision("alert:2", "", activeLater) {
		t.Error("expired snooze should not suppress alert:2")
	}

	// Unignore removes decision.
	loopstate.RecordDecisions(brain, []map[string]any{{"key": "alert:1", "action": "unignore"}}, "demo", map[string]string{}, now)
	afterUnignore := loopstate.LoadActiveDecisions(brain, "demo", map[string]string{}, now)
	if loopstate.IsSuppressedByDecision("alert:1", "", afterUnignore) {
		t.Error("unignored alert:1 should not be suppressed")
	}
	if empty := loopstate.LoadActiveDecisionsFromDir("", now); len(empty) != 0 {
		t.Errorf("LoadActiveDecisionsFromDir empty = %#v", empty)
	}

	// Decision block extraction.
	reply := "Hello\n\n```loop-decision\n{\"key\":\"k1\",\"action\":\"ignore\"}\n```\n\n```loop-decision\n{bad\n```\n\nBye"
	cleaned, items, malformed := loopstate.ExtractDecisionBlocks(reply)
	if cleaned != "Hello\n\nBye" || len(items) != 1 || malformed != 1 {
		t.Fatalf("ExtractDecisionBlocks = (%q, %#v, %d)", cleaned, items, malformed)
	}
	unclosed := "Start\n```loop-decision\n{\"key\":\"x\"}\n"
	cleaned, items, malformed = loopstate.ExtractDecisionBlocks(unclosed)
	if cleaned != "Start" || len(items) != 0 || malformed != 1 {
		t.Fatalf("unclosed ExtractDecisionBlocks = (%q, %#v, %d)", cleaned, items, malformed)
	}
	plain := "No fences here."
	cleaned, items, malformed = loopstate.ExtractDecisionBlocks(plain)
	if cleaned != plain || items != nil || malformed != 0 {
		t.Fatalf("plain ExtractDecisionBlocks = (%q, %#v, %d)", cleaned, items, malformed)
	}
}

func TestThreadOriginsIndex(t *testing.T) {
	t.Parallel()

	tmp := t.TempDir()
	brain := filepath.Join(tmp, "brain")
	now := time.Date(2026, 12, 26, 12, 0, 0, 0, time.UTC)

	if _, ok := loopstate.ThreadOriginsPath("", "bot"); ok {
		t.Error("empty brain should return false")
	}
	if err := loopstate.RecordThreadOrigin(brain, "bot", "spaces/1/threads/2", loopstate.ThreadOriginInput{
		Source:    "daily",
		Ref:       "daily:123",
		Title:     "Morning brief",
		GatedRefs: []string{"mail:1", "invalid-no-colon"},
		Now:       now,
	}); err != nil {
		t.Fatalf("RecordThreadOrigin error: %v", err)
	}
	got, ok := loopstate.LookupReplyOrigin(brain, "bot", "spaces/1/threads/2")
	if !ok {
		t.Fatal("expected origin hit")
	}
	want := map[string]any{
		"source":     "daily",
		"ref":        "daily:123",
		"title":      "Morning brief",
		"gated_refs": []string{"mail:1"},
	}
	if !reflect.DeepEqual(want, got) {
		t.Errorf("LookupReplyOrigin = %#v, want %#v", got, want)
	}

	// Updating without gated_refs preserves previous gated_refs.
	if err := loopstate.RecordThreadOrigin(brain, "bot", "spaces/1/threads/2", loopstate.ThreadOriginInput{
		Source: "daily",
		Ref:    "daily:456",
		Title:  "Follow-up",
		Now:    now.Add(time.Minute),
	}); err != nil {
		t.Fatalf("RecordThreadOrigin update error: %v", err)
	}
	updated, ok := loopstate.LookupReplyOrigin(brain, "bot", "spaces/1/threads/2")
	if !ok || !reflect.DeepEqual([]string{"mail:1"}, updated["gated_refs"]) {
		t.Errorf("expected preserved gated_refs, got %#v (ok=%v)", updated, ok)
	}
	if _, ok := loopstate.LookupReplyOrigin(brain, "bot", "missing"); ok {
		t.Error("missing conversation should return false")
	}
}
