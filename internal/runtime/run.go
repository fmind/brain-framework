package runtime

import (
	"context"
	"fmt"
	"path"
	"slices"
	"strings"
	"sync"
	"time"

	"github.com/fmind/brain-framework/v41/internal/config"
	"github.com/fmind/brain-framework/v41/internal/fsx"
	"github.com/fmind/brain-framework/v41/internal/model"
	"github.com/fmind/brain-framework/v41/internal/state"
)

// RunOptions configures bf run.
type RunOptions struct {
	Loops     []string
	Group     string
	Due       bool
	Failed    bool
	All       bool
	DryRun    bool
	ExtraArgs []string
	Version   string
	Now       time.Time
}

// RunResult is the top-level bf run JSON envelope.
type RunResult struct {
	OK      bool         `json:"ok"`
	Brain   string       `json:"brain"`
	Root    string       `json:"root"`
	DryRun  bool         `json:"dry_run,omitzero"`
	Ran     int          `json:"ran"`
	Skipped int          `json:"skipped"`
	Failed  int          `json:"failed"`
	Results []ExecResult `json:"results"`
}

// RunLoops selects matching cycle loops (supporting globs on explicit names and
// event-first dispatch under --due) and executes them concurrently under per-pool semaphores.
func RunLoops(ctx context.Context, store *fsx.Store, cfg *config.Config, opts RunOptions) (RunResult, error) {
	now := opts.Now
	if now.IsZero() {
		now = time.Now().UTC()
	}
	if !opts.DryRun {
		if err := checkLegacyV40Guard(store, cfg); err != nil {
			return RunResult{}, err
		}
	}
	targets, err := selectRunTargets(store, cfg, opts, now)
	if err != nil {
		return RunResult{}, err
	}
	if len(opts.ExtraArgs) > 0 && len(targets) != 1 {
		return RunResult{}, model.NewUsageError("passing -- args requires selecting exactly one loop")
	}

	bus := state.NewEventBus(store)
	pools := make(map[string]chan struct{}, len(cfg.Pools))
	for name, capN := range cfg.Pools {
		pools[name] = make(chan struct{}, max(1, capN))
	}
	defaultPool := pools["default"]
	if defaultPool == nil {
		defaultPool = make(chan struct{}, 4)
	}

	results := make([]ExecResult, len(targets))
	var wg sync.WaitGroup
	for i, tgt := range targets {
		sem := pools[tgt.loop.Pool]
		if sem == nil {
			sem = defaultPool
		}
		wg.Go(func() {
			select {
			case sem <- struct{}{}:
				defer func() { <-sem }()
			case <-ctx.Done():
				results[i] = ExecResult{OK: false, Loop: tgt.loop.Name, Status: "stopped", Error: ctx.Err().Error()}
				return
			}
			trig := "manual"
			if len(tgt.events) > 0 {
				trig = "event"
			} else if tgt.sched != nil {
				trig = "schedule"
			}
			results[i] = ExecuteLoop(ctx, store, cfg, tgt.loop, ExecOptions{
				Trigger:   trig,
				Schedule:  tgt.sched,
				Events:    tgt.events,
				ExtraArgs: opts.ExtraArgs,
				Version:   opts.Version,
				Now:       now,
				DryRun:    opts.DryRun,
				Bus:       bus,
			})
		})
	}
	wg.Wait()

	out := RunResult{
		OK:      true,
		Brain:   cfg.Name,
		Root:    store.RootPath(),
		DryRun:  opts.DryRun,
		Results: results,
	}
	for _, r := range results {
		if r.Skipped {
			out.Skipped++
		} else if !r.OK {
			out.Failed++
			out.OK = false
		} else if r.Status == "ok" || r.Status == "dry_run" || r.Deferred {
			out.Ran++
		}
	}
	return out, nil
}

type runTarget struct {
	loop   config.LoopSpec
	sched  *config.ScheduleTrigger
	events []state.Event
}

// ExpandLoopPatterns expands exact names and path.Match globs against cfg.Loops.
func ExpandLoopPatterns(cfg *config.Config, patterns []string) ([]string, error) {
	allNames := make([]string, 0, len(cfg.Loops))
	for name := range cfg.Loops {
		allNames = append(allNames, name)
	}
	slices.Sort(allNames)
	seen := map[string]bool{}
	var out []string
	for _, pat := range patterns {
		if !strings.ContainsAny(pat, "*?[") {
			if _, ok := cfg.Loops[pat]; !ok {
				return nil, model.NewUsageError(fmt.Sprintf("unknown loop %q in bf.yaml", pat))
			}
			if !seen[pat] {
				seen[pat] = true
				out = append(out, pat)
			}
			continue
		}
		matched := 0
		for _, name := range allNames {
			ok, err := path.Match(pat, name)
			if err != nil {
				return nil, model.NewUsageError(fmt.Sprintf("invalid loop pattern %q: %v", pat, err))
			}
			if ok {
				matched++
				if !seen[name] {
					seen[name] = true
					out = append(out, name)
				}
			}
		}
		if matched == 0 {
			return nil, model.NewUsageError(fmt.Sprintf("loop pattern %q matched no loops in bf.yaml", pat))
		}
	}
	return out, nil
}

func selectRunTargets(store *fsx.Store, cfg *config.Config, opts RunOptions, now time.Time) ([]runTarget, error) {
	if len(opts.Loops) > 0 {
		if opts.Due || opts.Failed || opts.All || opts.Group != "" {
			return nil, model.NewUsageError("explicit loop names cannot combine with --group, --due, --failed, or --all")
		}
		expanded, err := ExpandLoopPatterns(cfg, opts.Loops)
		if err != nil {
			return nil, err
		}
		out := make([]runTarget, 0, len(expanded))
		for _, name := range expanded {
			lp := cfg.Loops[name]
			if lp.Mode == "daemon" {
				return nil, model.NewUsageError(fmt.Sprintf("loop %q is a daemon; run it via bf watch", name))
			}
			out = append(out, runTarget{loop: lp})
		}
		return out, nil
	}
	if !opts.Due && !opts.Failed && !opts.All && opts.Group == "" {
		return nil, model.NewUsageError("bf run requires loop names or one of --group, --due, --failed, --all")
	}
	names := make([]string, 0, len(cfg.Loops))
	for name := range cfg.Loops {
		names = append(names, name)
	}
	slices.Sort(names)

	var evs []state.Event
	var firstSeq int
	if opts.Due {
		evs, _, firstSeq, _ = state.ReadEventsWindow(store, 0, false)
	}
	var out []runTarget
	for _, name := range names {
		if tgt, ok := matchRunTarget(store, cfg, name, opts, now, evs, firstSeq); ok {
			out = append(out, tgt)
		}
	}
	return out, nil
}

func checkLegacyV40Guard(store *fsx.Store, cfg *config.Config) error {
	names := make(map[string]bool, len(cfg.Loops))
	for name := range cfg.Loops {
		names[name] = true
	}
	legacyStates, legacyLock := state.DetectLegacyV40Artifacts(store, names)
	if legacyLock {
		return model.NewRuntimeError("watch_busy", "a legacy v40 bf watch supervisor is still holding .bf/watch.lock", nil).
			WithHint("Stop the running v40 bf watch process before starting v41.")
	}
	if len(legacyStates) > 0 {
		return model.NewRuntimeError(
			"legacy_state",
			fmt.Sprintf("unmigrated v40 loop state detected (%d file(s): %s)", len(legacyStates), strings.Join(legacyStates[:min(5, len(legacyStates))], ", ")),
			nil,
		).WithHint("Copy .bf/state/<loop>.json to .bf/state/loops/<loop>.json and remove legacy files after verifying.")
	}
	return nil
}

func matchRunTarget(store *fsx.Store, cfg *config.Config, name string, opts RunOptions, now time.Time, allEvs []state.Event, firstSeq int) (runTarget, bool) {
	lp := cfg.Loops[name]
	if !lp.Enabled || lp.Mode == "daemon" || (opts.Group != "" && lp.Group != opts.Group) {
		return runTarget{}, false
	}
	st, _ := state.LoadLoopState(store, name, 0, true)
	if st.IsPaused(now) {
		return runTarget{}, false
	}
	if opts.Failed && st.Status != "failed" && st.ConsecutiveFailures == 0 {
		return runTarget{}, false
	}
	if opts.Due {
		if lp.HasEvents() && BackoffRemaining(st.LastEventEnd, st.EventFailures, BackoffCap(lp), now) == 0 {
			if matched := matchDueEvents(store, lp, st, allEvs, firstSeq, now, cfg.Location, opts.DryRun); len(matched) > 0 {
				return runTarget{loop: lp, events: matched}, true
			}
		}
		due := DueSchedules(lp, st, now, cfg.Location)
		if len(due) == 0 {
			return runTarget{}, false
		}
		sc := due[0]
		return runTarget{loop: lp, sched: &sc}, true
	}
	return runTarget{loop: lp}, true
}

func matchDueEvents(store *fsx.Store, lp config.LoopSpec, st *state.LoopState, allEvs []state.Event, firstSeq int, now time.Time, loc *time.Location, dryRun bool) []state.Event {
	if !dryRun && st != nil && st.EventSeq > 0 && firstSeq > st.EventSeq+1 {
		missed := firstSeq - (st.EventSeq + 1)
		_, _ = state.UpdateLoopState(store, lp.Name, nil, func(s *state.LoopState) {
			if firstSeq > s.EventSeq+1 {
				s.PendingEventsMissed += missed
				s.EventSeq = firstSeq - 1
			}
		})
	}
	cursor := 0
	var lastEvOK time.Time
	if st != nil {
		cursor = st.EventSeq
		lastEvOK, _ = model.ParseISOUTC(st.LastEventOK)
	}
	var matched []state.Event
	for _, ev := range allEvs {
		if ev.Seq <= cursor {
			continue
		}
		if slices.ContainsFunc(lp.Events, func(trig config.EventTrigger) bool {
			if !InActiveHours(trig.ActiveHours, now, loc) {
				return false
			}
			if trig.Cooldown > 0 && !lastEvOK.IsZero() && now.Sub(lastEvOK) < trig.Cooldown {
				return false
			}
			return EventMatchesTrigger(ev, lp.Name, trig)
		}) {
			matched = append(matched, ev)
		}
	}
	return matched
}
