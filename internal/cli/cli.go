// Package cli implements the urfave/cli/v3 command surface for bf.
package cli

import (
	"context"
	"errors"
	"fmt"
	"io"
	"os"
	"slices"
	"strconv"
	"strings"

	"github.com/urfave/cli/v3"

	"github.com/fmind/brain-framework/v44/internal/config"
	"github.com/fmind/brain-framework/v44/internal/fsx"
	"github.com/fmind/brain-framework/v44/internal/model"
	"github.com/fmind/brain-framework/v44/internal/render"
)

// ErrSIGINT signals exit code 130 when interrupted by os.Interrupt.
var ErrSIGINT = errors.New("interrupted by SIGINT")

// ErrSIGTERM signals exit code 143 when terminated by SIGTERM.
var ErrSIGTERM = errors.New("terminated by SIGTERM")

type exitCodeError struct {
	code int
	err  error
}

func (e exitCodeError) Error() string {
	if e.err == nil {
		return fmt.Sprintf("exit %d", e.code)
	}
	return e.err.Error()
}

func (e exitCodeError) Unwrap() error { return e.err }

type runtimeEnv struct {
	stdin       io.Reader
	stdout      io.Writer
	stderr      io.Writer
	version     string
	passthrough []string
}

// Run executes bf with the supplied argv, streams, and version string.
func Run(ctx context.Context, args []string, stdout, stderr io.Writer, version string) int {
	env := &runtimeEnv{stdout: stdout, stderr: stderr, version: version}
	root := buildRootCommand(env)
	normArgs, passthrough, isRun := normalizeCLIArgs(args, root)
	if isRun {
		env.passthrough = passthrough
	} else if len(passthrough) > 0 {
		normArgs = append(normArgs, "--")
		normArgs = append(normArgs, passthrough...)
	}
	if err := root.Run(ctx, normArgs); err != nil {
		return env.handleError(ctx, normArgs, err)
	}
	if errors.Is(context.Cause(ctx), ErrSIGINT) {
		return model.ExitSIGINT
	}
	if errors.Is(context.Cause(ctx), ErrSIGTERM) {
		return model.ExitSIGTERM
	}
	return model.ExitOK
}

func buildRootCommand(env *runtimeEnv) *cli.Command {
	root := &cli.Command{
		Name:                  "bf",
		Usage:                 "Plain-file second brains, offline search, and continuous loops",
		Version:               env.version,
		HideVersion:           true,
		Writer:                env.stdout,
		ErrWriter:             env.stderr,
		EnableShellCompletion: true,
		ExitErrHandler:        func(_ context.Context, _ *cli.Command, _ error) {},
		Action: func(_ context.Context, cmd *cli.Command) error {
			if cmd.Bool("version") {
				return env.writeText(fmt.Sprintf("bf %s\n", env.version))
			}
			if cmd.Args().Len() > 0 {
				return model.NewUsageError(fmt.Sprintf("unknown command %q", cmd.Args().First()))
			}
			return cli.ShowAppHelp(cmd)
		},
		Flags: []cli.Flag{
			&cli.BoolFlag{Name: "version", Usage: "print the version", Local: true},
			&cli.StringFlag{Name: "brain", Usage: "brain root directory"},
			&cli.BoolFlag{Name: "json", Usage: "emit structured JSON output"},
			&cli.StringFlag{Name: "view", Usage: "restrict command to a declared view"},
			&cli.StringFlag{Name: "color", Value: "auto", Usage: "color mode (auto, always, never)"},
			&cli.BoolFlag{Name: "no-color", Usage: "disable ANSI color output"},
		},
		OnUsageError: func(_ context.Context, _ *cli.Command, err error, _ bool) error {
			return model.NewUsageError(err.Error())
		},
		Commands: []*cli.Command{
			env.cmdInit(),
			env.cmdBuild(),
			env.cmdIngest(),
			env.cmdSchema(),
			env.cmdQuery(),
			env.cmdRead(),
			env.cmdReview(),
			env.cmdCheck(),
			env.cmdDoctor(),
			env.cmdEval(),
			env.cmdStatus(),
			env.cmdView(),
			env.cmdRun(),
			env.cmdWatch(),
			env.cmdPause(),
			env.cmdResume(),
			env.cmdEmit(),
			env.cmdEvents(),
			env.cmdLogs(),
			env.cmdState(),
		},
	}
	for _, c := range root.Commands {
		c.OnUsageError = func(_ context.Context, _ *cli.Command, err error, _ bool) error {
			return model.NewUsageError(err.Error())
		}
		for _, sub := range c.Commands {
			sub.OnUsageError = func(_ context.Context, _ *cli.Command, err error, _ bool) error {
				return model.NewUsageError(err.Error())
			}
		}
	}
	return root
}

// normalizeCLIArgs splits "--" passthrough, rewrites bare `review --due` to `--due=30d`,
// and interleaves flags appearing after positional args using value flags derived from root.
func normalizeCLIArgs(args []string, root *cli.Command) (norm, passthrough []string, isRun bool) {
	before, after := SplitPassthrough(args)
	if len(before) <= 2 {
		return before, after, len(before) >= 2 && before[1] == "run"
	}
	globalVal := collectValueFlags(root.Flags)
	cmdIdx := findSubcommandIndex(before, globalVal)
	if cmdIdx < 0 {
		return before, after, false
	}
	cmd := findCommand(root.Commands, before[cmdIdx])
	if cmd == nil {
		return before, after, false
	}
	isRun = cmd.Name == "run"
	start := cmdIdx + 1
	valFlags := collectValueFlags(root.Flags)
	addValueFlags(valFlags, cmd.Flags)
	prefix := append([]string{}, before[:start]...)
	if len(cmd.Commands) > 0 {
		subIdx := findSubcommandAfterFlags(before, start, valFlags)
		if subIdx >= 0 {
			if sub := findCommand(cmd.Commands, before[subIdx]); sub != nil {
				addValueFlags(valFlags, sub.Flags)
				prefix = append(prefix, before[start:subIdx]...)
				prefix = append(prefix, before[subIdx])
				start = subIdx + 1
			}
		}
	}
	tail := before[start:]
	switch cmd.Name {
	case "review":
		tail = rewriteBareDueFlag(tail)
	case "status":
		tail = rewriteBareWatchFlag(tail)
	}
	interleaved := InterleaveArgs(tail, valFlags)
	out := make([]string, 0, len(prefix)+len(interleaved))
	out = append(out, prefix...)
	out = append(out, interleaved...)
	return out, after, isRun
}

func findSubcommandAfterFlags(args []string, start int, valFlags map[string]bool) int {
	for i := start; i < len(args); i++ {
		tok := args[i]
		if tok == "--" {
			return -1
		}
		if strings.HasPrefix(tok, "-") {
			if !strings.Contains(tok, "=") && valFlags[tok] {
				i++
			}
			continue
		}
		return i
	}
	return -1
}

func rewriteBareDueFlag(args []string) []string {
	out := make([]string, len(args))
	copy(out, args)
	for i := range out {
		if out[i] != "--due" {
			continue
		}
		if i+1 == len(out) || strings.HasPrefix(out[i+1], "-") {
			out[i] = "--due=30d"
		}
	}
	return out
}

func rewriteBareWatchFlag(args []string) []string {
	out := make([]string, len(args))
	copy(out, args)
	for i := range out {
		if out[i] != "--watch" {
			continue
		}
		if i+1 == len(out) {
			out[i] = "--watch=2"
			continue
		}
		if strings.HasPrefix(out[i+1], "-") {
			if _, err := strconv.Atoi(out[i+1]); err != nil {
				out[i] = "--watch=2"
			}
		}
	}
	return out
}

func findSubcommandIndex(args []string, globalVal map[string]bool) int {
	for i := 1; i < len(args); i++ {
		tok := args[i]
		if tok == "--" {
			return -1
		}
		if strings.HasPrefix(tok, "-") {
			if !strings.Contains(tok, "=") && globalVal[tok] {
				i++
			}
			continue
		}
		return i
	}
	return -1
}

func findCommand(cmds []*cli.Command, name string) *cli.Command {
	for _, c := range cmds {
		if c.Name == name || slices.Contains(c.Aliases, name) {
			return c
		}
	}
	return nil
}

func collectValueFlags(flags []cli.Flag) map[string]bool {
	out := map[string]bool{}
	addValueFlags(out, flags)
	return out
}

func addValueFlags(dst map[string]bool, flags []cli.Flag) {
	for _, f := range flags {
		if _, isBool := f.(*cli.BoolFlag); isBool {
			continue
		}
		for _, n := range f.Names() {
			if len(n) == 1 {
				dst["-"+n] = true
			} else {
				dst["--"+n] = true
			}
		}
	}
}

func (e *runtimeEnv) handleError(ctx context.Context, args []string, err error) int {
	if errors.Is(context.Cause(ctx), ErrSIGINT) {
		return model.ExitSIGINT
	}
	if errors.Is(context.Cause(ctx), ErrSIGTERM) {
		return model.ExitSIGTERM
	}
	if ec, ok := errors.AsType[exitCodeError](err); ok {
		return ec.code
	}
	code := model.ExitCodeOf(err)
	errCode, hint := model.ErrorCodeOf(err)
	msg := err.Error()
	if ae, ok := errors.AsType[*model.AppError](err); ok {
		msg = ae.Message
	}
	if isJSONErrorMode(args) {
		payload := struct {
			ErrorCode string `json:"error_code"`
			Message   string `json:"message"`
			Hint      string `json:"hint,omitempty"`
		}{
			ErrorCode: errCode,
			Message:   model.EscapeTerminalOneLine(msg),
		}
		if hint != "" {
			payload.Hint = model.EscapeTerminalOneLine(hint)
		}
		if raw, merr := model.EncodeJSONLine(payload); merr == nil {
			_, _ = e.stderr.Write(raw)
			return code
		}
	}
	_, _ = fmt.Fprintf(e.stderr, "bf: %s\n", model.EscapeTerminalOneLine(msg))
	if hint != "" {
		_, _ = fmt.Fprintf(e.stderr, "hint: %s\n", model.EscapeTerminalOneLine(hint))
	}
	return code
}

func isJSONErrorMode(args []string) bool {
	jsonMode := false
	for i := 1; i < len(args); i++ {
		tok := args[i]
		if tok == "--" {
			break
		}
		switch tok {
		case "--json", "--json=true":
			jsonMode = true
		case "--json=false":
			jsonMode = false
		}
	}
	return jsonMode
}

func (e *runtimeEnv) isTTY() bool {
	if f, ok := e.stdout.(*os.File); ok {
		return render.IsTerminalFD(f.Fd())
	}
	return false
}

func (e *runtimeEnv) isInteractiveTTY() bool {
	return e.isTTY() && !strings.EqualFold(os.Getenv("TERM"), "dumb")
}

func (e *runtimeEnv) tuiInput() io.Reader {
	if e.stdin != nil {
		return e.stdin
	}
	return os.Stdin
}

func (e *runtimeEnv) colorProfile(cmd *cli.Command) render.ColorProfile {
	return render.ResolveColorProfile(cmd.String("color"), cmd.Bool("no-color"), e.isTTY())
}

func (e *runtimeEnv) writeJSON(val any) error {
	var raw []byte
	var err error
	if e.isTTY() && !strings.EqualFold(os.Getenv("TERM"), "dumb") {
		raw, err = model.EncodeJSONPretty(val)
		if err == nil {
			raw = append(raw, '\n')
		}
	} else {
		raw, err = model.EncodeJSONLine(val)
	}
	if err != nil {
		return err
	}
	_, err = e.stdout.Write(raw)
	return err
}

func (e *runtimeEnv) writeJSONL(val any) error {
	raw, err := model.EncodeJSONLine(val)
	if err != nil {
		return err
	}
	_, err = e.stdout.Write(raw)
	return err
}

func (e *runtimeEnv) writeText(s string) error {
	_, err := io.WriteString(e.stdout, s)
	return err
}

func forbidActiveView(cmd *cli.Command) error {
	activeView := strings.TrimSpace(os.Getenv("BF_VIEW"))
	source := "BF_VIEW"
	if activeView == "" {
		activeView = strings.TrimSpace(cmd.String("view"))
		source = "--view"
	}
	if activeView == "" {
		return nil
	}
	name := cmd.Name
	switch name {
	case "query", "read", "review":
		return nil
	case "status":
		if cmd.IsSet("watch") || cmd.Bool("loops") || cmd.Bool("failed") || cmd.String("group") != "" || cmd.String("pool") != "" {
			return model.NewUsageError(source + " forbids status --watch, --loops, --failed, --group, and --pool")
		}
		return nil
	default:
		return model.NewUsageError(fmt.Sprintf("command %q is forbidden while %s is active", name, source))
	}
}

func openBrain(cmd *cli.Command) (*fsx.Store, *config.Config, bool, error) {
	if err := forbidActiveView(cmd); err != nil {
		return nil, nil, false, err
	}
	explicit := strings.TrimSpace(cmd.String("brain"))
	disc, err := config.DiscoverBrain(explicit, "", os.Getenv("BF_BRAIN"), os.Getenv("BF_VIEW"))
	if err != nil {
		return nil, nil, false, err
	}
	store, err := fsx.OpenStore(disc.Root)
	if err != nil {
		return nil, nil, false, err
	}
	cfg, err := config.Load(store)
	if err != nil {
		_ = store.Close()
		return nil, nil, false, err
	}
	return store, cfg, disc.Inside, nil
}

func resolveView(cmd *cli.Command, cfg *config.Config) (*config.ViewSpec, error) {
	return config.ResolveView(cfg, cmd.String("view"), os.Getenv("BF_VIEW"))
}

func rejectLimitWithAll(cmd *cli.Command) error {
	if cmd.IsSet("limit") && cmd.Bool("all") {
		return model.NewUsageError("--limit and --all are mutually exclusive")
	}
	return nil
}
