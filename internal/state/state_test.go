package state_test

import (
	"encoding/json/v2"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/fmind/brain-framework/v45/internal/fsx"
	"github.com/fmind/brain-framework/v45/internal/model"
	"github.com/fmind/brain-framework/v45/internal/state"
)

func openTempStore(t *testing.T) *fsx.Store {
	t.Helper()
	dir := filepath.Join(t.TempDir(), "brain")
	if err := os.MkdirAll(dir, 0o700); err != nil {
		t.Fatal(err)
	}
	st, err := fsx.OpenStore(dir)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = st.Close() })
	return st
}

func TestNestedLoopStatePauseResetAndLocking(t *testing.T) {
	t.Parallel()
	store := openTempStore(t)

	// Concurrent atomic increments serialized by state-<name>.lock.
	var wg sync.WaitGroup
	for range 10 {
		wg.Go(func() {
			if _, err := state.UpdateLoopState(store, "sync", nil, func(st *state.LoopState) {
				st.Runs++
			}); err != nil {
				t.Errorf("UpdateLoopState: %v", err)
			}
		})
	}
	wg.Wait()

	// Verify nested path and 0600 permissions.
	info, err := os.Stat(store.Abs(state.LoopStateRel("sync")))
	if err != nil {
		t.Fatalf("missing nested state file: %v", err)
	}
	if info.Mode().Perm() != 0o600 {
		t.Fatalf("state mode = %o, want 0600", info.Mode().Perm())
	}
	st, err := state.ReadLoopState(store, "sync")
	if err != nil || st == nil || st.Runs != 10 {
		t.Fatalf("got state=%+v err=%v, want runs=10", st, err)
	}

	// Summary compaction and secret redaction.
	secret := "sk_" + "live_SUPERSECRET123456789"
	big := strings.Repeat("x", 6000)
	if _, err := state.UpdateLoopState(store, "sync", []string{secret}, func(s *state.LoopState) {
		s.LastRun = state.RunSummary{
			OK:      new(true),
			Records: new(3),
			Extra:   map[string]any{"blob": big, "tok": secret},
		}
		s.Error = "failed with " + secret
		s.Status = "failed"
		s.ConsecutiveFailures = 2
		s.DeadLettered = 1
	}); err != nil {
		t.Fatal(err)
	}
	st, err = state.ReadLoopState(store, "sync")
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(st.Error, secret) {
		t.Fatalf("error leaked secret: %q", st.Error)
	}
	if !st.LastRun.Truncated || st.LastRun.Records == nil || *st.LastRun.Records != 3 {
		t.Fatalf("unexpected compact summary: %+v", st.LastRun)
	}

	// Pause with future expiry and resume.
	now := time.Now().UTC()
	if err := state.PauseLoops(store, []string{"sync"}, now.Add(time.Hour)); err != nil {
		t.Fatal(err)
	}
	st, err = state.ReadLoopState(store, "sync")
	if err != nil || !st.IsPaused(now) {
		t.Fatalf("expected paused loop, got %+v err=%v", st, err)
	}
	if st.IsPaused(now.Add(2 * time.Hour)) {
		t.Fatal("expected pause to expire after paused_until")
	}

	// Reset --errors preserves runs, pause, and event_seq.
	if err := state.ResetLoops(store, []string{"sync"}, true); err != nil {
		t.Fatal(err)
	}
	st, err = state.ReadLoopState(store, "sync")
	if err != nil || st.Status != "idle" || st.ConsecutiveFailures != 0 || st.DeadLettered != 0 || st.Runs != 10 || !st.Paused {
		t.Fatalf("unexpected state after --errors reset: %+v err=%v", st, err)
	}

	if err := state.ResumeLoops(store, []string{"sync"}); err != nil {
		t.Fatal(err)
	}
	st, err = state.ReadLoopState(store, "sync")
	if err != nil || st.Paused {
		t.Fatalf("expected unpaused after resume: %+v err=%v", st, err)
	}

	// Full reset clears runs and anchors at latest event seq.
	bus := state.NewEventBus(store)
	if _, _, err := bus.EmitBatch("cli", []state.EventEntry{{Kind: "item.added", Data: map[string]any{"id": "1"}}}, state.EmitOptions{Dedupe: true}); err != nil {
		t.Fatal(err)
	}
	if err := state.ResetLoops(store, []string{"sync"}, false); err != nil {
		t.Fatal(err)
	}
	st, err = state.ReadLoopState(store, "sync")
	if err != nil || st.Runs != 0 || st.EventSeq != 1 {
		t.Fatalf("unexpected state after full reset: %+v err=%v", st, err)
	}
}

func TestOrphansAndStderrLogging(t *testing.T) {
	t.Parallel()
	store := openTempStore(t)

	// Create active loop "keep" and orphan "gone" across state/dir/log/locks.
	if err := state.SaveLoopState(store, state.DefaultLoopState("keep", 0), nil, false); err != nil {
		t.Fatal(err)
	}
	if err := state.SaveLoopState(store, state.DefaultLoopState("gone", 0), nil, false); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(store.Abs(state.LoopDirRel("gone")), 0o700); err != nil {
		t.Fatal(err)
	}
	secret := "tok_secret_ABCDEF123456"
	state.AppendLoopStderr(store, "gone", "run-1", []byte(`{"level":"error","message":"boom `+secret+`"}`), []string{secret})
	state.AppendLoopStderr(store, "keep", "run-2", []byte("plain stderr "+secret), []string{secret})

	logBytes, err := os.ReadFile(store.Abs(state.LogRel("keep")))
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(logBytes), secret) || !strings.Contains(string(logBytes), "plain stderr") {
		t.Fatalf("unexpected log content: %s", logBytes)
	}

	known := map[string]bool{"keep": true}
	knownViews := map[string]bool{"pub": true}
	// Static unified locks and active view-<name>.lock must NOT be flagged as orphans.
	for _, lockName := range []string{"corpus.lock", "watch.lock", "events.lock", "view-pub.lock", "view-stale.lock"} {
		if err := os.MkdirAll(store.Abs(".bf/locks"), 0o700); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(store.Abs(".bf/locks/"+lockName), nil, 0o600); err != nil {
			t.Fatal(err)
		}
	}
	orphans := state.ListOrphans(store, known, nil, knownViews)
	if len(orphans.States) != 1 || orphans.States[0] != "gone" || len(orphans.Dirs) != 1 || orphans.Dirs[0] != "gone" || len(orphans.Logs) != 1 || orphans.Logs[0] != "gone" {
		t.Fatalf("unexpected orphans: %+v", orphans)
	}
	if len(orphans.Locks) != 3 || orphans.Locks[0] != "log-gone.lock" || orphans.Locks[1] != "state-gone.lock" || orphans.Locks[2] != "view-stale.lock" {
		t.Fatalf("unexpected lock orphans: %+v", orphans.Locks)
	}
	pruned, err := state.PruneOrphans(store, known, nil, knownViews, false)
	if err != nil || pruned.Total() < 4 {
		t.Fatalf("unexpected pruned: %+v err=%v", pruned, err)
	}
	if _, err := os.Stat(store.Abs(state.LoopsStateDirRel)); err != nil {
		t.Fatalf("prune removed nested loops directory: %v", err)
	}
}

func TestEventBusDedupeTailHealAndListVisibility(t *testing.T) {
	t.Parallel()
	store := openTempStore(t)
	bus := state.NewEventBus(store)

	evs, deduped, err := bus.EmitBatch("feed", []state.EventEntry{
		{Kind: "item.added", Data: map[string]any{"id": "a"}},
		{Kind: "item.added", Data: map[string]any{"id": "a"}},
		{Kind: "item.added", Data: map[string]any{"id": "b"}},
	}, state.EmitOptions{Dedupe: true})
	if err != nil || !deduped || len(evs) != 2 || evs[0].Seq != 1 || evs[1].Seq != 2 {
		t.Fatalf("emit batch: evs=%+v deduped=%v err=%v", evs, deduped, err)
	}

	// Enable rolling cache and verify dedupe across emits.
	bus.EnableDedupeCache()
	evs, deduped, err = bus.EmitBatch("feed", []state.EventEntry{
		{Kind: "item.added", Data: map[string]any{"id": "a"}},
	}, state.EmitOptions{Dedupe: true, ReturnExisting: true})
	if err != nil || !deduped || len(evs) != 1 || evs[0].Seq != 1 {
		t.Fatalf("cached dedupe: evs=%+v deduped=%v err=%v", evs, deduped, err)
	}

	// External process append must refresh EventBus dedupe cache via (ino, size).
	extBus := state.NewEventBus(store)
	if _, _, err := extBus.EmitBatch("feed", []state.EventEntry{
		{Kind: "item.added", Data: map[string]any{"id": "ext"}},
	}, state.EmitOptions{Dedupe: true}); err != nil {
		t.Fatal(err)
	}
	extEvs, extDeduped, err := bus.EmitBatch("feed", []state.EventEntry{
		{Kind: "item.added", Data: map[string]any{"id": "ext"}},
	}, state.EmitOptions{Dedupe: true, ReturnExisting: true})
	if err != nil || !extDeduped || len(extEvs) != 1 {
		t.Fatalf("stale dedupeCache missed external append: evs=%+v deduped=%v err=%v", extEvs, extDeduped, err)
	}

	// Emit internal notes.built event and verify default hiding vs explicit --kind.
	if _, _, err := bus.EmitBatch("bf", []state.EventEntry{
		{Kind: "notes.built", Data: map[string]any{"built": 1}},
	}, state.EmitOptions{}); err != nil {
		t.Fatal(err)
	}
	listed, err := state.ListEvents(store, "test", state.ListEventsOptions{Limit: 10})
	if err != nil || listed.Total == nil || *listed.Total != 3 || listed.ExcludedEvents != 1 {
		t.Fatalf("default list should hide notes.built: %+v err=%v", listed, err)
	}
	explicit, err := state.ListEvents(store, "test", state.ListEventsOptions{Kind: "notes.built", Limit: 10})
	if err != nil || explicit.Total == nil || *explicit.Total != 1 || explicit.Items[0].Kind != "notes.built" {
		t.Fatalf("explicit kind list: %+v err=%v", explicit, err)
	}
	// Truncated list omits total; untruncated empty list keeps "total":0.
	truncEv, err := state.ListEvents(store, "test", state.ListEventsOptions{Limit: 2})
	if err != nil || !truncEv.Truncated || truncEv.Total != nil || truncEv.Count != 2 {
		t.Fatalf("truncated ListEvents: %+v err=%v", truncEv, err)
	}
	truncRaw, err := json.Marshal(truncEv)
	if err != nil || strings.Contains(string(truncRaw), `"total"`) {
		t.Fatalf("truncated ListEvents JSON must omit total: %s err=%v", truncRaw, err)
	}
	emptyStore := openTempStore(t)
	emptyEv, err := state.ListEvents(emptyStore, "empty", state.ListEventsOptions{Limit: 2})
	if err != nil || emptyEv.Truncated || emptyEv.Total == nil || *emptyEv.Total != 0 {
		t.Fatalf("empty ListEvents: %+v err=%v", emptyEv, err)
	}
	emptyRaw, err := json.Marshal(emptyEv)
	if err != nil || !strings.Contains(string(emptyRaw), `"total":0`) {
		t.Fatalf("empty ListEvents JSON must include total:0: %s err=%v", emptyRaw, err)
	}

	// Inject corrupt partial tail and verify EmitOutputEvents heals and continues seq.
	f, err := os.OpenFile(store.Abs(state.EventsRel), os.O_WRONLY|os.O_APPEND, 0o600)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := f.WriteString("{corrupt"); err != nil {
		_ = f.Close()
		t.Fatal(err)
	}
	_ = f.Close()

	n, err := bus.EmitOutputEvents("feed", "item.added", []byte(`{"id":"c"}`+"\n"), nil)
	if err != nil || n != 1 {
		t.Fatalf("EmitOutputEvents: n=%d err=%v", n, err)
	}
	first, latest, err := state.EventBounds(store)
	if err != nil || first != 1 || latest != 5 {
		t.Fatalf("bounds = (%d, %d) err=%v, want (1, 5)", first, latest, err)
	}
}

func TestLogsEffectiveTimeMergeRedactAndTypeMismatchFallbacks(t *testing.T) {
	t.Parallel()
	dir := t.TempDir()
	store, err := fsx.OpenStore(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = store.Close() }()

	// 1. Legacy ended/started timestamps sort cleanly across multi-loop ReadLogs with --limit.
	if err := os.MkdirAll(store.Abs(state.LogsDirRel), 0o700); err != nil {
		t.Fatal(err)
	}
	logA := `{"ended":"2026-10-01T10:00:00Z","loop":"a","message":"old-a"}` + "\n" +
		`{"ended":"2026-10-03T10:00:00Z","loop":"a","message":"newest-a"}` + "\n"
	logB := `{"time":"2026-10-02T10:00:00Z","loop":"b","message":"mid-b"}` + "\n"
	if err := os.WriteFile(store.Abs(state.LogRel("a")), []byte(logA), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(store.Abs(state.LogRel("b")), []byte(logB), 0o600); err != nil {
		t.Fatal(err)
	}
	res, err := state.ReadLogs(store, "testbrain", state.LogsOptions{Limit: 2})
	if err != nil {
		t.Fatalf("ReadLogs: %v", err)
	}
	if len(res.Items) != 2 || res.Items[0].Message != "mid-b" || res.Items[1].Message != "newest-a" {
		t.Fatalf("unexpected effective-time multi merge: %+v", res.Items)
	}

	// 2. LogEntry.Redact redacts secrets across ALL string fields.
	sec := "SUPER_SECRET_TOKEN_987654"
	red := model.NewRedactor([]string{sec})
	entry := state.LogEntry{
		Time:     "2026-10-01T00:00:00Z " + sec,
		Ended:    sec,
		Started:  sec,
		Loop:     "lp-" + sec,
		Run:      "run-" + sec,
		RunID:    "rid-" + sec,
		Severity: "INFO-" + sec,
		Trigger:  "trig-" + sec,
		Message:  "msg-" + sec,
		Error:    "err-" + sec,
		Stderr:   "stderr-" + sec,
	}
	safe := entry.Redact(red)
	encodedSafe, err := model.EncodeJSON(safe)
	if err != nil {
		t.Fatalf("EncodeJSON redacted LogEntry: %v", err)
	}
	if strings.Contains(string(encodedSafe), sec) {
		t.Fatalf("LogEntry.Redact leaked secret: %s", encodedSafe)
	}

	// 3. DecodeLogEntry fallback preserves Extra, Summary, non-string error, and IsError()=true.
	rawLog := []byte(`{"time":"2026-10-04T00:00:00Z","severity":"INFO","message":"upstream failed","error":{"code":502},"duration_ms":12.5,"request_id":"r1","dead_lettered":true,"dead_letter_count":2,"event_seqs":[1,2],"summary":{"added":3,"notes":["concepts/a.md"]}}`)
	decoded, err := state.DecodeLogEntry(rawLog, "test.jsonl")
	if err != nil {
		t.Fatalf("DecodeLogEntry fallback: %v", err)
	}
	if !decoded.IsError() {
		t.Fatalf("expected IsError()=true for object error payload: %+v", decoded)
	}
	if decoded.Extra["request_id"] != "r1" || decoded.Extra["duration_ms"] != 12.5 {
		t.Fatalf("fallback dropped Extra fields: %+v", decoded.Extra)
	}
	if !decoded.DeadLettered || decoded.DeadLetterCount == nil || *decoded.DeadLetterCount != 2 || len(decoded.EventSeqs) != 2 {
		t.Fatalf("fallback dropped dead-letter fields: %+v", decoded)
	}
	if decoded.Summary == nil || decoded.Summary.Added == nil || *decoded.Summary.Added != 3 {
		t.Fatalf("fallback dropped valid Summary counter: %+v", decoded.Summary)
	}
	encDecoded, err := model.EncodeJSON(decoded)
	if err != nil {
		t.Fatalf("EncodeJSON fallback LogEntry failed: %v", err)
	}
	if !strings.Contains(string(encDecoded), `"code":502`) || !strings.Contains(string(encDecoded), `"duration_ms":12.5`) || !strings.Contains(string(encDecoded), `"request_id":"r1"`) {
		t.Fatalf("EncodeJSON fallback LogEntry omitted Extra fields: %s", encDecoded)
	}

	// 4. ParseRunSummary fallback preserves valid counters and mismatched/unknown keys.
	sum, err := state.ParseRunSummary([]byte(`{"added":3,"notes":["concepts/a.md"],"custom":"ok"}`), "lp", nil)
	if err != nil {
		t.Fatalf("ParseRunSummary fallback: %v", err)
	}
	if !sum.HasCorpusChange() || sum.Added == nil || *sum.Added != 3 || sum.Extra["custom"] != "ok" {
		t.Fatalf("ParseRunSummary lost fields: %+v", sum)
	}
	encSum, err := model.EncodeJSON(sum)
	if err != nil {
		t.Fatalf("EncodeJSON fallback RunSummary failed: %v", err)
	}
	if !strings.Contains(string(encSum), `"added":3`) || !strings.Contains(string(encSum), `"concepts/a.md"`) || !strings.Contains(string(encSum), `"custom":"ok"`) {
		t.Fatalf("EncodeJSON fallback RunSummary omitted fields: %s", encSum)
	}

	// 5. ReadLogs backfill clears colliding non-string/null "loop" in Extra so JSON encoding succeeds.
	weirdLog := `{"time":"2026-10-05T00:00:00Z","loop":123,"message":"tick"}` + "\n" +
		`{"time":"2026-10-05T00:01:00Z","loop":null,"error":{"code":502}}` + "\n"
	if err := os.WriteFile(store.Abs(state.LogRel("weird")), []byte(weirdLog), 0o600); err != nil {
		t.Fatal(err)
	}
	weirdRes, err := state.ReadLogs(store, "testbrain", state.LogsOptions{Loop: "weird"})
	if err != nil || len(weirdRes.Items) != 2 {
		t.Fatalf("ReadLogs weird: %+v err=%v", weirdRes, err)
	}
	if encWeird, err := model.EncodeJSON(weirdRes); err != nil {
		t.Fatalf("EncodeJSON ReadLogs with non-string loop failed: %v", err)
	} else if !strings.Contains(string(encWeird), `"loop":"weird"`) || !strings.Contains(string(encWeird), `"code":502`) {
		t.Fatalf("unexpected encoded weird logs: %s", encWeird)
	}
}
