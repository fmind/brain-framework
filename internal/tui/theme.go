// Package tui provides an opt-in, strictly read-only Bubble Tea v2 cockpit
// for bf watch and bf status --every.
package tui

import (
	"image/color"
	"slices"
	"strconv"
	"strings"

	"charm.land/lipgloss/v2"
	"github.com/fmind/theme/v17/palette"
)

// Theme holds adaptive semantic colors and styles for light and dark terminals.
type Theme struct {
	IsDark bool

	Primary  color.Color
	Focus    color.Color
	AccentBG color.Color
	Muted    color.Color
	Border   color.Color
	OK       color.Color
	Err      color.Color
	Warn     color.Color
	Run      color.Color

	BadgeErr lipgloss.Style

	TabActive   lipgloss.Style
	TabInactive lipgloss.Style

	TableHeader lipgloss.Style
	RowSelected lipgloss.Style
	RowMarker   lipgloss.Style

	TextStyle   lipgloss.Style
	MutedStyle  lipgloss.Style
	BoldStyle   lipgloss.Style
	OKStyle     lipgloss.Style
	ErrStyle    lipgloss.Style
	WarnStyle   lipgloss.Style
	RunStyle    lipgloss.Style
	AccentStyle lipgloss.Style
	KindStyle   lipgloss.Style
	BorderStyle lipgloss.Style
}

// DefaultTheme constructs the canonical Fmind light palette from fmind/theme (DESIGN.md)
// paired with a contrast-calibrated dark adaptation.
func DefaultTheme(isDark bool) Theme {
	ld := lipgloss.LightDark(isDark)

	primary := ld(lipgloss.Color(palette.Primary), lipgloss.Color("#8AB4F8"))
	focus := ld(lipgloss.Color(palette.Focus), lipgloss.Color("#669DF6"))
	accentBG := ld(lipgloss.Color(palette.Selection), lipgloss.Color("#1F375B"))
	accent2 := ld(lipgloss.Color(palette.Type), lipgloss.Color("#D7AEFB"))
	text := ld(lipgloss.Color(palette.Foreground), lipgloss.Color("#E8EAED"))
	muted := ld(lipgloss.Color(palette.Muted), lipgloss.Color("#9AA0A6"))
	border := ld(lipgloss.Color(palette.Separator), lipgloss.Color("#5F6368"))
	okCol := ld(lipgloss.Color(palette.Success), lipgloss.Color("#81C995"))
	errCol := ld(lipgloss.Color(palette.Error), lipgloss.Color("#F28B82"))
	errBG := ld(lipgloss.Color(palette.ErrorSurface), lipgloss.Color("#4A1D1B"))
	warnCol := ld(lipgloss.Color(palette.Warning), lipgloss.Color("#FDD663"))
	runCol := ld(lipgloss.Color(palette.Information), lipgloss.Color("#78D9EC"))

	return Theme{
		IsDark: isDark,

		Primary:  primary,
		Focus:    focus,
		AccentBG: accentBG,
		Muted:    muted,
		Border:   border,
		OK:       okCol,
		Err:      errCol,
		Warn:     warnCol,
		Run:      runCol,

		BadgeErr: lipgloss.NewStyle().Bold(true).Foreground(errCol).Background(errBG).Padding(0, 1),

		TabActive:   lipgloss.NewStyle().Bold(true).Foreground(primary).Underline(true),
		TabInactive: lipgloss.NewStyle().Foreground(muted),

		TableHeader: lipgloss.NewStyle().Bold(true).Foreground(muted),
		RowSelected: lipgloss.NewStyle().Foreground(text).Background(accentBG),
		RowMarker:   lipgloss.NewStyle().Bold(true).Foreground(focus).Background(accentBG),

		TextStyle:   lipgloss.NewStyle().Foreground(text),
		MutedStyle:  lipgloss.NewStyle().Foreground(muted),
		BoldStyle:   lipgloss.NewStyle().Bold(true).Foreground(text),
		OKStyle:     lipgloss.NewStyle().Foreground(okCol),
		ErrStyle:    lipgloss.NewStyle().Foreground(errCol),
		WarnStyle:   lipgloss.NewStyle().Foreground(warnCol),
		RunStyle:    lipgloss.NewStyle().Foreground(runCol),
		AccentStyle: lipgloss.NewStyle().Bold(true).Foreground(primary),
		KindStyle:   lipgloss.NewStyle().Foreground(accent2),
		BorderStyle: lipgloss.NewStyle().Foreground(border),
	}
}

// DetectInitialDark derives an initial background polarity from COLORFGBG
// before tea.BackgroundColorMsg completes its terminal query.
func DetectInitialDark(env []string) bool {
	for _, kv := range env {
		val, ok := strings.CutPrefix(kv, "COLORFGBG=")
		if !ok {
			continue
		}
		parts := strings.Split(val, ";")
		for _, raw := range slices.Backward(parts) {
			tok := strings.TrimSpace(raw)
			if tok == "" {
				continue
			}
			bg, err := strconv.Atoi(tok)
			if err != nil {
				return true
			}
			switch bg {
			case 7, 9, 10, 11, 12, 13, 14, 15:
				return false
			default:
				return true
			}
		}
	}
	return true
}
