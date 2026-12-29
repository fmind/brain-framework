package cli

import (
	"context"
	"fmt"
	"strings"
	"time"

	"github.com/urfave/cli/v3"

	"github.com/fmind/brain-framework/v45/internal/config"
	"github.com/fmind/brain-framework/v45/internal/fsx"
	"github.com/fmind/brain-framework/v45/internal/model"
	"github.com/fmind/brain-framework/v45/internal/records"
	"github.com/fmind/brain-framework/v45/internal/render"
	"github.com/fmind/brain-framework/v45/internal/state"
)

func (e *runtimeEnv) cmdState() *cli.Command {
	return &cli.Command{
		Name:     "state",
		Category: "State & Events",
		Usage:    "Inspect, reset, or prune supervisor loop state",
		Commands: []*cli.Command{
			{
				Name:      "show",
				Usage:     "Show resolved loop config and state for LOOP",
				ArgsUsage: "LOOP",
				Action:    func(_ context.Context, cmd *cli.Command) error { return e.runStateShow(cmd) },
			},
			{
				Name:      "reset",
				Usage:     "Reset supervisor loop state or clear only error counters",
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
		},
	}
}

func (e *runtimeEnv) cmdTrack() *cli.Command {
	return &cli.Command{
		Name:     "track",
		Category: "State & Events",
		Usage:    "Manage per-loop seen, decision, and cooldown helpers",
		Commands: []*cli.Command{
			{
				Name:      "seen",
				Usage:     "Inspect, check, or record seen references for LOOP",
				ArgsUsage: "LOOP",
				Flags: []cli.Flag{
					&cli.StringSliceFlag{Name: "add", Usage: "record seen reference (repeatable)"},
					&cli.StringFlag{Name: "hash", Usage: "optional content hash for --add or --check"},
					&cli.StringFlag{Name: "check", Usage: "exit 0 if REF is seen and unexpired, 3 if unseen"},
					&cli.StringFlag{Name: "ttl", Value: "30d", Usage: "retention window (e.g. 7d, 30d)"},
					&cli.BoolFlag{Name: "dry-run", Usage: "preview mutation without writing"},
				},
				Action: func(_ context.Context, cmd *cli.Command) error { return e.runTrackSeen(cmd) },
			},
			{
				Name:      "decide",
				Usage:     "Inspect, check, or record ignore/snooze/done/unignore decisions for LOOP",
				ArgsUsage: "LOOP",
				Flags: []cli.Flag{
					&cli.StringFlag{Name: "action", Usage: "ignore, snooze, done, or unignore"},
					&cli.StringFlag{Name: "key", Usage: "decision key for --action"},
					&cli.StringFlag{Name: "ref", Usage: "optional record reference linked to the decision"},
					&cli.StringFlag{Name: "until", Usage: "duration (e.g. 24h, 7d) or RFC3339 timestamp (required for snooze)"},
					&cli.StringFlag{Name: "reason", Usage: "short rationale for the decision"},
					&cli.StringFlag{Name: "check", Usage: "exit 0 if KEY or ref is suppressed, 3 if unsuppressed"},
					&cli.BoolFlag{Name: "dry-run", Usage: "preview mutation without writing"},
				},
				Action: func(_ context.Context, cmd *cli.Command) error { return e.runTrackDecide(cmd) },
			},
			{
				Name:      "cooldown",
				Usage:     "Inspect, check, or stamp cooldown keys for LOOP",
				ArgsUsage: "LOOP",
				Flags: []cli.Flag{
					&cli.StringSliceFlag{Name: "set", Usage: "stamp cooldown key with current UTC time (repeatable)"},
					&cli.StringFlag{Name: "check", Usage: "exit 0 if KEY is within --window, 3 if inactive"},
					&cli.StringFlag{Name: "window", Usage: "cooldown duration required with --check (e.g. 1h, 24h)"},
					&cli.BoolFlag{Name: "dry-run", Usage: "preview mutation without writing"},
				},
				Action: func(_ context.Context, cmd *cli.Command) error { return e.runTrackCooldown(cmd) },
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

func requireNonEmptyFlag(cmd *cli.Command, name string) error {
	if cmd.IsSet(name) && strings.TrimSpace(cmd.String(name)) == "" {
		return model.NewUsageError("--" + name + " requires a non-empty value")
	}
	return nil
}

func requireNonEmptySliceFlag(cmd *cli.Command, name string) error {
	if !cmd.IsSet(name) {
		return nil
	}
	vals := cmd.StringSlice(name)
	if len(vals) == 0 {
		return model.NewUsageError("--" + name + " requires a non-empty value")
	}
	for _, v := range vals {
		if strings.TrimSpace(v) == "" {
			return model.NewUsageError("--" + name + " requires a non-empty value")
		}
	}
	return nil
}

func (e *runtimeEnv) runTrackSeen(cmd *cli.Command) error {
	for _, flag := range []string{"check", "hash", "ttl"} {
		if err := requireNonEmptyFlag(cmd, flag); err != nil {
			return err
		}
	}
	if err := requireNonEmptySliceFlag(cmd, "add"); err != nil {
		return err
	}
	var ttl time.Duration
	if raw := strings.TrimSpace(cmd.String("ttl")); raw != "" {
		d, err := model.ParseDuration(raw, "--ttl", false)
		if err != nil {
			return model.NewUsageError(err.Error())
		}
		ttl = d
	}
	store, cfg, name, err := openValidatedLoop(cmd, "bf track seen")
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
		err = e.writeText(render.FormatTrackSeen(res))
	}
	if err != nil {
		return err
	}
	if res.Mode == "check" && !res.OK {
		return exitCodeError{code: model.ExitMiss}
	}
	return nil
}

func (e *runtimeEnv) runTrackDecide(cmd *cli.Command) error {
	for _, flag := range []string{"check", "action", "key", "ref", "until"} {
		if err := requireNonEmptyFlag(cmd, flag); err != nil {
			return err
		}
	}
	store, cfg, name, err := openValidatedLoop(cmd, "bf track decide")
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
		err = e.writeText(render.FormatTrackDecide(res))
	}
	if err != nil {
		return err
	}
	if res.Mode == "check" && !res.OK {
		return exitCodeError{code: model.ExitMiss}
	}
	return nil
}

func (e *runtimeEnv) runTrackCooldown(cmd *cli.Command) error {
	for _, flag := range []string{"check", "window"} {
		if err := requireNonEmptyFlag(cmd, flag); err != nil {
			return err
		}
	}
	if err := requireNonEmptySliceFlag(cmd, "set"); err != nil {
		return err
	}
	var window time.Duration
	if raw := strings.TrimSpace(cmd.String("window")); raw != "" {
		d, err := model.ParseDuration(raw, "--window", false)
		if err != nil {
			return model.NewUsageError(err.Error())
		}
		window = d
	}
	store, cfg, name, err := openValidatedLoop(cmd, "bf track cooldown")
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
		err = e.writeText(render.FormatTrackCooldown(res))
	}
	if err != nil {
		return err
	}
	if res.Mode == "check" && !res.OK {
		return exitCodeError{code: model.ExitMiss}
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
	knownSources, serr := records.KnownMemorySources(store, cfg, nil)
	if serr != nil {
		return serr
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
