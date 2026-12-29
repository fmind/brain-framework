package tui

import (
	"context"
	"time"

	"github.com/fmind/brain-framework/v45/internal/config"
	"github.com/fmind/brain-framework/v45/internal/fsx"
	"github.com/fmind/brain-framework/v45/internal/health"
	"github.com/fmind/brain-framework/v45/internal/runtime"
	"github.com/fmind/brain-framework/v45/internal/state"
)

const (
	defaultTailLimit = 300
	loadTimeout      = 5 * time.Second
)

// SnapshotSource loads a strictly read-only CockpitSnapshot.
type SnapshotSource func(ctx context.Context, watchSnap *runtime.WatchSnapshot) (CockpitSnapshot, error)

// NewWatchSource builds a read-only snapshot loader attached to an active bf watch store.
// When watchSnap supplies a reloaded Config, it is used so live bf.yaml edits appear immediately.
func NewWatchSource(store *fsx.Store, cfg *config.Config, insideBrain bool) SnapshotSource {
	return func(ctx context.Context, watchSnap *runtime.WatchSnapshot) (CockpitSnapshot, error) {
		activeCfg := cfg
		now := time.Now().UTC()
		if watchSnap != nil {
			if watchSnap.Config != nil {
				activeCfg = watchSnap.Config
			}
			if !watchSnap.Time.IsZero() {
				now = watchSnap.Time.UTC()
			}
		}
		return loadBrainSnapshot(ctx, store, activeCfg, insideBrain, watchSnap, health.StatusOptions{}, now)
	}
}

// NewStatusSource builds a strictly read-only polling loader for bf status --every.
// Each refresh opens and immediately closes a fresh store handle so external edits are visible.
func NewStatusSource(openFn func() (*fsx.Store, *config.Config, bool, error), statusOpts health.StatusOptions) SnapshotSource {
	return func(ctx context.Context, _ *runtime.WatchSnapshot) (CockpitSnapshot, error) {
		store, cfg, insideBrain, err := openFn()
		if err != nil {
			return CockpitSnapshot{}, err
		}
		defer func() { _ = store.Close() }()
		return loadBrainSnapshot(ctx, store, cfg, insideBrain, nil, statusOpts, time.Now().UTC())
	}
}

func loadBrainSnapshot(
	ctx context.Context,
	store *fsx.Store,
	cfg *config.Config,
	insideBrain bool,
	watchSnap *runtime.WatchSnapshot,
	statusOpts health.StatusOptions,
	now time.Time,
) (CockpitSnapshot, error) {
	st, err := health.Status(ctx, store, cfg, health.StatusOptions{
		Loops:        true,
		InsideBrain:  insideBrain,
		MinFailures:  statusOpts.MinFailures,
		FailureGrace: statusOpts.FailureGrace,
		Now:          now,
	})
	if err != nil {
		return CockpitSnapshot{}, err
	}
	evs, err := state.ListEvents(store, cfg.Name, state.ListEventsOptions{Limit: defaultTailLimit})
	if err != nil {
		evs = state.ListEventsResult{}
	}
	logsRes, err := state.ReadLogs(store, cfg.Name, state.LogsOptions{Limit: defaultTailLimit, Now: now})
	if err != nil {
		logsRes = state.LogsResult{}
	}
	return BuildSnapshot(st, evs, logsRes, watchSnap, now), nil
}
