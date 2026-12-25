package render

import (
	"regexp"
	"strings"
	"unicode"

	"golang.org/x/text/width"
)

var ansiCSIRe = regexp.MustCompile(`\x1b\[[0-9;]*[a-zA-Z]`)

// displayWidth returns the visible terminal column width of s, ignoring ANSI CSI
// sequences and counting East Asian wide/fullwidth runes as 2 columns.
func displayWidth(s string) int {
	plain := ansiCSIRe.ReplaceAllString(s, "")
	total := 0
	for _, r := range plain {
		if unicode.Is(unicode.Mn, r) || unicode.Is(unicode.Me, r) || unicode.Is(unicode.Cf, r) {
			continue
		}
		switch width.LookupRune(r).Kind() {
		case width.EastAsianWide, width.EastAsianFullwidth:
			total += 2
		default:
			total++
		}
	}
	return total
}

// FormatTable renders a display-width-aware table so accented letters, CJK
// characters, and ANSI sequences align accurately.
func FormatTable(headers []string, rows [][]string) string {
	return FormatTableStyled(headers, rows, nil)
}

// FormatTableStyled renders a display-width-aware table applying styleFn to each sanitized cell
// so ANSI styling is never escaped while alignment stays exact.
func FormatTableStyled(headers []string, rows [][]string, styleFn func(row, col int, sanitized string) string) string {
	if len(headers) == 0 {
		return ""
	}
	widths := make([]int, len(headers))
	for i, h := range headers {
		widths[i] = displayWidth(SanitizeLine(h))
	}
	sanRows := make([][]string, len(rows))
	for r, row := range rows {
		sr := make([]string, len(headers))
		for c := range headers {
			val := ""
			if c < len(row) {
				val = SanitizeLine(row[c])
			}
			if styleFn != nil {
				val = styleFn(r, c, val)
			}
			sr[c] = val
			if w := displayWidth(val); w > widths[c] {
				widths[c] = w
			}
		}
		sanRows[r] = sr
	}

	var b strings.Builder
	writeTableRow(&b, headers, widths, true)
	for _, sr := range sanRows {
		writeTableRow(&b, sr, widths, false)
	}
	return b.String()
}

func writeTableRow(b *strings.Builder, cells []string, widths []int, header bool) {
	for i, cell := range cells {
		val := cell
		if header {
			val = SanitizeLine(cell)
		}
		if i > 0 {
			b.WriteString("  ")
		}
		b.WriteString(val)
		if i < len(cells)-1 {
			pad := widths[i] - displayWidth(val)
			if pad > 0 {
				b.WriteString(strings.Repeat(" ", pad))
			}
		}
	}
	b.WriteByte('\n')
}
