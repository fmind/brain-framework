package markdown

import (
	"fmt"
	"slices"
	"strconv"
	"strings"

	"github.com/fmind/brain-framework/v45/internal/model"
)

// ParsedAttrs represents attributes parsed from trailing "{#id .cls key=val}" or "{: key=val}".
type ParsedAttrs struct {
	ID      string
	Meta    map[string]string
	HasAny  bool
	EndPos  int // index inside original line where attrs started (if stripped)
	RawAttr string
}

// SplitTrailingAttrs extracts one or more consecutive trailing "{...}" or "{: ...}"
// attribute blocks right-to-left from text, merging IDs and metadata maps.
// Fails closed on any malformed trailing attribute block.
func SplitTrailingAttrs(text string) (clean string, attrs ParsedAttrs, found bool, err error) {
	cur := strings.TrimRight(text, " \t")
	var merged ParsedAttrs
	for strings.HasSuffix(cur, "}") {
		openIdx, parsed, ok, perr := splitOneTrailingAttr(cur)
		if perr != nil {
			return text, ParsedAttrs{}, false, perr
		}
		if !ok {
			break
		}
		mergeTrailingAttr(&merged, parsed, cur[openIdx:], openIdx, found)
		found = true
		cur = strings.TrimRight(cur[:openIdx], " \t")
	}
	if !found {
		return text, ParsedAttrs{}, false, nil
	}
	return cur, merged, true, nil
}

func splitOneTrailingAttr(cur string) (openIdx int, parsed ParsedAttrs, ok bool, err error) {
	openIdx, err = findTrailingOpenBrace(cur)
	if err != nil {
		return -1, ParsedAttrs{}, false, err
	}
	if openIdx < 0 {
		return -1, ParsedAttrs{}, false, nil
	}
	rawInner := strings.TrimSpace(cur[openIdx+1 : len(cur)-1])
	hasColon := strings.HasPrefix(rawInner, ":")
	inner := rawInner
	if hasColon {
		inner = strings.TrimSpace(strings.TrimPrefix(rawInner, ":"))
		if inner == "" {
			return -1, ParsedAttrs{}, false, model.NewRuntimeError("invalid_attr", "empty attribute block {: }", nil)
		}
	} else if inner == "" || !looksLikeAttrBlock(inner) {
		return -1, ParsedAttrs{}, false, nil
	}
	parsed, err = ParseAttrTokens(inner)
	if err != nil {
		return -1, ParsedAttrs{}, false, err
	}
	if !parsed.HasAny {
		if hasColon {
			return -1, ParsedAttrs{}, false, model.NewRuntimeError("invalid_attr", "empty attribute block {: }", nil)
		}
		return -1, ParsedAttrs{}, false, nil
	}
	return openIdx, parsed, true, nil
}

func mergeTrailingAttr(dst *ParsedAttrs, src ParsedAttrs, rawAttr string, openIdx int, alreadyFound bool) {
	if !alreadyFound {
		dst.RawAttr = rawAttr
	}
	dst.HasAny = true
	dst.EndPos = openIdx
	if dst.ID == "" && src.ID != "" {
		dst.ID = src.ID
	}
	if len(src.Meta) == 0 {
		return
	}
	if dst.Meta == nil {
		dst.Meta = make(map[string]string, len(src.Meta))
	}
	for k, v := range src.Meta {
		if strings.EqualFold(k, "class") && dst.Meta["class"] != "" {
			dst.Meta["class"] = v + " " + dst.Meta["class"]
		} else if _, exists := dst.Meta[k]; !exists {
			dst.Meta[k] = v
		}
	}
}

func findTrailingOpenBrace(s string) (int, error) {
	for i := 0; i < len(s); i++ {
		if s[i] == '`' {
			i = skipBacktickSpan(s, i)
			continue
		}
		if s[i] != '{' {
			continue
		}
		openIdx, nextIdx, matched, err := inspectOpenBrace(s, i)
		if err != nil {
			return -1, err
		}
		if matched {
			return openIdx, nil
		}
		i = nextIdx
	}
	return -1, nil
}

func inspectOpenBrace(s string, i int) (openIdx, nextIdx int, matched bool, err error) {
	hasSpaceBefore := i == 0 || s[i-1] == ' ' || s[i-1] == '\t' || s[i-1] == '\n'
	isColon := strings.HasPrefix(strings.TrimLeft(s[i+1:], " \t"), ":")
	afterClose := i > 0 && s[i-1] == '}'
	if !hasSpaceBefore && !isColon && !afterClose {
		return -1, i, false, nil
	}
	closeIdx, unclosedQuote := scanBraceClose(s, i)
	if unclosedQuote {
		if isColon || looksLikeAttrBlock(strings.TrimSpace(s[i+1:len(s)-1])) {
			return -1, i, false, model.NewRuntimeError("invalid_attr", "unclosed quote in attribute", nil)
		}
		return -1, i, false, nil
	}
	if closeIdx < 0 {
		return -1, i, false, nil
	}
	inner := strings.TrimSpace(s[i+1 : closeIdx])
	if closeIdx == len(s)-1 {
		if !isColon && !looksLikeAttrBlock(inner) {
			// Earlier unmatched '{' absorbed the trailing '}'; continue so the real trailing attr block is checked.
			return -1, i, false, nil
		}
		if !hasSpaceBefore {
			return -1, i, false, model.NewRuntimeError("invalid_attr", "attribute block must be preceded by whitespace", nil)
		}
		return i, closeIdx, true, nil
	}
	if afterClose && (isColon || looksLikeAttrBlock(inner)) {
		return -1, i, false, model.NewRuntimeError("invalid_attr", "attribute block must be preceded by whitespace", nil)
	}
	return -1, closeIdx, false, nil
}

func skipBacktickSpan(s string, start int) int {
	n := 0
	for start+n < len(s) && s[start+n] == '`' {
		n++
	}
	for k := start + n; k < len(s); k++ {
		if s[k] != '`' {
			continue
		}
		run := 0
		for k+run < len(s) && s[k+run] == '`' {
			run++
		}
		if run == n {
			return k + run - 1
		}
		k += run - 1
	}
	return start + n - 1
}

func scanBraceClose(s string, openIdx int) (closeIdx int, unclosedQuote bool) {
	inQuote := byte(0)
	for j := openIdx + 1; j < len(s); j++ {
		ch := s[j]
		if inQuote != 0 {
			if ch == '\\' && j+1 < len(s) {
				j++
				continue
			}
			if ch == inQuote {
				inQuote = 0
			}
			continue
		}
		if (ch == '"' || ch == '\'') && j > openIdx+1 && s[j-1] == '=' {
			inQuote = ch
			continue
		}
		if ch == '}' {
			return j, false
		}
	}
	return -1, inQuote != 0
}

func looksLikeAttrBlock(inner string) bool {
	if strings.HasPrefix(inner, "#") || strings.HasPrefix(inner, ".") {
		return true
	}
	eq := strings.IndexByte(inner, '=')
	if eq <= 0 {
		return false
	}
	key := inner[:eq]
	if strings.ContainsAny(key, " \t") {
		return false
	}
	return MetaKeyRe.MatchString(key)
}

// ParseAttrTokens parses space-separated "#id", ".class", and "key=val" tokens,
// merging .cls shorthand tokens with any explicit class= attribute.
func ParseAttrTokens(inner string) (ParsedAttrs, error) {
	var res ParsedAttrs
	var classes []string
	i := 0
	for i < len(inner) {
		for i < len(inner) && (inner[i] == ' ' || inner[i] == '\t') {
			i++
		}
		if i >= len(inner) {
			break
		}
		var err error
		i, err = consumeAttrToken(&res, &classes, inner, i)
		if err != nil {
			return res, err
		}
	}
	if len(classes) > 0 {
		if res.Meta == nil {
			res.Meta = make(map[string]string)
		}
		var merged []string
		if existing := strings.TrimSpace(res.Meta["class"]); existing != "" {
			merged = append(merged, strings.Fields(existing)...)
		}
		merged = append(merged, classes...)
		res.Meta["class"] = strings.Join(merged, " ")
	}
	return res, nil
}

func consumeAttrToken(res *ParsedAttrs, classes *[]string, inner string, i int) (int, error) {
	switch inner[i] {
	case '#':
		tok, next := scanBareToken(inner, i+1)
		if tok == "" {
			return 0, model.NewRuntimeError("invalid_attr", "empty #id attribute", nil)
		}
		if strings.Contains(tok, "?") {
			return 0, model.NewRuntimeError("invalid_attr", fmt.Sprintf("malformed anchor attribute %q; separate attributes with spaces", tok), nil)
		}
		if strings.ContainsAny(tok, "{}") {
			return 0, model.NewRuntimeError("invalid_attr", fmt.Sprintf("unquoted brace in anchor attribute %q", tok), nil)
		}
		res.ID, res.HasAny = tok, true
		return next, nil
	case '.':
		tok, next := scanBareToken(inner, i+1)
		if tok == "" {
			return 0, model.NewRuntimeError("invalid_attr", "empty .class attribute", nil)
		}
		if strings.ContainsAny(tok, "{}") {
			return 0, model.NewRuntimeError("invalid_attr", fmt.Sprintf("unquoted brace in class attribute %q", tok), nil)
		}
		*classes = append(*classes, tok)
		res.HasAny = true
		return next, nil
	default:
		key, val, next, err := scanKeyValue(inner, i)
		if err != nil {
			return 0, err
		}
		if res.Meta == nil {
			res.Meta = make(map[string]string)
		}
		if strings.EqualFold(key, "class") && res.Meta["class"] != "" {
			res.Meta["class"] += " " + val
		} else {
			res.Meta[key] = val
		}
		res.HasAny = true
		return next, nil
	}
}

func scanBareToken(s string, start int) (string, int) {
	i := start
	for i < len(s) && s[i] != ' ' && s[i] != '\t' {
		i++
	}
	return s[start:i], i
}

func scanKeyValue(s string, start int) (key, val string, next int, err error) {
	eq := strings.IndexByte(s[start:], '=')
	if eq <= 0 {
		return "", "", 0, model.NewRuntimeError("invalid_attr", fmt.Sprintf("invalid attribute token in %q", s[start:]), nil)
	}
	key = s[start : start+eq]
	if !MetaKeyRe.MatchString(key) {
		return "", "", 0, model.NewRuntimeError("invalid_attr", fmt.Sprintf("invalid attribute key %q", key), nil)
	}
	i := start + eq + 1
	if i >= len(s) {
		return key, "", i, nil
	}
	if s[i] == '"' || s[i] == '\'' {
		quote := s[i]
		i++
		var b strings.Builder
		closed := false
		for i < len(s) {
			if s[i] == '\\' && i+1 < len(s) && (s[i+1] == quote || s[i+1] == '\\') {
				b.WriteByte(s[i+1])
				i += 2
				continue
			}
			if s[i] == quote {
				i++
				closed = true
				break
			}
			b.WriteByte(s[i])
			i++
		}
		if !closed {
			return "", "", 0, model.NewRuntimeError("invalid_attr", fmt.Sprintf("unclosed quote in attribute %q", key), nil)
		}
		return key, b.String(), i, nil
	}
	val, next = scanBareToken(s, i)
	if strings.ContainsAny(val, "{}") {
		return "", "", 0, model.NewRuntimeError("invalid_attr", fmt.Sprintf("unquoted brace in attribute %q", key), nil)
	}
	return key, val, next, nil
}

// AttrsMatch reports whether metadata map matches any rule in excludeAttrs.
// For "class", values split on whitespace and match by token membership.
func AttrsMatch(meta map[string]string, excludeAttrs map[string][]string) bool {
	if len(meta) == 0 || len(excludeAttrs) == 0 {
		return false
	}
	for k, v := range meta {
		lowK := strings.ToLower(k)
		blocked, exists := excludeAttrs[lowK]
		if !exists {
			continue
		}
		if valueMatchesBlocked(lowK, v, blocked) {
			return true
		}
	}
	return false
}

// AnyAttrsMatch checks dynamic JSON frontmatter/attributes maps against excludeAttrs,
// including stringified bool, int, int64, and float64 scalars (and elements inside []any).
func AnyAttrsMatch(m map[string]any, excludeAttrs map[string][]string) bool { //allow:dynamic-map matches arbitrary YAML frontmatter attributes
	if len(m) == 0 || len(excludeAttrs) == 0 {
		return false
	}
	for k, v := range m {
		lowK := strings.ToLower(k)
		blocked, exists := excludeAttrs[lowK]
		if !exists {
			continue
		}
		if anyValueMatches(lowK, v, blocked) {
			return true
		}
	}
	return false
}

func anyValueMatches(lowK string, v any, blocked []string) bool {
	switch tv := v.(type) {
	case string:
		return valueMatchesBlocked(lowK, tv, blocked)
	case bool:
		return valueMatchesBlocked(lowK, strconv.FormatBool(tv), blocked)
	case int:
		return valueMatchesBlocked(lowK, strconv.Itoa(tv), blocked)
	case int64:
		return valueMatchesBlocked(lowK, strconv.FormatInt(tv, 10), blocked)
	case float64:
		return valueMatchesBlocked(lowK, strconv.FormatFloat(tv, 'f', -1, 64), blocked)
	case []string:
		for _, s := range tv {
			if valueMatchesBlocked(lowK, s, blocked) {
				return true
			}
		}
	case []any:
		for _, item := range tv {
			if anyValueMatches(lowK, item, blocked) {
				return true
			}
		}
	}
	return false
}

func valueMatchesBlocked(lowKey, val string, blocked []string) bool {
	lowV := strings.ToLower(strings.TrimSpace(val))
	if lowKey == "class" {
		for tok := range strings.FieldsSeq(lowV) {
			if slices.Contains(blocked, tok) {
				return true
			}
		}
		return false
	}
	return slices.Contains(blocked, lowV)
}

// FrontmatterMatchesAttrs checks both top-level frontmatter fields and nested
// frontmatter attributes maps against excludeAttrs.
func FrontmatterMatchesAttrs(fm map[string]any, excludeAttrs map[string][]string) bool { //allow:dynamic-map matches arbitrary YAML frontmatter attributes
	if len(fm) == 0 || len(excludeAttrs) == 0 {
		return false
	}
	if AnyAttrsMatch(fm, excludeAttrs) {
		return true
	}
	if attrsMap, ok := fm["attributes"].(map[string]any); ok { //allow:dynamic-map matches arbitrary YAML frontmatter attributes
		return AnyAttrsMatch(attrsMap, excludeAttrs)
	}
	return false
}

// ScanExactCitation matches a code span only when its entire trimmed text is a single
// <prefix>:<id> citation (matching v40 _CODE_CITATION_RE).
func ScanExactCitation(s string) ([2]string, bool) {
	t := strings.TrimSpace(s)
	if t == "" || strings.ContainsAny(t, " \t\r\n[]{}\"'`<>«»“”‘’") {
		return [2]string{}, false
	}
	if strings.HasPrefix(strings.ToLower(t), "urn:") {
		t = t[4:]
	}
	prefix, id, ok := strings.Cut(t, ":")
	if !ok || strings.HasPrefix(id, "//") {
		return [2]string{}, false
	}
	if !model.NameRe.MatchString(prefix) || model.ReservedMemorySources[prefix] {
		return [2]string{}, false
	}
	if id == "" || !IsValidRecordID(id) {
		return [2]string{}, false
	}
	return [2]string{prefix, id}, true
}

// ScanCitations finds inline <prefix>:<id> tokens in plain text (linear, RE2-free).
func ScanCitations(text string) [][2]string {
	var out [][2]string
	n := len(text)
	for i := range n {
		if text[i] != ':' || i == 0 || i+1 >= n {
			continue
		}
		if i+2 < n && text[i+1] == '/' && text[i+2] == '/' {
			continue
		}
		pStart := i
		for pStart > 0 && isCitationPrefixChar(text[pStart-1]) {
			pStart--
		}
		if pStart > 0 && (isWordChar(text[pStart-1]) || text[pStart-1] == '/' || text[pStart-1] == '.') {
			continue
		}
		prefix := text[pStart:i]
		if !model.NameRe.MatchString(prefix) || model.ReservedMemorySources[prefix] {
			continue
		}
		idEnd := i + 1
		for idEnd < n && isCitationIDChar(text[idEnd]) {
			idEnd++
		}
		id := strings.TrimRight(text[i+1:idEnd], ".,;:)]}>'\"")
		if id != "" && IsValidRecordID(id) {
			out = append(out, [2]string{prefix, id})
		}
	}
	return out
}

func isCitationPrefixChar(b byte) bool {
	return (b >= 'a' && b <= 'z') || (b >= '0' && b <= '9') || b == '-'
}

func isWordChar(b byte) bool {
	return (b >= 'a' && b <= 'z') || (b >= 'A' && b <= 'Z') || (b >= '0' && b <= '9') || b == '_'
}

func isCitationIDChar(b byte) bool {
	return b > ' ' && b < 0x7f && b != '"' && b != '\'' && b != '<' && b != '>' && b != '`' && b != '(' && b != ')' && b != '[' && b != ']' && b != '#'
}
