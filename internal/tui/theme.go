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

	Primary   color.Color
	AccentBG  color.Color
	Accent2   color.Color
	Accent2BG color.Color
	Text      color.Color
	Muted     color.Color
	Subtle    color.Color
	Border    color.Color
	Surface   color.Color
	OK        color.Color
	OKBG      color.Color
	Err       color.Color
	ErrBG     color.Color
	Warn      color.Color
	WarnBG    color.Color
	Run       color.Color
	RunBG     color.Color
	BrandFG   color.Color

	BrandPill    lipgloss.Style
	BadgeOK      lipgloss.Style
	BadgeErr     lipgloss.Style
	BadgeWarn    lipgloss.Style
	BadgeRun     lipgloss.Style
	BadgeDim     lipgloss.Style
	BadgeAccent  lipgloss.Style
	BadgeAccent2 lipgloss.Style

	TabActive   lipgloss.Style
	TabInactive lipgloss.Style
	TabAlert    lipgloss.Style

	FilterChip   lipgloss.Style
	FilterActive lipgloss.Style

	TableHeader lipgloss.Style
	RowSelected lipgloss.Style
	RowNormal   lipgloss.Style
	RowMuted    lipgloss.Style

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

	PoolIdle lipgloss.Style
	PoolBusy lipgloss.Style
	PoolFull lipgloss.Style

	Card     lipgloss.Style
	CardOK   lipgloss.Style
	CardWarn lipgloss.Style
	CardErr  lipgloss.Style
}

// DefaultTheme constructs an adaptive Fmind palette aligned with docs/assets/theme.tape.
func DefaultTheme(isDark bool) Theme {
	ld := lipgloss.LightDark(isDark)

	primary := ld(lipgloss.Color("#174EA6"), lipgloss.Color("#8AB4F8"))
	accentBG := ld(lipgloss.Color("#D2E3FC"), lipgloss.Color("#1F375B"))
	accent2 := ld(lipgloss.Color("#681DA8"), lipgloss.Color("#D7AEFB"))
	accent2BG := ld(lipgloss.Color("#F3E8FD"), lipgloss.Color("#351F4A"))
	text := ld(lipgloss.Color("#202124"), lipgloss.Color("#E8EAED"))
	muted := ld(lipgloss.Color("#595D62"), lipgloss.Color("#9AA0A6"))
	subtle := ld(lipgloss.Color("#80868B"), lipgloss.Color("#6E7378"))
	border := ld(lipgloss.Color("#9AA0A6"), lipgloss.Color("#5F6368"))
	surface := ld(lipgloss.Color("#F1F3F4"), lipgloss.Color("#282A2E"))
	okCol := ld(lipgloss.Color("#0D652D"), lipgloss.Color("#81C995"))
	okBG := ld(lipgloss.Color("#E6F4EA"), lipgloss.Color("#133622"))
	errCol := ld(lipgloss.Color("#A50E0E"), lipgloss.Color("#F28B82"))
	errBG := ld(lipgloss.Color("#FCE8E6"), lipgloss.Color("#4A1D1B"))
	warnCol := ld(lipgloss.Color("#934900"), lipgloss.Color("#FDD663"))
	warnBG := ld(lipgloss.Color("#FEF7E0"), lipgloss.Color("#42300E"))
	runCol := ld(lipgloss.Color("#00636D"), lipgloss.Color("#78D9EC"))
	runBG := ld(lipgloss.Color("#E4F7FB"), lipgloss.Color("#103942"))
	brandFG := ld(lipgloss.Color("#FFFFFF"), lipgloss.Color("#111318"))

	pill := lipgloss.NewStyle().Bold(true).Padding(0, 1)
	cardBase := lipgloss.NewStyle().Border(lipgloss.RoundedBorder()).Padding(0, 1)

	return Theme{
		IsDark: isDark,

		Primary:   primary,
		AccentBG:  accentBG,
		Accent2:   accent2,
		Accent2BG: accent2BG,
		Text:      text,
		Muted:     muted,
		Subtle:    subtle,
		Border:    border,
		Surface:   surface,
		OK:        okCol,
		OKBG:      okBG,
		Err:       errCol,
		ErrBG:     errBG,
		Warn:      warnCol,
		WarnBG:    warnBG,
		Run:       runCol,
		RunBG:     runBG,
		BrandFG:   brandFG,

		BrandPill:    pill.Foreground(brandFG).Background(primary),
		BadgeOK:      pill.Foreground(okCol).Background(okBG),
		BadgeErr:     pill.Foreground(errCol).Background(errBG),
		BadgeWarn:    pill.Foreground(warnCol).Background(warnBG),
		BadgeRun:     pill.Foreground(runCol).Background(runBG),
		BadgeDim:     lipgloss.NewStyle().Foreground(muted).Background(surface).Padding(0, 1),
		BadgeAccent:  pill.Foreground(primary).Background(accentBG),
		BadgeAccent2: pill.Foreground(accent2).Background(accent2BG),

		TabActive:   lipgloss.NewStyle().Bold(true).Foreground(primary).Background(accentBG).Padding(0, 1),
		TabInactive: lipgloss.NewStyle().Foreground(muted).Padding(0, 1),
		TabAlert:    lipgloss.NewStyle().Bold(true).Foreground(errCol),

		FilterChip:   lipgloss.NewStyle().Foreground(muted),
		FilterActive: lipgloss.NewStyle().Bold(true).Foreground(primary).Background(accentBG).Padding(0, 1),

		TableHeader: lipgloss.NewStyle().Bold(true).Foreground(muted).Background(surface),
		RowSelected: lipgloss.NewStyle().Bold(true).Foreground(primary).Background(accentBG),
		RowNormal:   lipgloss.NewStyle().Foreground(text),
		RowMuted:    lipgloss.NewStyle().Foreground(muted),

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

		PoolIdle: lipgloss.NewStyle().Foreground(muted).Background(surface).Padding(0, 1),
		PoolBusy: lipgloss.NewStyle().Bold(true).Foreground(runCol).Background(runBG).Padding(0, 1),
		PoolFull: lipgloss.NewStyle().Bold(true).Foreground(warnCol).Background(warnBG).Padding(0, 1),

		Card:     cardBase.BorderForeground(border),
		CardOK:   cardBase.BorderForeground(okCol),
		CardWarn: cardBase.BorderForeground(warnCol),
		CardErr:  cardBase.BorderForeground(errCol),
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
