package model

import (
	"fmt"
	"strings"
	"unicode"
	"unicode/utf8"

	"golang.org/x/text/unicode/norm"
)

// IsInvisibleRune reports whether r is a Unicode format control (Cf), variation
// selector (U+FE00..U+FE0F), or tag rune (U+E0000..U+E01EF).
func IsInvisibleRune(r rune) bool {
	if r < 0x80 {
		return false
	}
	return unicode.Is(unicode.Cf, r) || (r >= 0xFE00 && r <= 0xFE0F) || (r >= 0xE0000 && r <= 0xE01EF)
}

// HasInvisible reports whether s contains any invisible Unicode rune.
func HasInvisible(s string) bool {
	for _, r := range s {
		if IsInvisibleRune(r) {
			return true
		}
	}
	return false
}

// IsControlRune reports whether r is a C0/C1 control, DEL, or Unicode line/paragraph separator.
func IsControlRune(r rune) bool {
	return r < 0x20 || (r >= 0x7F && r <= 0x9F) || r == '\u2028' || r == '\u2029'
}

// HasUnsafeTextControl reports whether s contains control chars other than \n and \t,
// or invisible/bidi/tag characters.
func HasUnsafeTextControl(s string) bool {
	for _, r := range s {
		if r == '\n' || r == '\t' {
			continue
		}
		if IsControlRune(r) || IsInvisibleRune(r) {
			return true
		}
	}
	return false
}

// EscapeTerminal escapes ANSI/ESC, C0/C1, DEL, bare CR, line/paragraph separators,
// and invisible bidi/tag runes so untrusted text cannot spoof terminal output.
func EscapeTerminal(s string) string {
	var b strings.Builder
	b.Grow(len(s))
	for _, r := range s {
		switch {
		case r == '\n' || r == '\t':
			b.WriteRune(r)
		case r == '\r':
			b.WriteString(`\r`)
		case r == '\x1b':
			b.WriteString(`\x1b`)
		case IsControlRune(r) || IsInvisibleRune(r):
			if r <= 0xFFFF {
				_, _ = fmt.Fprintf(&b, `\u%04x`, r)
			} else {
				_, _ = fmt.Fprintf(&b, `\U%08x`, r)
			}
		default:
			b.WriteRune(r)
		}
	}
	return b.String()
}

// EscapeTerminalOneLine escapes terminal control chars and collapses whitespace onto one line.
func EscapeTerminalOneLine(s string) string {
	return strings.Join(strings.Fields(EscapeTerminal(s)), " ")
}

// StripUnsafeText removes C0/C1 controls (except \n and \t), DEL, and invisible Unicode runes.
func StripUnsafeText(s string) string {
	var b strings.Builder
	b.Grow(len(s))
	for _, r := range s {
		if r == '\r' || r == '\u2028' || r == '\u2029' {
			b.WriteByte(' ')
			continue
		}
		if r != '\n' && r != '\t' && (IsControlRune(r) || IsInvisibleRune(r)) {
			continue
		}
		b.WriteRune(r)
	}
	return b.String()
}

// SanitizeRecordStrings recursively strips unsafe terminal/invisible chars from JSON strings
// and rejects object keys that change under sanitization or collide.
func SanitizeRecordStrings(val any, label string) (any, error) {
	return sanitizeWalk(val, label, 0)
}

func sanitizeWalk(item any, label string, depth int) (any, error) {
	if depth > MaxJSONDepth {
		return nil, NewRuntimeError("json_depth", fmt.Sprintf("%s: JSON nesting exceeds %d levels", label, MaxJSONDepth), nil)
	}
	switch v := item.(type) {
	case string:
		return StripUnsafeText(v), nil
	case []any:
		out := make([]any, len(v))
		for i, sub := range v {
			clean, err := sanitizeWalk(sub, label, depth+1)
			if err != nil {
				return nil, err
			}
			out[i] = clean
		}
		return out, nil
	case map[string]any: //allow:dynamic-map recursively normalizes strings in arbitrary JSON/YAML maps
		out := make(map[string]any, len(v)) //allow:dynamic-map recursively normalizes strings in arbitrary JSON/YAML maps
		for k, sub := range v {
			cleanK := StripUnsafeText(k)
			if cleanK != k {
				return nil, NewRuntimeError("unsafe_key", label+" contains unsafe control or invisible characters in object key", nil)
			}
			if _, exists := out[cleanK]; exists {
				return nil, NewRuntimeError("unsafe_key", label+" contains duplicate object key after sanitization", nil)
			}
			cleanV, err := sanitizeWalk(sub, label, depth+1)
			if err != nil {
				return nil, err
			}
			out[cleanK] = cleanV
		}
		return out, nil
	default:
		return item, nil
	}
}

// EscapeJSONControls escapes C0/C1/invisible runes inside serialized JSON bytes
// while keeping structural ASCII and valid trailing newline intact.
func EscapeJSONControls(raw []byte) []byte {
	needsEscape := false
	for i := 0; i < len(raw); {
		r, size := utf8.DecodeRune(raw[i:])
		i += size
		if r == '\n' {
			continue
		}
		if r < 0x20 || r == 0x7F || (r >= 0x80 && (IsControlRune(r) || IsInvisibleRune(r))) {
			needsEscape = true
			break
		}
	}
	if !needsEscape {
		return raw
	}
	var b strings.Builder
	b.Grow(len(raw) + 16)
	for i := 0; i < len(raw); {
		r, size := utf8.DecodeRune(raw[i:])
		if r == '\n' {
			b.WriteByte('\n')
			i += size
			continue
		}
		if r < 0x20 || r == 0x7F || (r >= 0x80 && (IsControlRune(r) || IsInvisibleRune(r))) {
			if r <= 0xFFFF {
				_, _ = fmt.Fprintf(&b, `\u%04x`, r)
			} else {
				// Emit UTF-16 surrogate pair for JSON compatibility.
				r -= 0x10000
				hi := 0xD800 + (r >> 10)
				lo := 0xDC00 + (r & 0x3FF)
				_, _ = fmt.Fprintf(&b, `\u%04x\u%04x`, hi, lo)
			}
		} else {
			b.Write(raw[i : i+size])
		}
		i += size
	}
	return []byte(b.String())
}

// FoldASCII decomposes Unicode text (NFKD), strips combining marks, and lowercases
// ASCII letters to mirror SQLite FTS5 unicode61 remove_diacritics 2.
func FoldASCII(s string) string {
	if isPlainLowerASCII(s) {
		return s
	}
	decomposed := norm.NFKD.String(s)
	var b strings.Builder
	b.Grow(len(decomposed))
	for _, r := range decomposed {
		if unicode.Is(unicode.Mn, r) {
			continue
		}
		b.WriteRune(unicode.ToLower(r))
	}
	return b.String()
}

func isPlainLowerASCII(s string) bool {
	for i := range len(s) {
		c := s[i]
		if c >= 0x80 || (c >= 'A' && c <= 'Z') {
			return false
		}
	}
	return true
}

// Slugify converts a Markdown heading title into a natural lowercase ASCII slug.
func Slugify(title string) string {
	folded := FoldASCII(title)
	var b strings.Builder
	lastDash := true
	for _, r := range folded {
		switch {
		case (r >= 'a' && r <= 'z') || (r >= '0' && r <= '9') || r == '_':
			b.WriteRune(r)
			lastDash = false
		case r == '-' || unicode.IsSpace(r):
			if !lastDash {
				b.WriteByte('-')
				lastDash = true
			}
		}
	}
	out := strings.Trim(b.String(), "-")
	if out == "" {
		return "section"
	}
	return out
}

// CleanInlineText checks that s has no unsafe control/invisible chars and trims whitespace.
func CleanInlineText(s, label string) (string, error) {
	if HasUnsafeTextControl(s) || strings.ContainsAny(s, "\r\n") {
		return "", NewUsageError(label + " contains unsafe control or newline characters")
	}
	return strings.TrimSpace(s), nil
}

// TrimIncompleteUTF8 drops an incomplete trailing UTF-8 sequence in O(1),
// inspecting at most the last 3 bytes without scanning earlier invalid bytes.
func TrimIncompleteUTF8(b []byte) []byte {
	n := len(b)
	if n == 0 || b[n-1] < 0x80 {
		return b
	}
	start := n - 1
	for start > 0 && n-start < 4 && (b[start]&0xC0) == 0x80 {
		start--
	}
	if b[start] >= 0xC0 && !utf8.FullRune(b[start:]) {
		return b[:start]
	}
	return b
}
