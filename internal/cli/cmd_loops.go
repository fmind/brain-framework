package cli

import (
	"context"
	"errors"
	"fmt"
	"os"
	"slices"
	"strings"
	"sync"
	"time"

	"github.com/urfave/cli/v3"

	"github.com/fmind/brain-framework/v44/internal/config"
	"github.com/fmind/brain-framework/v44/internal/fsx"
	"github.com/fmind/brain-framework/v44/internal/index"
	"github.com/fmind/brain-framework/v44/internal/model"
	"github.com/fmind/brain-framework/v44/internal/render"
	"github.com/fmind/brain-framework/v44/internal/retrieve"
	"github.com/fmind/brain-framework/v44/internal/runtime"
	"github.com/fmind/brain-framework/v44/internal/state"
	"github.com/fmind/brain-framework/v44/internal/tui"
)

func (e *runtimeEnv) cmdRun() *cli.Command {
	return &cli.Command{
		Name:      "run",
		Category:  "Loops",
		Usage:     "Run one or more cycle loops",
		ArgsUsage: "[LOOP...] [-- EXTRA_ARGS...]",
		Flags: []cli.Flag{
			&cli.StringFlag{Name: "group", Usage: "run all enabled loops in group"},
			&cli.BoolFlag{Name: "due", Usage: "run enabled loops whose schedule or events are due"},
			&cli.BoolFlag{Name: "failed", Usage: "retry enabled failed loops"},
			&cli.BoolFlag{Name: "all", Usage: "run all enabled cycle loops"},
			&cli.BoolFlag{Name: "dry-run", Usage: "preview selected loops without executing"},
		},
		Action: func(ctx context.Context, cmd *cli.Command) error {
			store, cfg, _, err := openBrain(cmd)
			if err != nil {
				return err
			}
			defer func() { _ = store.Close() }()
			res, err := runtime.RunLoops(ctx, store, cfg, runtime.RunOptions{
				Loops:     cmd.Args().Slice(),
				Group:     cmd.String("group"),
				Due:       cmd.Bool("due"),
				Failed:    cmd.Bool("failed"),
				All:       cmd.Bool("all"),
				DryRun:    cmd.Bool("dry-run"),
				ExtraArgs: e.passthrough,
				Version:   e.version,
			})
			if err != nil {
				return err
			}
			if cmd.Bool("json") {
				err = e.writeJSON(res)
			} else {
				err = e.writeText(render.FormatRun(res, e.colorProfile(cmd)))
			}
			if err != nil {
				return err
			}
			if !res.OK {
				return exitCodeError{code: model.ExitFail}
			}
			return nil
		},
	}
}

func (e *runtimeEnv) cmdWatch() *cli.Command {
	return &cli.Command{
		Name:     "watch",
		Category: "Loops",
		Usage:    "Continuously supervise notes, events, schedules, and daemons",
		Flags: []cli.Flag{
			&cli.BoolFlag{Name: "no-tui", Usage: "stream plain text snapshots instead of launching the TUI"},
			&cli.BoolFlag{Name: "jsonl", Usage: "stream JSONL snapshots"},
		},
		Action: func(ctx context.Context, cmd *cli.Command) error {
			return e.runWatchCommand(ctx, cmd)
		},
	}
}

func (e *runtimeEnv) runWatchCommand(ctx context.Context, cmd *cli.Command) error {
	mode, err := resolveWatchMode(cmd.Bool("json"), cmd.Bool("jsonl"), cmd.Bool("no-tui"), e.isInteractiveTTY())
	if err != nil {
		return err
	}
	store, cfg, inside, err := openBrain(cmd)
	if err != nil {
		return err
	}
	defer func() { _ = store.Close() }()

	if mode == "tui" {
		return e.runWatchTUI(ctx, cmd, store, cfg, inside)
	}
	code, err := runtime.Watch(ctx, store, cfg, runtime.WatchOptions{
		Version: e.version,
		OnSnapshot: func(s runtime.WatchSnapshot) {
			_ = render.FormatWatchSnapshot(e.stdout, mode, s)
		},
	})
	if err != nil {
		return err
	}
	if code != 0 {
		return exitCodeError{code: code}
	}
	return nil
}

func resolveWatchMode(jsonFlag, jsonlFlag, noTUI, isTTY bool) (string, error) {
	if jsonFlag {
		return "", model.NewUsageError("bf watch streams snapshots; use --jsonl instead of --json")
	}
	if jsonlFlag {
		return "jsonl", nil
	}
	if noTUI || !isTTY {
		return "text", nil
	}
	return "tui", nil
}

type watchOutcome struct {
	code int
	err  error
}

func (e *runtimeEnv) runWatchTUI(ctx context.Context, cmd *cli.Command, store *fsx.Store, cfg *config.Config, inside bool) error {
	watchCtx, cancelWatch := context.WithCancelCause(ctx)
	tuiCtx, cancelTUI := context.WithCancelCause(ctx)
	defer cancelWatch(nil)
	defer cancelTUI(nil)

	watchCh := make(chan runtime.WatchSnapshot, 1)
	firstSnap := make(chan runtime.WatchSnapshot, 1)
	var once sync.Once
	var outcome watchOutcome
	watchDone := make(chan struct{})

	go func() {
		defer close(watchDone)
		defer close(watchCh)
		code, err := runtime.Watch(watchCtx, store, cfg, runtime.WatchOptions{
			Version:     e.version,
			NoSignals:   true,
			KeepSIGUSR1: true,
			OnSnapshot: func(s runtime.WatchSnapshot) {
				once.Do(func() { firstSnap <- s })
				pushLatestWatch(watchCh, s)
			},
		})
		outcome = watchOutcome{code: code, err: err}
	}()

	var initial runtime.WatchSnapshot
	select {
	case initial = <-firstSnap:
	case <-watchDone:
		return mapWatchOutcome(outcome)
	case <-ctx.Done():
		cancelWatch(context.Cause(ctx))
		<-watchDone
		return mapSignalOrOutcome(ctx, outcome)
	}

	bridgeDone := make(chan struct{})
	go func() {
		defer close(bridgeDone)
		select {
		case <-watchDone:
			cancelTUI(nil)
		case <-tuiCtx.Done():
		}
	}()

	envVars := os.Environ()
	noColor := e.colorProfile(cmd) == render.ColorNone
	reason, tuiErr := tui.Run(tuiCtx, tui.Options{
		Title:        "bf watch · " + cfg.Name,
		WatchMode:    true,
		Source:       tui.NewWatchSource(store, cfg, inside),
		WatchCh:      watchCh,
		InitialWatch: &initial,
		AltScreen:    true,
		Dark:         tui.DetectInitialDark(envVars),
		NoColor:      noColor,
		Input:        e.tuiInput(),
		Output:       e.stdout,
		Env:          envVars,
	})
	cancelTUI(nil)
	<-bridgeDone

	switch {
	case reason == tui.ExitInterrupt:
		cancelWatch(ErrSIGINT)
	case ctx.Err() != nil:
		cancelWatch(context.Cause(ctx))
	default:
		cancelWatch(nil)
	}
	<-watchDone

	if reason == tui.ExitInterrupt {
		return exitCodeError{code: model.ExitSIGINT}
	}
	if ctx.Err() != nil {
		return mapSignalOrOutcome(ctx, outcome)
	}
	if tuiErr != nil {
		return tuiErr
	}
	return mapWatchOutcome(outcome)
}

func pushLatestWatch(ch chan runtime.WatchSnapshot, snap runtime.WatchSnapshot) {
	select {
	case ch <- snap:
	default:
		select {
		case <-ch:
		default:
		}
		select {
		case ch <- snap:
		default:
		}
	}
}

func mapWatchOutcome(res watchOutcome) error {
	if res.err != nil {
		return res.err
	}
	if res.code != 0 {
		return exitCodeError{code: res.code}
	}
	return nil
}

func mapSignalOrOutcome(ctx context.Context, res watchOutcome) error {
	if errors.Is(context.Cause(ctx), ErrSIGTERM) {
		return exitCodeError{code: model.ExitSIGTERM}
	}
	if errors.Is(context.Cause(ctx), ErrSIGINT) {
		return exitCodeError{code: model.ExitSIGINT}
	}
	return mapWatchOutcome(res)
}

func (e *runtimeEnv) cmdPause() *cli.Command {
	return &cli.Command{
		Name:      "pause",
		Category:  "Loops",
		Usage:     "Pause one or more loops indefinitely or for a duration",
		ArgsUsage: "[LOOP...]",
		Flags: []cli.Flag{
			&cli.StringFlag{Name: "for", Usage: "pause duration (e.g. 2h, 1d)"},
			&cli.BoolFlag{Name: "all", Usage: "pause all declared loops"},
		},
		Action: func(_ context.Context, cmd *cli.Command) error {
			store, cfg, _, err := openBrain(cmd)
			if err != nil {
				return err
			}
			defer func() { _ = store.Close() }()
			targets, err := resolveLoopTargets(cfg, cmd.Args().Slice(), cmd.Bool("all"), "bf pause")
			if err != nil {
				return err
			}
			var until time.Time
			if durStr := strings.TrimSpace(cmd.String("for")); durStr != "" {
				d, derr := model.ParseDuration(durStr, "--for", false)
				if derr != nil {
					return model.NewUsageError(derr.Error())
				}
				until = time.Now().UTC().Add(d)
			}
			if err := state.PauseLoops(store, targets, until); err != nil {
				return err
			}
			if cmd.Bool("json") {
				res := struct {
					OK          bool     `json:"ok"`
					Brain       string   `json:"brain"`
					Root        string   `json:"root"`
					Paused      []string `json:"paused"`
					PausedUntil string   `json:"paused_until,omitempty"`
				}{
					OK:     true,
					Brain:  cfg.Name,
					Root:   store.RootPath(),
					Paused: targets,
				}
				if !until.IsZero() {
					res.PausedUntil = until.Format(time.RFC3339)
				}
				return e.writeJSON(res)
			}
			return e.writeText("paused: " + strings.Join(targets, ", ") + "\n")
		},
	}
}

func (e *runtimeEnv) cmdResume() *cli.Command {
	return &cli.Command{
		Name:      "resume",
		Category:  "Loops",
		Usage:     "Resume one or more paused loops",
		ArgsUsage: "[LOOP...]",
		Flags: []cli.Flag{
			&cli.BoolFlag{Name: "all", Usage: "resume all declared loops"},
		},
		Action: func(_ context.Context, cmd *cli.Command) error {
			store, cfg, _, err := openBrain(cmd)
			if err != nil {
				return err
			}
			defer func() { _ = store.Close() }()
			targets, err := resolveLoopTargets(cfg, cmd.Args().Slice(), cmd.Bool("all"), "bf resume")
			if err != nil {
				return err
			}
			if err := state.ResumeLoops(store, targets); err != nil {
				return err
			}
			if cmd.Bool("json") {
				return e.writeJSON(struct {
					OK      bool     `json:"ok"`
					Brain   string   `json:"brain"`
					Root    string   `json:"root"`
					Resumed []string `json:"resumed"`
				}{
					OK:      true,
					Brain:   cfg.Name,
					Root:    store.RootPath(),
					Resumed: targets,
				})
			}
			return e.writeText("resumed: " + strings.Join(targets, ", ") + "\n")
		},
	}
}

func (e *runtimeEnv) cmdEmit() *cli.Command {
	return &cli.Command{
		Name:      "emit",
		Category:  "State & Events",
		Usage:     "Append an event to .bf/state/events.jsonl",
		ArgsUsage: "KIND",
		Flags: []cli.Flag{
			&cli.StringFlag{Name: "source", Value: "bf", Usage: "event source name"},
			&cli.StringFlag{Name: "data", Usage: "JSON object payload"},
			&cli.BoolFlag{Name: "dedupe", Value: true, Usage: "deduplicate by (source, kind, data.id)"},
			&cli.BoolFlag{Name: "dry-run", Usage: "validate and preview event without appending"},
		},
		Action: func(_ context.Context, cmd *cli.Command) error {
			if cmd.Args().Len() != 1 {
				return model.NewUsageError("bf emit requires exactly one KIND argument")
			}
			kind := cmd.Args().First()
			data := map[string]any{} //allow:dynamic-map event payload is arbitrary user JSON object
			if raw := strings.TrimSpace(cmd.String("data")); raw != "" {
				obj, err := model.DecodeJSONObjectStrict([]byte(raw), "--data", true)
				if err != nil {
					return model.NewUsageError(err.Error())
				}
				data = obj
			}
			store, cfg, _, err := openBrain(cmd)
			if err != nil {
				return err
			}
			defer func() { _ = store.Close() }()
			bus := state.NewEventBus(store)
			evs, deduped, err := bus.EmitBatch(cmd.String("source"), []state.EventEntry{{Kind: kind, Data: data}}, state.EmitOptions{
				Dedupe:         cmd.Bool("dedupe"),
				DryRun:         cmd.Bool("dry-run"),
				ReturnExisting: true,
			})
			if err != nil {
				return err
			}
			if cmd.Bool("json") {
				res := struct {
					OK     bool         `json:"ok"`
					Brain  string       `json:"brain"`
					Root   string       `json:"root"`
					Dedup  bool         `json:"deduped"`
					DryRun bool         `json:"dry_run"`
					Event  *state.Event `json:"event,omitempty"`
				}{
					OK:     true,
					Brain:  cfg.Name,
					Root:   store.RootPath(),
					Dedup:  deduped,
					DryRun: cmd.Bool("dry-run"),
				}
				if len(evs) > 0 {
					res.Event = &evs[0]
				}
				return e.writeJSON(res)
			}
			return e.writeText(fmt.Sprintf("emitted %s (deduped=%v)\n", render.SanitizeLine(kind), deduped))
		},
	}
}

func (e *runtimeEnv) cmdEvents() *cli.Command {
	return &cli.Command{
		Name:     "events",
		Category: "State & Events",
		Usage:    "Inspect events from .bf/state/events.jsonl",
		Flags: []cli.Flag{
			&cli.IntFlag{Name: "since", Usage: "only events with seq > N"},
			&cli.StringFlag{Name: "kind", Usage: "filter by event kind"},
			&cli.StringFlag{Name: "source", Usage: "filter by event source"},
			&cli.StringSliceFlag{Name: "exclude-kind", Usage: "hide specific event kinds"},
			&cli.BoolFlag{Name: "include-internal", Usage: "include internal notes.built events"},
			&cli.IntFlag{Name: "limit", Aliases: []string{"n"}, Value: 20, Usage: "maximum events"},
			&cli.BoolFlag{Name: "all", Usage: "return all matching events"},
			&cli.BoolFlag{Name: "jsonl", Usage: "stream matching events as JSONL"},
		},
		Action: func(_ context.Context, cmd *cli.Command) error {
			if cmd.Bool("json") && cmd.Bool("jsonl") {
				return model.NewUsageError("--json and --jsonl are mutually exclusive")
			}
			if err := rejectLimitWithAll(cmd); err != nil {
				return err
			}
			store, cfg, _, err := openBrain(cmd)
			if err != nil {
				return err
			}
			defer func() { _ = store.Close() }()
			res, err := state.ListEvents(store, cfg.Name, state.ListEventsOptions{
				HasSince:        cmd.IsSet("since"),
				Since:           cmd.Int("since"),
				Kind:            cmd.String("kind"),
				Source:          cmd.String("source"),
				ExcludeKinds:    cmd.StringSlice("exclude-kind"),
				IncludeInternal: cmd.Bool("include-internal"),
				Limit:           cmd.Int("limit"),
				All:             cmd.Bool("all"),
			})
			if err != nil {
				return err
			}
			res.Root = store.RootPath()
			if cmd.Bool("jsonl") {
				for _, ev := range res.Items {
					if err := e.writeJSONL(ev); err != nil {
						return err
					}
				}
				return nil
			}
			if cmd.Bool("json") {
				return e.writeJSON(res)
			}
			return e.writeText(render.FormatEvents(res))
		},
	}
}

func (e *runtimeEnv) cmdLogs() *cli.Command {
	return &cli.Command{
		Name:      "logs",
		Category:  "State & Events",
		Usage:     "Inspect structured loop logs from logs/*.jsonl",
		ArgsUsage: "[LOOP]",
		Flags: []cli.Flag{
			&cli.BoolFlag{Name: "errors", Usage: "show only real errors (excludes exit 10/75)"},
			&cli.StringFlag{Name: "run", Usage: "filter by run ID"},
			&cli.StringFlag{Name: "since", Usage: "duration or ISO timestamp cutoff"},
			&cli.IntFlag{Name: "limit", Aliases: []string{"n"}, Value: 20, Usage: "maximum log entries"},
			&cli.BoolFlag{Name: "all", Usage: "return all matching log entries"},
			&cli.BoolFlag{Name: "jsonl", Usage: "stream matching log entries as JSONL"},
		},
		Action: func(_ context.Context, cmd *cli.Command) error {
			if cmd.Bool("json") && cmd.Bool("jsonl") {
				return model.NewUsageError("--json and --jsonl are mutually exclusive")
			}
			if err := rejectLimitWithAll(cmd); err != nil {
				return err
			}
			if cmd.Args().Len() > 1 {
				return model.NewUsageError("bf logs accepts at most one LOOP argument")
			}
			store, cfg, _, err := openBrain(cmd)
			if err != nil {
				return err
			}
			defer func() { _ = store.Close() }()
			res, err := retrieve.ReadLogs(store, cfg, retrieve.LogsOptions{
				Loop:       cmd.Args().First(),
				ErrorsOnly: cmd.Bool("errors"),
				RunID:      cmd.String("run"),
				Since:      cmd.String("since"),
				Limit:      cmd.Int("limit"),
				All:        cmd.Bool("all"),
			})
			if err != nil {
				return err
			}
			if cmd.Bool("jsonl") {
				for _, item := range res.Items {
					if err := e.writeJSONL(item); err != nil {
						return err
					}
				}
				return nil
			}
			if cmd.Bool("json") {
				return e.writeJSON(res)
			}
			return e.writeText(render.FormatLogs(res))
		},
	}
}

func (e *runtimeEnv) cmdState() *cli.Command {
	return &cli.Command{
		Name:     "state",
		Category: "State & Events",
		Usage:    "Inspect, reset, or prune private loop state",
		Commands: []*cli.Command{
			{
				Name:      "show",
				Usage:     "Show resolved loop config and state for LOOP",
				ArgsUsage: "LOOP",
				Action:    func(_ context.Context, cmd *cli.Command) error { return e.runStateShow(cmd) },
			},
			{
				Name:      "reset",
				Usage:     "Reset loop state or clear only error counters",
				ArgsUsage: "[LOOP...]",
				Flags: []cli.Flag{
					&cli.BoolFlag{Name: "errors", Usage: "clear only errors/backoff/dead-letter counters"},
					&cli.BoolFlag{Name: "all", Usage: "reset all declared loops"},
				},
				Action: func(_ context.Context, cmd *cli.Command) error { return e.runStateReset(cmd) },
			},
			{
				Name:  "prune",
				Usage: "Remove orphaned loop states, dirs, logs, and unlocked lock files",
				Flags: []cli.Flag{
					&cli.BoolFlag{Name: "dry-run", Usage: "report orphans without deleting"},
				},
				Action: func(_ context.Context, cmd *cli.Command) error { return e.runStatePrune(cmd) },
			},
			{
				Name:      "seen",
				Usage:     "Inspect, check, or record seen references for LOOP",
				ArgsUsage: "LOOP",
				Flags: []cli.Flag{
					&cli.StringSliceFlag{Name: "add", Usage: "record seen reference (repeatable)"},
					&cli.StringFlag{Name: "hash", Usage: "optional content hash for --add or --check"},
					&cli.StringFlag{Name: "check", Usage: "exit 0 if REF is seen and unexpired, 1 otherwise"},
					&cli.StringFlag{Name: "ttl", Value: "30d", Usage: "retention window (e.g. 7d, 30d)"},
					&cli.BoolFlag{Name: "dry-run", Usage: "preview mutation without writing"},
				},
				Action: func(_ context.Context, cmd *cli.Command) error { return e.runStateSeen(cmd) },
			},
			{
				Name:      "decide",
				Usage:     "Inspect, check, or record ignore/snooze/done/unignore decisions for LOOP",
				ArgsUsage: "LOOP",
				Flags: []cli.Flag{
					&cli.StringFlag{Name: "action", Usage: "ignore, snooze, done, or unignore"},
					&cli.StringFlag{Name: "key", Usage: "decision key for --action"},
					&cli.StringFlag{Name: "ref", Usage: "optional record reference linked to the decision"},
					&cli.StringFlag{Name: "until", Usage: "RFC3339 expiration timestamp (required for snooze)"},
					&cli.StringFlag{Name: "reason", Usage: "short rationale for the decision"},
					&cli.StringFlag{Name: "check", Usage: "exit 0 if KEY or ref is suppressed, 1 otherwise"},
					&cli.BoolFlag{Name: "dry-run", Usage: "preview mutation without writing"},
				},
				Action: func(_ context.Context, cmd *cli.Command) error { return e.runStateDecide(cmd) },
			},
			{
				Name:      "cooldown",
				Usage:     "Inspect, check, or stamp cooldown keys for LOOP",
				ArgsUsage: "LOOP",
				Flags: []cli.Flag{
					&cli.StringSliceFlag{Name: "set", Usage: "stamp cooldown key with current UTC time (repeatable)"},
					&cli.StringFlag{Name: "check", Usage: "exit 0 if KEY is within --window, 1 otherwise"},
					&cli.StringFlag{Name: "window", Usage: "cooldown duration required with --check (e.g. 1h, 24h)"},
					&cli.BoolFlag{Name: "dry-run", Usage: "preview mutation without writing"},
				},
				Action: func(_ context.Context, cmd *cli.Command) error { return e.runStateCooldown(cmd) },
			},
		},
	}
}

func openValidatedLoop(cmd *cli.Command, usageName string) (*fsx.Store, *config.Config, string, error) {
	if cmd.Args().Len() != 1 {
		return nil, nil, "", model.NewUsageError(usageName + " requires exactly one LOOP argument")
	}
	store, cfg, _, err := openBrain(cmd)
	if err != nil {
		return nil, nil, "", err
	}
	name := cmd.Args().First()
	if _, ok := cfg.Loops[name]; !ok {
		_ = store.Close()
		return nil, nil, "", model.NewUsageError(fmt.Sprintf("unknown loop %q in bf.yaml", name))
	}
	return store, cfg, name, nil
}

func (e *runtimeEnv) runStateSeen(cmd *cli.Command) error {
	var ttl time.Duration
	if raw := strings.TrimSpace(cmd.String("ttl")); raw != "" {
		d, err := model.ParseDuration(raw, "--ttl", false)
		if err != nil {
			return model.NewUsageError(err.Error())
		}
		ttl = d
	}
	store, cfg, name, err := openValidatedLoop(cmd, "bf state seen")
	if err != nil {
		return err
	}
	defer func() { _ = store.Close() }()
	res, err := state.SeenOp(store, cfg.Name, name, state.SeenOptions{
		AddRefs:  cmd.StringSlice("add"),
		Hash:     cmd.String("hash"),
		CheckRef: cmd.String("check"),
		TTL:      ttl,
		DryRun:   cmd.Bool("dry-run"),
	})
	if err != nil {
		return err
	}
	if cmd.Bool("json") {
		err = e.writeJSON(res)
	} else {
		err = e.writeText(fmt.Sprintf("seen %s (%s): count=%d found=%v added=%d\n",
			render.SanitizeLine(name), res.Mode, res.Count, res.Found, res.Added))
	}
	if err != nil {
		return err
	}
	if res.Mode == "check" && !res.OK {
		return exitCodeError{code: model.ExitFail}
	}
	return nil
}

func (e *runtimeEnv) runStateDecide(cmd *cli.Command) error {
	store, cfg, name, err := openValidatedLoop(cmd, "bf state decide")
	if err != nil {
		return err
	}
	defer func() { _ = store.Close() }()
	res, err := state.DecideOp(store, cfg.Name, name, state.DecideOptions{
		Action:   cmd.String("action"),
		Key:      cmd.String("key"),
		Ref:      cmd.String("ref"),
		Until:    cmd.String("until"),
		Reason:   cmd.String("reason"),
		CheckKey: cmd.String("check"),
		DryRun:   cmd.Bool("dry-run"),
	})
	if err != nil {
		return err
	}
	if cmd.Bool("json") {
		err = e.writeJSON(res)
	} else {
		err = e.writeText(fmt.Sprintf("decide %s (%s): count=%d suppressed=%v\n",
			render.SanitizeLine(name), res.Mode, res.Count, res.Suppressed))
	}
	if err != nil {
		return err
	}
	if res.Mode == "check" && !res.OK {
		return exitCodeError{code: model.ExitFail}
	}
	return nil
}

func (e *runtimeEnv) runStateCooldown(cmd *cli.Command) error {
	var window time.Duration
	if raw := strings.TrimSpace(cmd.String("window")); raw != "" {
		d, err := model.ParseDuration(raw, "--window", false)
		if err != nil {
			return model.NewUsageError(err.Error())
		}
		window = d
	}
	store, cfg, name, err := openValidatedLoop(cmd, "bf state cooldown")
	if err != nil {
		return err
	}
	defer func() { _ = store.Close() }()
	res, err := state.CooldownOp(store, cfg.Name, name, state.CooldownOptions{
		SetKeys:  cmd.StringSlice("set"),
		CheckKey: cmd.String("check"),
		Window:   window,
		DryRun:   cmd.Bool("dry-run"),
	})
	if err != nil {
		return err
	}
	if cmd.Bool("json") {
		err = e.writeJSON(res)
	} else {
		err = e.writeText(fmt.Sprintf("cooldown %s (%s): count=%d active=%v\n",
			render.SanitizeLine(name), res.Mode, res.Count, res.Active))
	}
	if err != nil {
		return err
	}
	if res.Mode == "check" && !res.OK {
		return exitCodeError{code: model.ExitFail}
	}
	return nil
}

func (e *runtimeEnv) runStateShow(cmd *cli.Command) error {
	if cmd.Args().Len() != 1 {
		return model.NewUsageError("bf state show requires exactly one LOOP argument")
	}
	store, cfg, _, err := openBrain(cmd)
	if err != nil {
		return err
	}
	defer func() { _ = store.Close() }()
	name := cmd.Args().First()
	spec, ok := cfg.Loops[name]
	if !ok {
		return model.NewUsageError(fmt.Sprintf("unknown loop %q in bf.yaml", name))
	}
	st, err := state.LoadLoopState(store, name, -1, false)
	if err != nil {
		return err
	}
	if cmd.Bool("json") {
		return e.writeJSON(struct {
			OK    bool             `json:"ok"`
			Brain string           `json:"brain"`
			Root  string           `json:"root"`
			Loop  config.LoopSpec  `json:"loop"`
			State *state.LoopState `json:"state"`
		}{
			OK:    true,
			Brain: cfg.Name,
			Root:  store.RootPath(),
			Loop:  spec,
			State: st,
		})
	}
	return e.writeText(render.FormatStateShow(spec, st))
}

func (e *runtimeEnv) runStateReset(cmd *cli.Command) error {
	store, cfg, _, err := openBrain(cmd)
	if err != nil {
		return err
	}
	defer func() { _ = store.Close() }()
	targets, err := resolveLoopTargets(cfg, cmd.Args().Slice(), cmd.Bool("all"), "bf state reset")
	if err != nil {
		return err
	}
	if err := state.ResetLoops(store, targets, cmd.Bool("errors")); err != nil {
		return err
	}
	if cmd.Bool("json") {
		return e.writeJSON(struct {
			OK         bool     `json:"ok"`
			Brain      string   `json:"brain"`
			Root       string   `json:"root"`
			Reset      []string `json:"reset"`
			ErrorsOnly bool     `json:"errors_only"`
		}{
			OK:         true,
			Brain:      cfg.Name,
			Root:       store.RootPath(),
			Reset:      targets,
			ErrorsOnly: cmd.Bool("errors"),
		})
	}
	mode := "reset"
	if cmd.Bool("errors") {
		mode = "cleared errors"
	}
	return e.writeText(fmt.Sprintf("%s: %s\n", mode, strings.Join(targets, ", ")))
}

func (e *runtimeEnv) runStatePrune(cmd *cli.Command) error {
	store, cfg, _, err := openBrain(cmd)
	if err != nil {
		return err
	}
	defer func() { _ = store.Close() }()
	knownLoops := make(map[string]bool, len(cfg.Loops))
	for n := range cfg.Loops {
		knownLoops[n] = true
	}
	knownSources := make(map[string]bool, len(cfg.Sources))
	for s := range cfg.Sources {
		knownSources[s] = true
	}
	for n, lp := range cfg.Loops {
		if lp.Ingest != nil {
			knownSources[n] = true
		}
	}
	buckets, berr := index.DiscoverBuckets(store, cfg.SearchExcl)
	if berr != nil {
		return berr
	}
	for _, b := range buckets {
		if b.Source != "_notes" {
			knownSources[b.Source] = true
		}
	}
	knownViews := make(map[string]bool, len(cfg.Views))
	for v := range cfg.Views {
		knownViews[v] = true
	}
	pruned, err := state.PruneOrphans(store, knownLoops, knownSources, knownViews, cmd.Bool("dry-run"))
	if err != nil {
		return err
	}
	if cmd.Bool("json") {
		return e.writeJSON(struct {
			OK     bool            `json:"ok"`
			Brain  string          `json:"brain"`
			Root   string          `json:"root"`
			DryRun bool            `json:"dry_run"`
			Pruned state.OrphanSet `json:"pruned"`
		}{
			OK:     true,
			Brain:  cfg.Name,
			Root:   store.RootPath(),
			DryRun: cmd.Bool("dry-run"),
			Pruned: pruned,
		})
	}
	label := "pruned"
	if cmd.Bool("dry-run") {
		label = "would prune"
	}
	return e.writeText(fmt.Sprintf("%s: total=%d states=%d dirs=%d locks=%d logs=%d\n",
		label, pruned.Total(), len(pruned.States), len(pruned.Dirs), len(pruned.Locks), len(pruned.Logs)))
}

func resolveLoopTargets(cfg *config.Config, args []string, all bool, cmdName string) ([]string, error) {
	if all && len(args) > 0 {
		return nil, model.NewUsageError(cmdName + ": --all cannot be combined with loop names")
	}
	if all {
		out := make([]string, 0, len(cfg.Loops))
		for n := range cfg.Loops {
			out = append(out, n)
		}
		slices.Sort(out)
		return out, nil
	}
	if len(args) == 0 {
		return nil, model.NewUsageError(cmdName + " requires at least one loop name or --all")
	}
	return runtime.ExpandLoopPatterns(cfg, args)
}
