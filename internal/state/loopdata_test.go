package state_test

import (
	"testing"
	"time"

	"github.com/fmind/brain-framework/v45/internal/fsx"
	"github.com/fmind/brain-framework/v45/internal/state"
)

func TestSeenDecideCooldownOps(t *testing.T) {
	t.Parallel()
	store, err := fsx.OpenStore(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = store.Close() }()

	now := time.Date(2026, 12, 28, 12, 0, 0, 0, time.UTC)

	// Seen: add (dry-run and real), list, check (hit, hash mismatch, expired).
	if res, err := state.SeenOp(store, "b", "demo", state.SeenOptions{AddRefs: []string{"r1"}, Hash: "h1", DryRun: true, Now: now}); err != nil || res.Added != 1 {
		t.Fatalf("seen dry-run: %+v err=%v", res, err)
	}
	if res, err := state.SeenOp(store, "b", "demo", state.SeenOptions{CheckRef: "r1", Now: now}); err != nil || res.Found {
		t.Fatalf("dry-run should not persist: %+v err=%v", res, err)
	}
	if res, err := state.SeenOp(store, "b", "demo", state.SeenOptions{AddRefs: []string{"r1", "r2"}, Hash: "h1", Now: now}); err != nil || res.Count != 2 {
		t.Fatalf("seen add: %+v err=%v", res, err)
	}
	if res, err := state.SeenOp(store, "b", "demo", state.SeenOptions{CheckRef: "r1", Hash: "h1", Now: now}); err != nil || !res.Found || !res.OK {
		t.Fatalf("seen check hit: %+v err=%v", res, err)
	}
	if res, err := state.SeenOp(store, "b", "demo", state.SeenOptions{CheckRef: "r1", Hash: "other", Now: now}); err != nil || res.Found || res.OK {
		t.Fatalf("seen check hash mismatch: %+v err=%v", res, err)
	}
	if res, err := state.SeenOp(store, "b", "demo", state.SeenOptions{CheckRef: "r1", TTL: time.Hour, Now: now.Add(2 * time.Hour)}); err != nil || res.Found {
		t.Fatalf("seen expired should miss: %+v err=%v", res, err)
	}
	if res, err := state.SeenOp(store, "b", "demo", state.SeenOptions{Now: now}); err != nil || res.Count != 2 {
		t.Fatalf("seen list: %+v err=%v", res, err)
	}
	if _, err := state.SeenOp(store, "b", "demo", state.SeenOptions{AddRefs: []string{"r1"}, CheckRef: "r1"}); err == nil {
		t.Error("seen --check + --add should fail")
	}

	// Decide: ignore, snooze (valid/expired/missing), ref match, unignore.
	if _, err := state.DecideOp(store, "b", "demo", state.DecideOptions{Action: "snooze", Key: "k1", Now: now}); err == nil {
		t.Error("snooze without until should fail")
	}
	if _, err := state.DecideOp(store, "b", "demo", state.DecideOptions{Action: "snooze", Key: "k1", Until: now.Add(-time.Hour).Format(time.RFC3339), Now: now}); err == nil {
		t.Error("past snooze should fail")
	}
	if _, err := state.DecideOp(store, "b", "demo", state.DecideOptions{Action: "ignore", Key: "k1", Ref: "item:9", Reason: "noisy", Now: now}); err != nil {
		t.Fatalf("decide ignore: %v", err)
	}
	if _, err := state.DecideOp(store, "b", "demo", state.DecideOptions{Action: "snooze", Key: "k2", Until: "24h", Now: now}); err != nil {
		t.Fatalf("decide snooze duration: %v", err)
	}
	if res, err := state.DecideOp(store, "b", "demo", state.DecideOptions{CheckKey: "k2", Now: now.Add(12 * time.Hour)}); err != nil || !res.Suppressed {
		t.Fatalf("active duration snooze should suppress: %+v err=%v", res, err)
	}
	if _, err := state.DecideOp(store, "b", "demo", state.DecideOptions{Action: "snooze", Key: "k3", Until: now.Add(24 * time.Hour).Format(time.RFC3339), Now: now}); err != nil {
		t.Fatalf("decide snooze RFC3339: %v", err)
	}
	if res, err := state.DecideOp(store, "b", "demo", state.DecideOptions{CheckKey: "item:9", Now: now}); err != nil || !res.Suppressed {
		t.Fatalf("decide check by ref: %+v err=%v", res, err)
	}
	if res, err := state.DecideOp(store, "b", "demo", state.DecideOptions{CheckKey: "k2", Now: now.Add(48 * time.Hour)}); err != nil || res.Suppressed {
		t.Fatalf("expired snooze should not suppress: %+v err=%v", res, err)
	}
	if res, err := state.DecideOp(store, "b", "demo", state.DecideOptions{Action: "unignore", Key: "k1", Now: now}); err != nil || res.Count != 2 {
		t.Fatalf("decide unignore: %+v err=%v", res, err)
	}
	if res, err := state.DecideOp(store, "b", "demo", state.DecideOptions{Now: now}); err != nil || res.Count != 2 {
		t.Fatalf("decide list: %+v err=%v", res, err)
	}

	// Cooldown: set, check active, check elapsed, list.
	if _, err := state.CooldownOp(store, "b", "demo", state.CooldownOptions{SetKeys: []string{"c1"}, Now: now}); err != nil {
		t.Fatalf("cooldown set: %v", err)
	}
	if _, err := state.CooldownOp(store, "b", "demo", state.CooldownOptions{CheckKey: "c1", Now: now}); err == nil {
		t.Error("cooldown check without window should fail")
	}
	if res, err := state.CooldownOp(store, "b", "demo", state.CooldownOptions{CheckKey: "c1", Window: time.Hour, Now: now.Add(30 * time.Minute)}); err != nil || !res.Active || !res.OK {
		t.Fatalf("cooldown check active: %+v err=%v", res, err)
	}
	if res, err := state.CooldownOp(store, "b", "demo", state.CooldownOptions{CheckKey: "c1", Window: time.Hour, Now: now.Add(2 * time.Hour)}); err != nil || res.Active || res.OK {
		t.Fatalf("cooldown check elapsed: %+v err=%v", res, err)
	}
	if res, err := state.CooldownOp(store, "b", "demo", state.CooldownOptions{Now: now}); err != nil || res.Count != 1 {
		t.Fatalf("cooldown list: %+v err=%v", res, err)
	}
}
