package cli

import (
	"context"
	"os"
	"strings"
	"time"

	"github.com/urfave/cli/v3"

	"github.com/fmind/brain-framework/v45/internal/config"
	"github.com/fmind/brain-framework/v45/internal/eval"
	"github.com/fmind/brain-framework/v45/internal/fsx"
	"github.com/fmind/brain-framework/v45/internal/health"
	"github.com/fmind/brain-framework/v45/internal/model"
	"github.com/fmind/brain-framework/v45/internal/render"
	"github.com/fmind/brain-framework/v45/internal/retrieve"
	"github.com/fmind/brain-framework/v45/internal/tui"
)

func (e *runtimeEnv) cmdQuery() *cli.Command {
	return &cli.Command{
		Name:      "query",
		Category:  "Retrieval",
		Usage:     "Search notes and memory records strictly read-only",
		ArgsUsage: "[TEXT]",
		Flags: []cli.Flag{
			&cli.StringFlag{Name: "kind", Usage: "note or memory"},
			&cli.StringSliceFlag{Name: "scope", Aliases: []string{"s"}, Usage: "repeatable note path or memory source scope"},
			&cli.StringFlag{Name: "type", Usage: "filter by record type"},
			&cli.StringFlag{Name: "status", Usage: "filter by lifecycle status"},
			&cli.StringFlag{Name: "tag", Usage: "filter by tag"},
			&cli.StringFlag{Name: "since", Usage: "earliest ISO date/timestamp"},
			&cli.StringFlag{Name: "until", Usage: "latest ISO date/timestamp"},
			&cli.StringFlag{Name: "links-to", Usage: "records linking to TARGET"},
			&cli.StringFlag{Name: "links-from", Usage: "records linked from TARGET"},
			&cli.StringSliceFlag{Name: "exclude", Usage: "exclude memory source"},
			&cli.BoolFlag{Name: "all-sources", Usage: "include search: exclude sources"},
			&cli.BoolFlag{Name: "all-statuses", Usage: "include done/cancelled actions"},
			&cli.IntFlag{Name: "limit", Aliases: []string{"n"}, Value: 20, Usage: "maximum hits (1..5000)"},
			&cli.BoolFlag{Name: "all", Usage: "return all matching rows"},
			&cli.BoolFlag{Name: "jsonl", Usage: "stream matching hits as JSONL"},
		},
		Action: func(ctx context.Context, cmd *cli.Command) error {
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
			view, err := resolveView(cmd, cfg)
			if err != nil {
				return err
			}
			res, err := retrieve.Query(ctx, store, cfg, retrieve.QueryOptions{
				Query:       strings.Join(cmd.Args().Slice(), " "),
				Kind:        cmd.String("kind"),
				Scopes:      cmd.StringSlice("scope"),
				Type:        cmd.String("type"),
				Status:      cmd.String("status"),
				Tag:         cmd.String("tag"),
				Since:       cmd.String("since"),
				Until:       cmd.String("until"),
				LinksTo:     cmd.String("links-to"),
				LinksFrom:   cmd.String("links-from"),
				Exclude:     cmd.StringSlice("exclude"),
				AllSources:  cmd.Bool("all-sources"),
				AllStatuses: cmd.Bool("all-statuses"),
				View:        view,
				Limit:       cmd.Int("limit"),
				All:         cmd.Bool("all"),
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
			return e.writeText(render.FormatQuery(res, e.colorProfile(cmd)))
		},
	}
}

func (e *runtimeEnv) cmdRead() *cli.Command {
	return &cli.Command{
		Name:      "read",
		Category:  "Retrieval",
		Usage:     "Read notes, sections, aliases, records, outlines, or links",
		ArgsUsage: "TARGET [TARGET...]",
		Flags: []cli.Flag{
			&cli.BoolFlag{Name: "raw", Usage: "print raw body bytes without header"},
			&cli.BoolFlag{Name: "meta", Usage: "return frontmatter metadata only"},
			&cli.BoolFlag{Name: "outline", Usage: "return heading tree with line/byte sizes"},
			&cli.BoolFlag{Name: "full", Usage: "return complete compiled record JSON (requires --json)"},
			&cli.StringFlag{Name: "links", Usage: "resolve link IDs (e.g. 1,3-5 or all)"},
			&cli.BoolFlag{Name: "shallow", Usage: "omit subsection bodies when reading #anchor"},
			&cli.BoolFlag{Name: "no-urls", Usage: "strip URLs while preserving prose labels"},
			&cli.BoolFlag{Name: "link-ids", Usage: "replace link targets with [label][N] markers"},
			&cli.StringFlag{Name: "match", Usage: "filter blocks matching query"},
			&cli.IntFlag{Name: "context", Aliases: []string{"C"}, Usage: "adjacent blocks around --match"},
			&cli.IntFlag{Name: "max-bytes", Usage: "cap single output envelope bytes"},
			&cli.IntFlag{Name: "budget", Usage: "strict total byte budget for plain text output"},
		},
		Action: func(ctx context.Context, cmd *cli.Command) error {
			return e.runReadCommand(ctx, cmd)
		},
	}
}

func (e *runtimeEnv) runReadCommand(ctx context.Context, cmd *cli.Command) error {
	if cmd.Bool("json") && cmd.Bool("raw") {
		return model.NewUsageError("--json and --raw are mutually exclusive")
	}
	format := "text"
	if cmd.Bool("json") {
		format = "json"
	} else if cmd.Bool("raw") {
		format = "raw"
	}
	proj, err := selectReadProjection(cmd)
	if err != nil {
		return err
	}
	if cmd.IsSet("max-bytes") && cmd.Int("max-bytes") <= 0 {
		return model.NewUsageError("--max-bytes must be > 0")
	}
	if cmd.IsSet("budget") && cmd.Int("budget") <= 0 {
		return model.NewUsageError("--budget must be > 0")
	}
	opts := retrieve.ReadOptions{
		Targets:    cmd.Args().Slice(),
		Format:     format,
		Projection: proj,
		LinksSpec:  cmd.String("links"),
		Shallow:    cmd.Bool("shallow"),
		NoURLs:     cmd.Bool("no-urls"),
		LinkIDs:    cmd.Bool("link-ids"),
		Match:      cmd.String("match"),
		Context:    cmd.Int("context"),
		MaxBytes:   cmd.Int("max-bytes"),
		Budget:     cmd.Int("budget"),
	}
	if err := retrieve.ValidateReadOptions(&opts); err != nil {
		return err
	}
	store, cfg, _, err := openBrain(cmd)
	if err != nil {
		return err
	}
	defer func() { _ = store.Close() }()
	opts.View, err = resolveView(cmd, cfg)
	if err != nil {
		return err
	}
	if len(opts.Targets) == 1 && opts.Budget == 0 {
		return e.runSingleRead(ctx, store, cfg, opts)
	}
	batch, err := retrieve.ReadBatch(ctx, store, cfg, opts)
	if err != nil {
		return err
	}
	if opts.Format == "json" {
		err = e.writeJSON(batch)
	} else {
		err = e.writeText(render.FormatBatchRead(batch, opts.Budget))
	}
	if err != nil {
		return err
	}
	if !batch.OK {
		return exitCodeError{code: model.ExitFail}
	}
	return nil
}

func (e *runtimeEnv) runSingleRead(ctx context.Context, store *fsx.Store, cfg *config.Config, opts retrieve.ReadOptions) error {
	env, err := retrieve.ReadOne(ctx, store, cfg, opts, opts.Targets[0])
	if err != nil {
		return err
	}
	if opts.Format == "json" {
		return e.writeJSON(env)
	}
	out := render.FormatRead(env, opts.Format == "raw")
	if opts.Format == "raw" && e.isTTY() {
		out = render.SanitizeText(out)
	}
	return e.writeText(out)
}

func selectReadProjection(cmd *cli.Command) (retrieve.ReadProjection, error) {
	count := 0
	proj := retrieve.ProjDefault
	if cmd.Bool("meta") {
		proj = retrieve.ProjMeta
		count++
	}
	if cmd.Bool("outline") {
		proj = retrieve.ProjOutline
		count++
	}
	if cmd.Bool("full") {
		proj = retrieve.ProjFull
		count++
	}
	if cmd.String("links") != "" {
		proj = retrieve.ProjLinks
		count++
	}
	if count > 1 {
		return proj, model.NewUsageError("--meta, --outline, --full, and --links are mutually exclusive")
	}
	return proj, nil
}

func (e *runtimeEnv) cmdReview() *cli.Command {
	return &cli.Command{
		Name:      "review",
		Category:  "Retrieval",
		Usage:     "Report stale notes and open/due tasks",
		ArgsUsage: "[REF...]",
		Flags: []cli.Flag{
			&cli.StringFlag{Name: "due", Usage: "include tasks due within window (default 30d when bare, or all)"},
			&cli.IntFlag{Name: "limit", Aliases: []string{"n"}, Value: 20, Usage: "maximum stale notes"},
			&cli.BoolFlag{Name: "all", Usage: "return all stale notes"},
		},
		Action: func(ctx context.Context, cmd *cli.Command) error {
			if err := rejectLimitWithAll(cmd); err != nil {
				return err
			}
			store, cfg, _, err := openBrain(cmd)
			if err != nil {
				return err
			}
			defer func() { _ = store.Close() }()
			view, err := resolveView(cmd, cfg)
			if err != nil {
				return err
			}
			res, err := retrieve.Review(ctx, store, cfg, retrieve.ReviewOptions{
				Refs:      cmd.Args().Slice(),
				DueWindow: cmd.String("due"),
				View:      view,
				Limit:     cmd.Int("limit"),
				All:       cmd.Bool("all"),
			})
			if err != nil {
				return err
			}
			if cmd.Bool("json") {
				err = e.writeJSON(res)
			} else {
				err = e.writeText(render.FormatReview(res, e.colorProfile(cmd)))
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

func (e *runtimeEnv) cmdCheck() *cli.Command {
	return &cli.Command{
		Name:     "check",
		Category: "Retrieval",
		Usage:    "Verify brain configuration, loops, notes, links, and memories",
		Flags: []cli.Flag{
			&cli.StringSliceFlag{Name: "only", Usage: "restrict check scope (config, loops, notes, memories)"},
			&cli.BoolFlag{Name: "strict", Usage: "fail on warnings as well as errors (advisories stay non-fatal)"},
			&cli.BoolFlag{Name: "citations", Usage: "verify inline record citations"},
			&cli.IntFlag{Name: "max-section-lines", Usage: "warn when sections exceed N lines"},
			&cli.IntFlag{Name: "max-section-bytes", Usage: "warn when sections exceed N bytes"},
		},
		Action: func(ctx context.Context, cmd *cli.Command) error {
			store, cfg, _, err := openBrain(cmd)
			if err != nil {
				return err
			}
			defer func() { _ = store.Close() }()
			res, err := health.Check(ctx, store, cfg, health.CheckOptions{
				Only:            cmd.StringSlice("only"),
				Strict:          cmd.Bool("strict"),
				Citations:       cmd.Bool("citations"),
				MaxSectionLines: cmd.Int("max-section-lines"),
				MaxSectionBytes: cmd.Int("max-section-bytes"),
			})
			if err != nil {
				return err
			}
			if cmd.Bool("json") {
				err = e.writeJSON(res)
			} else {
				err = e.writeText(render.FormatCheck(res, e.colorProfile(cmd)))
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

func (e *runtimeEnv) cmdDoctor() *cli.Command {
	return &cli.Command{
		Name:     "doctor",
		Category: "Retrieval",
		Usage:    "Run unified read-only health audit across loops, checks, orphans, and optional evals",
		Flags: []cli.Flag{
			&cli.IntFlag{Name: "min-failures", Value: 1, Usage: "ignore failed cycle loops below N consecutive failures"},
			&cli.StringFlag{Name: "failure-grace", Usage: "ignore failed cycle loops that succeeded within duration (e.g. 48h)"},
			&cli.BoolFlag{Name: "strict", Usage: "fail on warnings as well as errors"},
			&cli.BoolFlag{Name: "citations", Usage: "verify inline record citations"},
			&cli.IntFlag{Name: "max-section-lines", Usage: "warn when sections exceed N lines"},
			&cli.IntFlag{Name: "max-section-bytes", Usage: "warn when sections exceed N bytes"},
			&cli.BoolFlag{Name: "eval", Usage: "include retrieval evals in the doctor run"},
			&cli.StringFlag{Name: "eval-file", Value: eval.DefaultFile, Usage: "brain-relative YAML 1.2 eval cases file"},
			&cli.StringFlag{Name: "baseline", Usage: "compare eval results against baseline JSON file"},
			&cli.BoolFlag{Name: "allow-missing-memories", Usage: "skip eval cases whose memory file is absent"},
		},
		Action: func(ctx context.Context, cmd *cli.Command) error {
			if cmd.Args().Len() > 0 {
				return model.NewUsageError("bf doctor does not accept positional arguments")
			}
			minFails := cmd.Int("min-failures")
			if minFails < 1 {
				return model.NewUsageError("--min-failures must be >= 1")
			}
			var failGrace time.Duration
			if raw := strings.TrimSpace(cmd.String("failure-grace")); raw != "" {
				d, derr := model.ParseDuration(raw, "--failure-grace", true)
				if derr != nil {
					return model.NewUsageError(derr.Error())
				}
				failGrace = d
			}
			store, cfg, _, err := openBrain(cmd)
			if err != nil {
				return err
			}
			defer func() { _ = store.Close() }()
			res, err := health.Doctor(ctx, store, cfg, health.DoctorOptions{
				MinFailures:          minFails,
				FailureGrace:         failGrace,
				Strict:               cmd.Bool("strict"),
				Citations:            cmd.Bool("citations"),
				MaxSectionLines:      cmd.Int("max-section-lines"),
				MaxSectionBytes:      cmd.Int("max-section-bytes"),
				RunEval:              cmd.Bool("eval"),
				EvalFile:             cmd.String("eval-file"),
				BaselinePath:         cmd.String("baseline"),
				AllowMissingMemories: cmd.Bool("allow-missing-memories"),
				Version:              e.version,
			})
			if err != nil {
				return err
			}
			if cmd.Bool("json") {
				err = e.writeJSON(res)
			} else {
				err = e.writeText(render.FormatDoctor(res, e.colorProfile(cmd)))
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

func (e *runtimeEnv) cmdEval() *cli.Command {
	return &cli.Command{
		Name:      "eval",
		Category:  "Retrieval",
		Usage:     "Run deterministic in-process retrieval evaluation cases",
		ArgsUsage: "[FILE]",
		Flags: []cli.Flag{
			&cli.BoolFlag{Name: "allow-missing-memories", Usage: "skip cases whose declared memory source file is absent"},
			&cli.StringFlag{Name: "baseline", Usage: "compare results against baseline JSON file"},
			&cli.BoolFlag{Name: "update-baseline", Usage: "write baseline JSON when eval passes without regressions or rank/MRR drops"},
			&cli.BoolFlag{Name: "verbose", Aliases: []string{"v"}, Usage: "print passing and skipped cases alongside failures"},
		},
		Action: func(ctx context.Context, cmd *cli.Command) error {
			if cmd.Args().Len() > 1 {
				return model.NewUsageError("bf eval accepts at most one FILE argument")
			}
			evalFile := eval.DefaultFile
			if cmd.Args().Len() == 1 {
				evalFile = cmd.Args().First()
			}
			store, cfg, _, err := openBrain(cmd)
			if err != nil {
				return err
			}
			defer func() { _ = store.Close() }()
			res, err := eval.Run(ctx, store, cfg, eval.Options{
				File:                 evalFile,
				AllowMissingMemories: cmd.Bool("allow-missing-memories"),
				Version:              e.version,
				BaselinePath:         cmd.String("baseline"),
				UpdateBaseline:       cmd.Bool("update-baseline"),
			})
			if err != nil {
				return err
			}
			if cmd.Bool("json") {
				err = e.writeJSON(res)
			} else {
				err = e.writeText(render.FormatEval(res, cmd.Bool("verbose"), e.colorProfile(cmd)))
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

func (e *runtimeEnv) cmdStatus() *cli.Command {
	return &cli.Command{
		Name:     "status",
		Category: "Retrieval",
		Usage:    "Show read-only brain health, index freshness, and loop attention",
		Flags: []cli.Flag{
			&cli.BoolFlag{Name: "loops", Usage: "include full loop table"},
			&cli.BoolFlag{Name: "failed", Usage: "show only attention/failed loops"},
			&cli.StringFlag{Name: "group", Usage: "filter loops by group"},
			&cli.StringFlag{Name: "pool", Usage: "filter loops by concurrency pool"},
			&cli.BoolFlag{Name: "verbose", Aliases: []string{"v"}, Usage: "include full details"},
			&cli.IntFlag{Name: "min-failures", Value: 1, Usage: "ignore failed cycle loops below N consecutive failures"},
			&cli.StringFlag{Name: "failure-grace", Usage: "ignore failed cycle loops that succeeded within duration (e.g. 48h)"},
			&cli.StringFlag{Name: "every", Usage: "poll read-only status on interval (e.g. 2s, 5s)"},
		},
		Action: func(ctx context.Context, cmd *cli.Command) error {
			return e.runStatusCommand(ctx, cmd)
		},
	}
}

func (e *runtimeEnv) runStatusCommand(ctx context.Context, cmd *cli.Command) error {
	if cmd.Args().Len() > 0 {
		return model.NewUsageError("bf status does not accept positional arguments")
	}
	var every time.Duration
	everyRaw := strings.TrimSpace(cmd.String("every"))
	if cmd.IsSet("every") || everyRaw != "" {
		d, err := model.ParseDuration(everyRaw, "--every", false)
		if err != nil {
			return model.NewUsageError(err.Error())
		}
		every = d
		if cmd.String("view") != "" {
			return model.NewUsageError("--every cannot be combined with --view")
		}
	}
	if err := forbidActiveView(cmd); err != nil {
		return err
	}
	minFails := cmd.Int("min-failures")
	if minFails < 1 {
		return model.NewUsageError("--min-failures must be >= 1")
	}
	var failGrace time.Duration
	if raw := strings.TrimSpace(cmd.String("failure-grace")); raw != "" {
		d, derr := model.ParseDuration(raw, "--failure-grace", true)
		if derr != nil {
			return model.NewUsageError(derr.Error())
		}
		failGrace = d
	}
	opts := health.StatusOptions{
		Loops:        cmd.Bool("loops"),
		FailedOnly:   cmd.Bool("failed"),
		Group:        cmd.String("group"),
		Pool:         cmd.String("pool"),
		Verbose:      cmd.Bool("verbose"),
		MinFailures:  minFails,
		FailureGrace: failGrace,
	}
	if every > 0 {
		if !cmd.Bool("json") && e.isInteractiveTTY() {
			return e.runStatusWatchTUI(ctx, cmd, opts, every)
		}
		return e.pollStatusReadOnly(ctx, cmd, opts, every)
	}
	store, cfg, inside, err := openBrain(cmd)
	if err != nil {
		return err
	}
	defer func() { _ = store.Close() }()
	view, err := resolveView(cmd, cfg)
	if err != nil {
		return err
	}
	opts.View = view
	opts.InsideBrain = inside
	res, err := health.Status(ctx, store, cfg, opts)
	if err != nil {
		return err
	}
	if cmd.Bool("json") {
		return e.writeJSON(res)
	}
	return e.writeText(render.FormatStatus(res, e.colorProfile(cmd)))
}

func (e *runtimeEnv) runStatusWatchTUI(ctx context.Context, cmd *cli.Command, opts health.StatusOptions, every time.Duration) error {
	store, cfg, _, err := openBrain(cmd)
	if err != nil {
		return err
	}
	brainName := cfg.Name
	_ = store.Close()

	stateFilter := "all"
	if opts.FailedOnly {
		stateFilter = "attention"
	}
	envVars := os.Environ()
	noColor := e.colorProfile(cmd) == render.ColorNone
	reason, tuiErr := tui.Run(ctx, tui.Options{
		Title:              "bf status · " + brainName,
		WatchMode:          false,
		Source:             tui.NewStatusSource(func() (*fsx.Store, *config.Config, bool, error) { return openBrain(cmd) }, opts),
		RefreshInterval:    every,
		InitialStateFilter: stateFilter,
		InitialGroupFilter: opts.Group,
		InitialPoolFilter:  opts.Pool,
		AltScreen:          true,
		Dark:               tui.DetectInitialDark(envVars),
		NoColor:            noColor,
		Input:              e.tuiInput(),
		Output:             e.stdout,
		Env:                envVars,
	})
	if reason == tui.ExitInterrupt {
		return exitCodeError{code: model.ExitSIGINT}
	}
	if ctx.Err() != nil {
		return mapSignalOrOutcome(ctx, watchOutcome{})
	}
	if tuiErr != nil {
		return tuiErr
	}
	return nil
}

func (e *runtimeEnv) pollStatusReadOnly(ctx context.Context, cmd *cli.Command, opts health.StatusOptions, every time.Duration) error {
	ticker := time.NewTicker(every)
	defer ticker.Stop()
	for {
		s, c, ins, err := openBrain(cmd)
		if err != nil {
			return err
		}
		o := opts
		o.InsideBrain = ins
		o.Now = time.Now().UTC()
		res, serr := health.Status(ctx, s, c, o)
		_ = s.Close()
		if serr != nil {
			return serr
		}
		if cmd.Bool("json") {
			if err := e.writeJSON(res); err != nil {
				return err
			}
		} else {
			prefix := ""
			if e.isTTY() {
				prefix = "\x1b[H\x1b[2J"
			}
			if err := e.writeText(prefix + render.FormatStatus(res, e.colorProfile(cmd))); err != nil {
				return err
			}
		}
		select {
		case <-ctx.Done():
			return mapSignalOrOutcome(ctx, watchOutcome{})
		case <-ticker.C:
		}
	}
}
