package runtime_test

import (
	"context"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/fmind/brain-framework/v41/internal/config"
	"github.com/fmind/brain-framework/v41/internal/fsx"
	"github.com/fmind/brain-framework/v41/internal/model"
	"github.com/fmind/brain-framework/v41/internal/records"
	"github.com/fmind/brain-framework/v41/internal/runtime"
	"github.com/fmind/brain-framework/v41/internal/state"
)

func TestRuntimeEmitOversizedStderrEnvAndRunSelectors(t *testing.T) {
	t.Parallel()
	ctx := t.Context()
	dir := filepath.Join(t.TempDir(), "brain")
	if _, err := records.InitBrain(ctx, dir, "rtx", "Runtime extra.", "41.0.0"); err != nil {
		t.Fatal(err)
	}
	emitter := filepath.Join(dir, "emit.sh")
	emitterSrc := "#!/bin/sh\necho '{\"id\":\"e1\",\"title\":\"Event 1\",\"added_refs\":[\"concepts/welcome.md\"]}'\npython3 -c 'import sys; sys.stderr.write(\"x\"*20000)'\n"
	if err := os.WriteFile(emitter, []byte(emitterSrc), 0o700); err != nil {
		t.Fatal(err)
	}
	bfYAML := `version: 24
name: rtx
timezone: UTC
groups:
  g:
    env:
      G_VAR: one
loops:
  em:
    group: g
    enabled: true
    run: ["` + emitter + `"]
    emit: em.done
    when: 1h
    env:
      L_VAR: two
    env_from: [MY_CUSTOM_FLAG]
  ev:
    enabled: true
    run: ["/bin/sh", "-c", "exit 0"]
    when:
      - event:
          kind: em.done
          source: em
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
	if r, err := runtime.RunLoops(ctx, store, cfg, runtime.RunOptions{All: true, DryRun: true}); err != nil || r.Ran != 2 {
		t.Fatalf("dry-run --all: %+v err=%v", r, err)
	}
	if r, err := runtime.RunLoops(ctx, store, cfg, runtime.RunOptions{Group: "g", DryRun: true}); err != nil || r.Ran != 1 {
		t.Fatalf("dry-run --group: %+v err=%v", r, err)
	}
	if r, err := runtime.RunLoops(ctx, store, cfg, runtime.RunOptions{Due: true, DryRun: true}); err != nil || r.Ran != 1 {
		t.Fatalf("dry-run --due: %+v err=%v", r, err)
	}

	res := runtime.ExecuteLoop(ctx, store, cfg, cfg.Loops["em"], runtime.ExecOptions{
		Trigger: "event",
		Events:  []state.Event{{Seq: 1, Kind: "seed", Source: "cli", Data: map[string]any{"added_refs": []any{"concepts/welcome.md"}}}},
		Version: "41.0.0",
	})
	if !res.OK || res.Summary["emitted"] != 1 {
		t.Fatalf("emit loop: %+v", res)
	}
	_, _ = state.UpdateLoopState(store, "ev", nil, func(st *state.LoopState) { st.Status = "failed"; st.ConsecutiveFailures = 1 })
	if r, err := runtime.RunLoops(ctx, store, cfg, runtime.RunOptions{Failed: true}); err != nil || r.Ran != 1 {
		t.Fatalf("run --failed: %+v err=%v", r, err)
	}

	lp := cfg.Loops["em"]
	lp.View = "pub"
	sc := config.ScheduleTrigger{Name: "hourly"}
	env, _, err := runtime.BuildLoopEnv(store, cfg, lp, "r1", "schedule", "2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z", &sc, nil)
	if err != nil {
		t.Fatal(err)
	}
	joined := strings.Join(env, "\n")
	if !strings.Contains(joined, "BF_VIEW=pub") || !strings.Contains(joined, "BF_SCHEDULE=hourly") {
		t.Fatalf("missing BF_VIEW/BF_SCHEDULE in env: %s", joined)
	}

	wctx, cancel := context.WithCancel(ctx)
	snapCh := make(chan runtime.WatchSnapshot, 4)
	doneCh := make(chan int, 1)
	go func() {
		code, _ := runtime.Watch(wctx, store, cfg, runtime.WatchOptions{
			Version:   "41.0.0",
			NoSignals: true,
			OnSnapshot: func(s runtime.WatchSnapshot) {
				select {
				case snapCh <- s:
				default:
				}
			},
		})
		doneCh <- code
	}()
	snap := <-snapCh
	if snap.Brain != cfg.Name {
		t.Fatalf("unexpected initial watch snapshot: %+v", snap)
	}
	if err := os.WriteFile(store.Abs("concepts/watchme.md"), []byte("# Watch Me\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	bus := state.NewEventBus(store)
	if _, _, err := bus.EmitBatch("em", []state.EventEntry{{Kind: "em.done", Data: map[string]any{"id": "w1"}}}, state.EmitOptions{}); err != nil {
		t.Fatalf("EmitBatch: %v", err)
	}
	deadline := time.Now().Add(3 * time.Second)
	built := false
	for time.Now().Before(deadline) {
		if raw, err := os.ReadFile(store.Abs(model.NotesFile)); err == nil && strings.Contains(string(raw), "concepts/watchme.md") {
			built = true
			break
		}
		time.Sleep(25 * time.Millisecond)
	}
	cancel()
	<-doneCh
	if !built {
		t.Fatal("expected watch to build concepts/watchme.md into memories/_notes.jsonl")
	}
}

func TestRuntimeDotEnvScopeIsolatedHomePlaceholdersAndNumericWhere(t *testing.T) {
	ctx := t.Context()
	dir := filepath.Join(t.TempDir(), "brain")
	if _, err := records.InitBrain(ctx, dir, "rtsec", "Runtime security.", "41.0.0"); err != nil {
		t.Fatal(err)
	}
	script := filepath.Join(dir, "check.sh")
	scriptSrc := "#!/bin/sh\nexec python3 -c 'import json, os, sys; print(json.dumps({\"arg1\": sys.argv[1], \"arg2\": sys.argv[2], \"bf_events\": os.environ.get(\"BF_EVENTS\", \"\"), \"stdin\": sys.stdin.read()}))' \"$1\" \"$2\"\n"
	if err := os.WriteFile(script, []byte(scriptSrc), 0o700); err != nil {
		t.Fatal(err)
	}
	bfYAML := `version: 24
name: rtsec
timezone: UTC
loops:
  sec:
    enabled: true
    home: isolated
    run: ["` + script + `", "{{brain}}", "{{loop}}"]
    env_from: [ALLOWED_KEY]
`
	if err := os.WriteFile(filepath.Join(dir, "bf.yaml"), []byte(bfYAML), 0o600); err != nil {
		t.Fatal(err)
	}
	allowedVal := "val_" + "allowed_9999"
	unlistedVal := "val_" + "unlisted_9999"
	dotEnv := "ALLOWED_KEY=" + allowedVal + "\nUNLISTED_KEY=" + unlistedVal + "\n"
	if err := os.WriteFile(filepath.Join(dir, ".env"), []byte(dotEnv), 0o600); err != nil {
		t.Fatal(err)
	}
	t.Setenv("XDG_RUNTIME_DIR", "/tmp/should-be-stripped")
	t.Setenv("TMPDIR", "/tmp/should-be-replaced")

	store, err := fsx.OpenStore(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = store.Close() }()
	cfg, err := config.Load(store)
	if err != nil {
		t.Fatal(err)
	}
	lp := cfg.Loops["sec"]
	env, _, err := runtime.BuildLoopEnv(store, cfg, lp, "r1", "manual", "2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z", nil, nil)
	if err != nil {
		t.Fatalf("BuildLoopEnv: %v", err)
	}
	envJoined := strings.Join(env, "\n")
	if !strings.Contains(envJoined, "ALLOWED_KEY="+allowedVal) {
		t.Fatalf("missing allowlisted .env key")
	}
	if strings.Contains(envJoined, "UNLISTED_KEY=") {
		t.Fatalf("unlisted .env key leaked into env")
	}
	homeDir := store.Abs(state.LoopDirRel("sec") + "/home")
	for _, want := range []string{
		"HOME=" + homeDir,
		"XDG_CONFIG_HOME=" + homeDir + "/config",
		"XDG_CACHE_HOME=" + homeDir + "/cache",
		"XDG_DATA_HOME=" + homeDir + "/data",
		"XDG_STATE_HOME=" + homeDir + "/state",
		"TMPDIR=" + homeDir + "/tmp",
	} {
		if !strings.Contains(envJoined, want) {
			t.Fatalf("missing isolated env %q in:\n%s", want, envJoined)
		}
	}
	if strings.Contains(envJoined, "XDG_RUNTIME_DIR=") {
		t.Fatalf("XDG_RUNTIME_DIR was not stripped for home: isolated")
	}

	// ExecuteLoop expands placeholders in argv[1:] and pipes events via stdin JSONL without BF_EVENTS.
	res := runtime.ExecuteLoop(ctx, store, cfg, lp, runtime.ExecOptions{
		Trigger: "event",
		Events:  []state.Event{{Seq: 7, Kind: "ev.test", Source: "cli", Data: map[string]any{"n": int64(42)}}},
		Version: "41.0.0",
	})
	if !res.OK {
		t.Fatalf("ExecuteLoop failed: %+v", res)
	}
	if res.Summary["arg1"] != store.RootPath() || res.Summary["arg2"] != "sec" {
		t.Fatalf("placeholder expansion mismatch: %+v", res.Summary)
	}
	if res.Summary["bf_events"] != "" {
		t.Fatalf("BF_EVENTS must not be set: %+v", res.Summary)
	}
	if stdinVal, _ := res.Summary["stdin"].(string); !strings.Contains(stdinVal, `"ev.test"`) {
		t.Fatalf("event JSONL not piped on stdin: %+v", res.Summary)
	}

	// Insecure .env (0644) and malformed .env fail closed when BuildLoopEnv reloads DotEnv.
	cfgReload := *cfg
	cfgReload.DotEnv = nil
	if err := os.Chmod(filepath.Join(dir, ".env"), 0o644); err != nil {
		t.Fatal(err)
	}
	if _, _, err := runtime.BuildLoopEnv(store, &cfgReload, lp, "r2", "manual", "", "", nil, nil); err == nil {
		t.Fatal("expected insecure 0644 .env to fail closed")
	}
	if err := os.Chmod(filepath.Join(dir, ".env"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, ".env"), []byte("INVALID LINE\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, _, err := runtime.BuildLoopEnv(store, &cfgReload, lp, "r3", "manual", "", "", nil, nil); err == nil {
		t.Fatal("expected malformed .env to fail closed")
	}

	// Verify BF_EVENT and BF_BRAIN_NAME are retired.
	if strings.Contains(envJoined, "\nBF_EVENT=") || strings.Contains(envJoined, "\nBF_BRAIN_NAME=") {
		t.Fatalf("retired BF_EVENT or BF_BRAIN_NAME leaked:\n%s", envJoined)
	}
	// Numeric where: comparison matches int64 against float64.
	trig := config.EventTrigger{
		Kind: "num.ev",
		Where: map[string]config.EventPredicate{
			"data.count": {Kind: "eq", Value: float64(1_000_000)},
		},
	}
	ev := state.Event{Seq: 1, Kind: "num.ev", Source: "src", Data: map[string]any{"count": int64(1_000_000)}}
	if !runtime.EventMatchesTrigger(ev, "other", trig) {
		t.Fatal("expected int64(1_000_000) to equal float64(1_000_000)")
	}
}
