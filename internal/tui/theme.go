// Package tui provides an opt-in, strictly read-only Bubble Tea v2 cockpit
// for bf watch and bf status --watch.
package tui

import (
	"image/color"
	"slices"
	"strconv"
	"strings"

	"charm.land/lipgloss/v2"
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

// DefaultTheme constructs the canonical Fmind light palette from ~/fmind/theme/DESIGN.md
// paired with a contrast-calibrated dark adaptation.
func DefaultTheme(isDark bool) Theme {
	ld := lipgloss.LightDark(isDark)

	primary := ld(lipgloss.Color("#174EA6"), lipgloss.Color("#8AB4F8"))
	focus := ld(lipgloss.Color("#4285F4"), lipgloss.Color("#669DF6"))
	accentBG := ld(lipgloss.Color("#D2E3FC"), lipgloss.Color("#1F375B"))
	accent2 := ld(lipgloss.Color("#681DA8"), lipgloss.Color("#D7AEFB"))
	text := ld(lipgloss.Color("#202124"), lipgloss.Color("#E8EAED"))
	muted := ld(lipgloss.Color("#595D62"), lipgloss.Color("#9AA0A6"))
	border := ld(lipgloss.Color("#9AA0A6"), lipgloss.Color("#5F6368"))
	okCol := ld(lipgloss.Color("#0D652D"), lipgloss.Color("#81C995"))
	errCol := ld(lipgloss.Color("#A50E0E"), lipgloss.Color("#F28B82"))
	errBG := ld(lipgloss.Color("#FAD2CF"), lipgloss.Color("#4A1D1B"))
	warnCol := ld(lipgloss.Color("#934900"), lipgloss.Color("#FDD663"))
	runCol := ld(lipgloss.Color("#00636D"), lipgloss.Color("#78D9EC"))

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
