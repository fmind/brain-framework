package model

import (
	"cmp"
	"regexp"
	"slices"
	"strings"
)

const pemMaxBytes = 16384

var (
	pemBegRe = regexp.MustCompile(`-----BEGIN [A-Z0-9 ]{0,40}(?:PRIVATE KEY|PRIVATE KEY BLOCK)-----`)
	pemEndRe = regexp.MustCompile(`-----END [A-Z0-9 ]{0,40}(?:PRIVATE KEY|PRIVATE KEY BLOCK)-----`)

	// RE2-compatible URL credential pattern (replaces Python lookbehind (?<=://)).
	urlCredRe = regexp.MustCompile(`(://)([^/\s:@]{0,128}):([^/\s@]{1,1000})@`)

	secretTokenRe = regexp.MustCompile(
		`(?i)(?:\bbearer\s+[A-Za-z0-9._~+/=-]{8,}` +
			`|\b(?:proxy[_-]?)?authorization\\?["']?\s*[:=]\s*\\?["']?[A-Za-z0-9._-]+\s+[A-Za-z0-9._~+/=,-]{8,}\\?["']?` +
			`|\b(?:set-)?cookie\\?["']?\s*[:=]\s*\\?["']?[^\r\n"']{6,}\\?["']?)` +
			`|(?:gh[pousr]_|github_pat_|glpat-|AKIA|ASIA|AIza|ya29\.|sk-|sk_live_|sk_test_|rk_live_|whsec_|xox[baprs]-|npm_|pypi-|hf_)[A-Za-z0-9._-]{8,}` +
			`|(?:AGE-SECRET-KEY-1[A-Z0-9]{50,}|age-secret-key-1[a-z0-9]{50,})` +
			`|\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b`,
	)

	kvAssignRe = regexp.MustCompile(
		`(?i)(^|[^A-Za-z0-9_-])((?:[A-Za-z0-9_-]{0,64}(?:password|passwd|passphrase|secret|private[_-]?key|api[_-]?key|access[_-]?key|credentials?|authorization|cookie)|(?:[A-Za-z0-9_-]{1,64}[_-])?(?:token|jwt))(?:[_-][A-Za-z0-9_-]{1,64})?\\?["']?\s*[:=]\s*(?:\\?"(?:[^"\\\r\n]|\\.)+"?|\\?'(?:[^'\\\r\n]|\\.)+'?|[^\s"',;}{\]]+))`,
	)

	kvKeyRe = regexp.MustCompile(
		`(?i)(?:password|passwd|passphrase|secret|private[_-]?key|api[_-]?key|access[_-]?key|credential|authorization|cookie|token|jwt)`,
	)
)

// PemAction classifies a streamed stderr line under PEM block suppression.
type PemAction uint8

const (
	// PemPass allows normal line processing.
	PemPass PemAction = iota
	// PemDrop suppresses a line inside a PEM private key block.
	PemDrop
	// PemRedact replaces the line with [REDACTED].
	PemRedact
)

// PemFilter suppresses multi-line PEM private key blocks across chunk boundaries.
type PemFilter struct {
	inPEM    bool
	pemBytes int
	maxBytes int
}

// NewPemFilter constructs a PemFilter with a default 16 KiB block cap.
func NewPemFilter() *PemFilter {
	return &PemFilter{maxBytes: pemMaxBytes}
}

func pemBounds(text string) (lastBeg, lastEnd int) {
	lastBeg, lastEnd = -1, -1
	if all := pemBegRe.FindAllStringIndex(text, -1); len(all) > 0 {
		lastBeg = all[len(all)-1][0]
	}
	if all := pemEndRe.FindAllStringIndex(text, -1); len(all) > 0 {
		lastEnd = all[len(all)-1][0]
	}
	return lastBeg, lastEnd
}

// FilterLine classifies one line for PEM suppression.
func (p *PemFilter) FilterLine(text string, nbytes int, oversized bool) PemAction {
	lastBeg, lastEnd := pemBounds(text)
	if p.inPEM {
		p.pemBytes += nbytes
		if lastEnd > lastBeg {
			p.inPEM, p.pemBytes = false, 0
			return PemDrop
		}
		if lastBeg > lastEnd {
			p.pemBytes = 0
			return PemDrop
		}
		if oversized || p.pemBytes <= p.maxBytes {
			return PemDrop
		}
		p.inPEM, p.pemBytes = false, 0
	}
	if lastBeg >= 0 {
		if lastBeg > lastEnd {
			p.inPEM, p.pemBytes = true, 0
		}
		return PemRedact
	}
	return PemPass
}

// ScanDropped updates PEM state across discarded chunks of an oversized line.
func (p *PemFilter) ScanDropped(text string) bool {
	lastBeg, lastEnd := pemBounds(text)
	if lastBeg > lastEnd {
		entered := !p.inPEM
		p.inPEM, p.pemBytes = true, 0
		return entered
	}
	if lastEnd > lastBeg {
		p.inPEM, p.pemBytes = false, 0
	}
	return false
}

// NormalizeSecrets expands multiline secrets and sorts unique entries (len >= 8) longest-first.
func NormalizeSecrets(secrets []string) []string {
	seen := make(map[string]struct{}, len(secrets))
	for _, s := range secrets {
		if len(s) >= 8 {
			seen[s] = struct{}{}
		}
		if strings.ContainsAny(s, "\r\n") {
			for line := range strings.SplitSeq(strings.ReplaceAll(s, "\r\n", "\n"), "\n") {
				trimmed := strings.TrimSpace(line)
				if len(trimmed) >= 8 {
					seen[trimmed] = struct{}{}
				}
			}
		}
	}
	out := make([]string, 0, len(seen))
	for s := range seen {
		out = append(out, s)
	}
	slices.SortFunc(out, func(a, b string) int {
		return cmp.Or(cmp.Compare(len(b), len(a)), cmp.Compare(a, b))
	})
	return out
}

// Redactor scrubs exact secret literals, PEM blocks, URL credentials, JWTs,
// provider tokens, and sensitive key=value assignments.
type Redactor struct {
	secrets []string
	maxLen  int
}

// NewRedactor creates a Redactor with normalized secret literals.
func NewRedactor(secrets []string) *Redactor {
	norm := NormalizeSecrets(secrets)
	maxLen := 0
	if len(norm) > 0 {
		maxLen = len(norm[0])
	}
	return &Redactor{secrets: norm, maxLen: maxLen}
}

// MaxSecretLen returns the length of the longest registered literal secret.
func (r *Redactor) MaxSecretLen() int {
	if r == nil {
		return 0
	}
	return r.maxLen
}

// Redact scrubs text using registered literals and credential patterns.
func (r *Redactor) Redact(text string) string {
	out := text
	if r != nil {
		for _, sec := range r.secrets {
			if strings.Contains(out, sec) {
				out = strings.ReplaceAll(out, sec, "[REDACTED]")
			}
		}
	}
	out = redactPEMInline(out)
	out = urlCredRe.ReplaceAllString(out, "${1}[REDACTED]@")
	out = secretTokenRe.ReplaceAllString(out, "[REDACTED]")
	out = kvAssignRe.ReplaceAllString(out, "${1}[REDACTED]")
	return out
}

func redactPEMInline(text string) string {
	for {
		beg := pemBegRe.FindStringIndex(text)
		if beg == nil {
			return text
		}
		rest := text[beg[1]:]
		end := pemEndRe.FindStringIndex(rest)
		if end == nil {
			limit := min(len(rest), 65536)
			return text[:beg[0]] + "[REDACTED]" + rest[limit:]
		}
		text = text[:beg[0]] + "[REDACTED]" + rest[end[1]:]
	}
}

// RedactTruncatedPrefix redacts text while dropping the trailing keepBytes safety
// margin in original byte coordinates so secrets spanning the truncation boundary
// are replaced with [REDACTED] and never leaked.
func (r *Redactor) RedactTruncatedPrefix(text string, keepBytes int) string {
	if keepBytes <= 0 {
		return r.Redact(text)
	}
	cut := len(text) - keepBytes
	if cut <= 0 {
		return ""
	}
	spans := r.secretSpans(text)
	if len(spans) == 0 {
		return strings.TrimRight(string(TrimIncompleteUTF8([]byte(text[:cut]))), " \t\r\n")
	}
	slices.SortFunc(spans, func(a, b [2]int) int {
		return cmp.Or(cmp.Compare(a[0], b[0]), cmp.Compare(a[1], b[1]))
	})
	var merged [][2]int
	for _, sp := range spans {
		if sp[0] >= cut {
			break
		}
		if n := len(merged); n > 0 && sp[0] <= merged[n-1][1] {
			merged[n-1][1] = max(merged[n-1][1], sp[1])
			continue
		}
		merged = append(merged, sp)
	}
	var out strings.Builder
	cur := 0
	for _, sp := range merged {
		if sp[0] > cur {
			out.Write(TrimIncompleteUTF8([]byte(text[cur:sp[0]])))
		}
		out.WriteString("[REDACTED]")
		cur = min(sp[1], cut)
	}
	if cur < cut {
		out.Write(TrimIncompleteUTF8([]byte(text[cur:cut])))
	}
	return strings.TrimRight(out.String(), " \t\r\n")
}

// RedactValue recursively masks sensitive mapping values and redacts strings and keys.
func (r *Redactor) RedactValue(val any) any {
	switch v := val.(type) {
	case string:
		return r.Redact(v)
	case []string:
		out := make([]string, len(v))
		for i, item := range v {
			out[i] = r.Redact(item)
		}
		return out
	case []any:
		out := make([]any, len(v))
		for i, item := range v {
			out[i] = r.RedactValue(item)
		}
		return out
	case map[string]string:
		out := make(map[string]string, len(v))
		for k, item := range v {
			ck := r.Redact(k)
			if kvKeyRe.MatchString(k) && item != "" {
				out[ck] = "[REDACTED]"
			} else {
				out[ck] = r.Redact(item)
			}
		}
		return out
	case map[string]any: //allow:dynamic-map recursively redacts arbitrary decoded JSON/YAML maps
		out := make(map[string]any, len(v)) //allow:dynamic-map recursively redacts arbitrary decoded JSON/YAML maps
		for k, item := range v {
			ck := r.Redact(k)
			if kvKeyRe.MatchString(k) && item != nil && item != "" {
				out[ck] = "[REDACTED]"
			} else {
				out[ck] = r.RedactValue(item)
			}
		}
		return out
	default:
		return val
	}
}

func (r *Redactor) secretSpans(text string) [][2]int {
	var spans [][2]int
	if r != nil {
		for _, sec := range r.secrets {
			pos := 0
			for {
				idx := strings.Index(text[pos:], sec)
				if idx < 0 {
					break
				}
				spans = append(spans, [2]int{pos + idx, pos + idx + len(sec)})
				pos += idx + len(sec)
			}
		}
	}
	for _, beg := range pemBegRe.FindAllStringIndex(text, -1) {
		rest := text[beg[1]:]
		var end int
		if endLoc := pemEndRe.FindStringIndex(rest); endLoc != nil {
			end = beg[1] + endLoc[1]
		} else {
			end = min(len(text), beg[1]+65536)
		}
		spans = append(spans, [2]int{beg[0], end})
	}
	for _, re := range []*regexp.Regexp{urlCredRe, secretTokenRe, kvAssignRe} {
		for _, loc := range re.FindAllStringSubmatchIndex(text, -1) {
			if re == urlCredRe && len(loc) >= 8 {
				spans = append(spans, [2]int{loc[4], loc[7]})
				continue
			}
			if re == kvAssignRe && len(loc) >= 6 {
				spans = append(spans, [2]int{loc[4], loc[5]})
				continue
			}
			spans = append(spans, [2]int{loc[0], loc[1]})
		}
	}
	return spans
}
