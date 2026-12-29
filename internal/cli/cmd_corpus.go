package cli

import (
	"context"
	"fmt"
	"io"
	"strings"

	"github.com/urfave/cli/v3"

	"github.com/fmind/brain-framework/v45/internal/config"
	"github.com/fmind/brain-framework/v45/internal/fsx"
	"github.com/fmind/brain-framework/v45/internal/model"
	"github.com/fmind/brain-framework/v45/internal/records"
	"github.com/fmind/brain-framework/v45/internal/render"
	"github.com/fmind/brain-framework/v45/internal/state"
)

func (e *runtimeEnv) cmdInit() *cli.Command {
	return &cli.Command{
		Name:      "init",
		Category:  "Corpus",
		Usage:     "Initialize a new Brain Framework directory",
		ArgsUsage: "[DIR]",
		Flags: []cli.Flag{
			&cli.StringFlag{Name: "name", Usage: "brain identifier (default: directory name)"},
			&cli.StringFlag{Name: "description", Usage: "short brain description"},
		},
		Action: func(ctx context.Context, cmd *cli.Command) error {
			if err := forbidActiveView(cmd); err != nil {
				return err
			}
			dir := "."
			if cmd.Args().Len() > 0 {
				dir = cmd.Args().First()
			}
			if cmd.Args().Len() > 1 {
				return model.NewUsageError("bf init accepts at most one DIR argument")
			}
			res, err := records.InitBrain(ctx, dir, strings.TrimSpace(cmd.String("name")), cmd.String("description"), e.version)
			if err != nil {
				return err
			}
			if cmd.Bool("json") {
				return e.writeJSON(res)
			}
			return e.writeText(fmt.Sprintf("initialized %s at %s\n", render.SanitizeLine(res.Brain), render.SanitizeLine(res.Root)))
		},
	}
}

func (e *runtimeEnv) cmdBuild() *cli.Command {
	return &cli.Command{
		Name:     "build",
		Category: "Corpus",
		Usage:    "Compile Markdown notes into memories/_notes.jsonl and sync SQLite FTS5 cache",
		Flags: []cli.Flag{
			&cli.BoolFlag{Name: "dry-run", Usage: "validate and preview changes without writing"},
		},
		Action: func(ctx context.Context, cmd *cli.Command) error {
			store, cfg, _, err := openBrain(cmd)
			if err != nil {
				return err
			}
			defer func() { _ = store.Close() }()
			bus := state.NewEventBus(store)
			res, err := records.BuildNotes(ctx, store, cfg, e.version, cmd.Bool("dry-run"), func(kind, source string, data map[string]any) error { //allow:dynamic-map records event callback carries schema-less event payloads
				_, _, eerr := bus.EmitBatch(source, []state.EventEntry{{Kind: kind, Data: data}}, state.EmitOptions{})
				return eerr
			})
			if err != nil {
				return err
			}
			if cmd.Bool("json") {
				err = e.writeJSON(res)
			} else {
				err = e.writeText(render.FormatBuild(res, e.colorProfile(cmd)))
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

func (e *runtimeEnv) cmdIngest() *cli.Command {
	return &cli.Command{
		Name:      "ingest",
		Category:  "Corpus",
		Usage:     "Ingest validated JSON/JSONL records into memories/<source>.jsonl",
		ArgsUsage: "SOURCE",
		Flags: []cli.Flag{
			&cli.StringFlag{Name: "mode", Value: "upsert", Usage: "upsert or snapshot"},
			&cli.StringFlag{Name: "schema", Usage: "override optional schemas/<name>.json"},
			&cli.StringFlag{Name: "file", Usage: "read input payload from file instead of stdin"},
			&cli.BoolFlag{Name: "allow-removal", Usage: "confirm large snapshot removals"},
			&cli.BoolFlag{Name: "dry-run", Usage: "validate and preview counts without writing"},
		},
		Action: func(ctx context.Context, cmd *cli.Command) error {
			if cmd.Args().Len() != 1 {
				return model.NewUsageError("bf ingest requires exactly one SOURCE argument")
			}
			src := cmd.Args().First()
			store, cfg, _, err := openBrain(cmd)
			if err != nil {
				return err
			}
			defer func() { _ = store.Close() }()
			payload, err := readIngestPayload(cmd.String("file"), e.tuiInput())
			if err != nil {
				return err
			}
			bus := state.NewEventBus(store)
			res, err := records.Ingest(ctx, store, cfg, payload, records.IngestOptions{
				Source:       src,
				Mode:         cmd.String("mode"),
				SchemaName:   cmd.String("schema"),
				AllowRemoval: cmd.Bool("allow-removal"),
				DryRun:       cmd.Bool("dry-run"),
				BuildSig:     records.BuildSignature(store, cfg, e.version),
				EmitEvent: func(kind, source string, data map[string]any) error { //allow:dynamic-map records event callback carries schema-less event payloads
					_, _, eerr := bus.EmitBatch(source, []state.EventEntry{{Kind: kind, Data: data}}, state.EmitOptions{})
					return eerr
				},
			})
			if err != nil {
				return err
			}
			if cmd.Bool("json") {
				return e.writeJSON(res)
			}
			return e.writeText(render.FormatIngest(res, e.colorProfile(cmd)))
		},
	}
}

func readIngestPayload(filePath string, stdin io.Reader) ([]byte, error) {
	if filePath != "" {
		f, _, err := fsx.OpenRegularAbsNoFollow(filePath, false)
		if err != nil {
			return nil, model.NewRuntimeError("io_error", err.Error(), err)
		}
		defer func() { _ = f.Close() }()
		data, err := io.ReadAll(io.LimitReader(f, model.MaxBatch+1))
		if err != nil {
			return nil, model.NewRuntimeError("io_error", err.Error(), err)
		}
		if int64(len(data)) > model.MaxBatch {
			return nil, model.NewRuntimeError("batch_too_large", "ingest file exceeds 16 MiB limit", nil)
		}
		return data, nil
	}
	data, err := io.ReadAll(io.LimitReader(stdin, model.MaxBatch+1))
	if err != nil {
		return nil, err
	}
	if int64(len(data)) > model.MaxBatch {
		return nil, model.NewRuntimeError("batch_too_large", "ingest stdin exceeds 16 MiB limit", nil)
	}
	return data, nil
}

func (e *runtimeEnv) cmdExport() *cli.Command {
	return &cli.Command{
		Name:      "export",
		Category:  "Corpus",
		Usage:     "Materialize a scrubbed standalone brain from VIEW into DEST",
		ArgsUsage: "VIEW DEST",
		Flags: []cli.Flag{
			&cli.BoolFlag{Name: "force", Usage: "rebuild even if fingerprint matches"},
			&cli.BoolFlag{Name: "dry-run", Usage: "count exportable notes and sources without writing"},
		},
		Action: func(ctx context.Context, cmd *cli.Command) error {
			if cmd.Args().Len() != 2 {
				return model.NewUsageError("bf export requires VIEW and DEST arguments")
			}
			store, cfg, _, err := openBrain(cmd)
			if err != nil {
				return err
			}
			defer func() { _ = store.Close() }()
			res, err := records.ExportView(ctx, store, cfg, e.version, records.ExportViewOptions{
				ViewName: cmd.Args().Get(0),
				Dest:     cmd.Args().Get(1),
				Force:    cmd.Bool("force"),
				DryRun:   cmd.Bool("dry-run"),
			})
			if err != nil {
				return err
			}
			if cmd.Bool("json") {
				return e.writeJSON(res)
			}
			return e.writeText(render.FormatExportView(res))
		},
	}
}

func (e *runtimeEnv) cmdSchema() *cli.Command {
	return &cli.Command{
		Name:      "schema",
		Category:  "Corpus",
		Usage:     "Print embedded JSON Schema for bf.yaml, records, or eval cases",
		ArgsUsage: "[bf|record|eval]",
		Action: func(_ context.Context, cmd *cli.Command) error {
			target := "bf"
			if cmd.Args().Len() > 0 {
				target = strings.TrimSpace(cmd.Args().First())
			}
			raw, err := config.BuiltinSchemaBytes(target)
			if err != nil {
				return model.NewUsageError(err.Error())
			}
			return e.writeText(string(raw))
		},
	}
}
