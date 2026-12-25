// Package render formats Brain Framework JSON payloads into sanitized,
// display-width-aware plain text, ANSI-styled reports, headless watch streams,
// and strict byte-budgeted batch read output.
package render

import (
	"os"
	"strings"

	"golang.org/x/term"

	"github.com/fmind/brain-framework/v41/internal/model"
)

// ColorProfile selects whether ANSI escape sequences are emitted.
type ColorProfile uint8

const (
	// ColorNone disables ANSI escape sequences.
	ColorNone ColorProfile = 0
	// ColorANSI enables ANSI SGR color sequences.
	ColorANSI ColorProfile = 1
)

// ResolveColorProfile determines the effective terminal color profile honoring
// --color=auto|always|never, --no-color, NO_COLOR, FORCE_COLOR, CLICOLOR_FORCE,
// CLICOLOR=0, TERM=dumb, and TTY status.
func ResolveColorProfile(flagVal string, noColor, isTTY bool) ColorProfile {
	if noColor {
		return ColorNone
	}
	switch strings.ToLower(strings.TrimSpace(flagVal)) {
	case "never":
		return ColorNone
	case "always":
		return ColorANSI
	}
	if _, set := os.LookupEnv("NO_COLOR"); set && os.Getenv("NO_COLOR") != "" {
		return ColorNone
	}
	if v := strings.TrimSpace(os.Getenv("FORCE_COLOR")); v != "" && v != "0" {
		return ColorANSI
	}
	if v := strings.TrimSpace(os.Getenv("CLICOLOR_FORCE")); v != "" && v != "0" {
		return ColorANSI
	}
	if strings.TrimSpace(os.Getenv("CLICOLOR")) == "0" || strings.EqualFold(os.Getenv("TERM"), "dumb") {
		return ColorNone
	}
	if !isTTY {
		return ColorNone
	}
	return ColorANSI
}

// IsTerminalFD reports whether fd is attached to a real terminal.
func IsTerminalFD(fd uintptr) bool {
	return term.IsTerminal(int(fd))
}

// SanitizeText escapes ANSI/ESC, C0/C1, bare CR, and invisible Unicode bidi/tag runes
// so untrusted note/memory/log data cannot spoof terminal output.
func SanitizeText(s string) string {
	return model.EscapeTerminal(s)
}

// SanitizeLine escapes terminal controls and collapses whitespace onto one line.
func SanitizeLine(s string) string {
	return model.EscapeTerminalOneLine(s)
}

// Colorize wraps s with ANSI code when profile enables colors.
func Colorize(profile ColorProfile, code, s string) string {
	if profile <= ColorNone || s == "" {
		return s
	}
	return "\x1b[" + code + "m" + s + "\x1b[0m"
}
