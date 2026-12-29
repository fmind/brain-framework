package runtime_test

import (
	"encoding/json/v2"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"github.com/fmind/brain-framework/v45/internal/config"
	"github.com/fmind/brain-framework/v45/internal/fsx"
	"github.com/fmind/brain-framework/v45/internal/records"
	"github.com/fmind/brain-framework/v45/internal/runtime"
	"github.com/fmind/brain-framework/v45/internal/state"
)

func TestRecordExecFailureDeadLetterMetadata(t *testing.T) {
	t.Parallel()
	if runtime.MaxEventFailuresBeforeDL != 3 {
		t.Fatalf("MaxEventFailuresBeforeDL = %d, want 3", runtime.MaxEventFailuresBeforeDL)
	}

	ctx := t.Context()
	dir := filepath.Join(t.TempDir(), "brain")
	if _, err := records.InitBrain(ctx, dir, "dlqlog", "DLQ log metadata test.", "43.0.0"); err != nil {
		t.Fatal(err)
	}
	script := filepath.Join(dir, "fail.sh")
	body := "#!/bin/sh\necho \"boom token=TOP_SECRET_12345678\" >&2\nexit 1\n"
	if err := os.WriteFile(script, []byte(body), 0o700); err != nil {
		t.Fatal(err)
	}
	bfYAML := `version: 27
name: dlqlog
timezone: UTC
loops:
  small:
    enabled: true
    run: ["` + script + `"]
  large:
    enabled: true
    run: ["` + script + `"]
`
	if err := os.WriteFile(filepath.Join(dir, "bf.yaml"), []byte(bfYAML), 0o600); err != nil {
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

	smallEvs := []state.Event{
		{Seq: 10, Kind: "item.added", Source: "feed"},
		{Seq: 12, Kind: "item.added", Source: "feed"},
		{Seq: 15, Kind: "item.added", Source: "feed"},
	}
	for i := range runtime.MaxEventFailuresBeforeDL {
		res := runtime.ExecuteLoop(ctx, store, cfg, cfg.Loops["small"], runtime.ExecOptions{
			Trigger: "event",
			Events:  smallEvs,
			Version: "43.0.0",
		})
		wantDL := i == runtime.MaxEventFailuresBeforeDL-1
		if res.DeadLetter != wantDL {
			t.Fatalf("small attempt %d: DeadLetter=%v, want %v", i+1, res.DeadLetter, wantDL)
		}
	}

	smallRows := readLoopFailedEntries(t, store.Abs(state.LogRel("small")))
	if len(smallRows) != 3 {
		t.Fatalf("expected 3 loop.failed rows for small, got %d", len(smallRows))
	}
	for i := range 2 {
		for _, k := range []string{"dead_lettered", "dead_letter_count", "event_seqs", "event_seqs_truncated"} {
			if _, ok := smallRows[i][k]; ok {
				t.Fatalf("non-DL row %d unexpectedly included %q: %+v", i, k, smallRows[i])
			}
		}
	}
	dlRow := smallRows[2]
	if dl, _ := dlRow["dead_lettered"].(bool); !dl {
		t.Fatalf("expected dead_lettered=true on DL row: %+v", dlRow)
	}
	if cnt := intFromJSON(t, dlRow["dead_letter_count"]); cnt != 3 {
		t.Fatalf("dead_letter_count = %d, want 3", cnt)
	}
	if got := intsFromJSON(t, dlRow["event_seqs"]); !slices.Equal(got, []int{10, 12, 15}) {
		t.Fatalf("event_seqs = %v, want [10 12 15]", got)
	}
	if _, ok := dlRow["event_seqs_truncated"]; ok {
		t.Fatalf("small batch must omit event_seqs_truncated: %+v", dlRow)
	}
	if rawErr, _ := dlRow["error"].(string); strings.Contains(rawErr, "TOP_SECRET_12345678") {
		t.Fatalf("DL row leaked secret in error: %q", rawErr)
	}

	// Bus loop.failed event must stay unchanged without dead-letter metadata.
	evRaw, err := os.ReadFile(store.Abs(state.EventsRel))
	if err != nil {
		t.Fatal(err)
	}
	for ln := range strings.SplitSeq(strings.TrimSpace(string(evRaw)), "\n") {
		if ln == "" || !strings.Contains(ln, `"loop.failed"`) {
			continue
		}
		var ev map[string]any
		if err := json.Unmarshal([]byte(ln), &ev); err != nil {
			t.Fatal(err)
		}
		data, _ := ev["data"].(map[string]any)
		for _, k := range []string{"dead_lettered", "dead_letter_count", "event_seqs", "event_seqs_truncated"} {
			if _, ok := data[k]; ok {
				t.Fatalf("bus loop.failed event unexpectedly included %q: %+v", k, data)
			}
		}
	}

	// >64 events caps event_seqs to 64 and sets event_seqs_truncated=true.
	largeEvs := make([]state.Event, 70)
	wantSeqs := make([]int, 64)
	for i := range largeEvs {
		largeEvs[i] = state.Event{Seq: 100 + i, Kind: "item.added", Source: "feed"}
		if i < 64 {
			wantSeqs[i] = 100 + i
		}
	}
	for range runtime.MaxEventFailuresBeforeDL {
		_ = runtime.ExecuteLoop(ctx, store, cfg, cfg.Loops["large"], runtime.ExecOptions{
			Trigger: "event",
			Events:  largeEvs,
			Version: "43.0.0",
		})
	}
	largeRows := readLoopFailedEntries(t, store.Abs(state.LogRel("large")))
	if len(largeRows) != 3 {
		t.Fatalf("expected 3 loop.failed rows for large, got %d", len(largeRows))
	}
	largeDL := largeRows[2]
	if dl, _ := largeDL["dead_lettered"].(bool); !dl {
		t.Fatalf("expected dead_lettered=true on large DL row: %+v", largeDL)
	}
	if cnt := intFromJSON(t, largeDL["dead_letter_count"]); cnt != 70 {
		t.Fatalf("large dead_letter_count = %d, want 70", cnt)
	}
	if got := intsFromJSON(t, largeDL["event_seqs"]); !slices.Equal(got, wantSeqs) {
		t.Fatalf("large event_seqs mismatch: len=%d first=%v last=%v", len(got), got[:min(3, len(got))], got[max(0, len(got)-3):])
	}
	if trunc, _ := largeDL["event_seqs_truncated"].(bool); !trunc {
		t.Fatalf("expected event_seqs_truncated=true on large DL row: %+v", largeDL)
	}

	// Confirm no extra files (such as .dlq.jsonl) appeared under .bf/state/.
	entries, err := os.ReadDir(store.Abs(state.StateDirRel))
	if err != nil {
		t.Fatal(err)
	}
	for _, e := range entries {
		if strings.Contains(e.Name(), "dlq") {
			t.Fatalf("unexpected DLQ file under .bf/state/: %s", e.Name())
		}
	}
	loopEntries, err := os.ReadDir(store.Abs(state.LoopsStateDirRel))
	if err != nil {
		t.Fatal(err)
	}
	for _, e := range loopEntries {
		if !strings.HasSuffix(e.Name(), ".json") {
			t.Fatalf("unexpected file under .bf/state/loops/: %s", e.Name())
		}
	}
}

func readLoopFailedEntries(t *testing.T, logPath string) []map[string]any {
	t.Helper()
	raw, err := os.ReadFile(logPath)
	if err != nil {
		t.Fatal(err)
	}
	var out []map[string]any
	for ln := range strings.SplitSeq(strings.TrimSpace(string(raw)), "\n") {
		if ln == "" {
			continue
		}
		var obj map[string]any
		if err := json.Unmarshal([]byte(ln), &obj); err != nil {
			t.Fatal(err)
		}
		if obj["message"] == "loop.failed" {
			out = append(out, obj)
		}
	}
	return out
}

func intFromJSON(t *testing.T, v any) int {
	t.Helper()
	switch n := v.(type) {
	case float64:
		return int(n)
	case int:
		return n
	case int64:
		return int(n)
	default:
		t.Fatalf("expected numeric JSON value, got %T (%v)", v, v)
		return 0
	}
}

func intsFromJSON(t *testing.T, v any) []int {
	t.Helper()
	arr, ok := v.([]any)
	if !ok {
		t.Fatalf("expected JSON array, got %T (%v)", v, v)
	}
	out := make([]int, len(arr))
	for i, item := range arr {
		out[i] = intFromJSON(t, item)
	}
	return out
}
