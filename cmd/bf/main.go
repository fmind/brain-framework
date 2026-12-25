// Command bf manages plain-file second brains, offline search, and continuous loops.
package main

import (
	"context"
	"os"
	"os/signal"
	"runtime/debug"
	"strings"
	"syscall"

	"github.com/fmind/brain-framework/v41/internal/cli"
)

const fallbackVersion = "dev"

// version is overridden at release build time via -X main.version={{.Version}}.
var version string

func effectiveVersion() string {
	if version != "" {
		return strings.TrimPrefix(version, "v")
	}
	if info, ok := debug.ReadBuildInfo(); ok && info.Main.Version != "" && info.Main.Version != "(devel)" {
		return strings.TrimPrefix(info.Main.Version, "v")
	}
	return fallbackVersion
}

func signalContext() (context.Context, func()) {
	ctx, cancel := context.WithCancelCause(context.Background())
	sigCh := make(chan os.Signal, 1)
	signal.Notify(sigCh, os.Interrupt, syscall.SIGTERM)
	go func() {
		select {
		case sig := <-sigCh:
			// Restore default handling so a second signal terminates immediately.
			signal.Stop(sigCh)
			if sig == syscall.SIGTERM {
				cancel(cli.ErrSIGTERM)
			} else {
				cancel(cli.ErrSIGINT)
			}
		case <-ctx.Done():
		}
	}()
	return ctx, func() {
		signal.Stop(sigCh)
		cancel(nil)
	}
}

func main() {
	// Handle SIGPIPE in Go so broken stdout pipes return EPIPE without leaking SIG_IGN to children.
	signal.Notify(make(chan os.Signal, 1), syscall.SIGPIPE)
	ctx, stop := signalContext()
	code := cli.Run(ctx, os.Args, os.Stdout, os.Stderr, effectiveVersion())
	stop()
	os.Exit(code)
}
