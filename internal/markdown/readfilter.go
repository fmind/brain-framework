package markdown

import (
	"fmt"
	"path"
	"regexp"
	"strconv"
	"strings"

	"github.com/yuin/goldmark/ast"
	"github.com/yuin/goldmark/text"

	"github.com/fmind/brain-framework/v45/internal/model"
)

const maxLinkSpecIDs = 10_000

// SubheadingMetric reports size metadata for skipped descendant headings under --shallow.
type SubheadingMetric struct {
	ID    string `json:"id"`
	Title string `json:"title"`
	Level int    `json:"level"`
	Lines int    `json:"lines"`
	Bytes int    `json:"bytes"`
}

// LinkEntry represents one deterministic 1-based note-wide link target.
type LinkEntry struct {
	ID    int    `json:"id"`
	Href  string `json:"href"`
	Label string `json:"label,omitempty"`
}

// ResolvedLink holds a normalized link target ready to pass back to bf read.
type ResolvedLink struct {
	ID    int    `json:"id"`
	Href  string `json:"href"`
	Ref   string `json:"ref"`
	Kind  string `json:"kind"`
	Label string `json:"label,omitempty"`
}

// ExtractSection returns the raw Markdown slice for anchor (or the whole body
// when anchor == ""), stopping at the first descendant heading when shallow is true.
func ExtractSection(compiled *CompiledNote, anchor string, shallow bool) (string, []SubheadingMetric, error) {
	body := compiled.RawBody
	if anchor == "" {
		if !shallow {
			return strings.TrimRight(body, "\n"), nil, nil
		}
		return sliceShallowRoot(body, compiled.Sections), skippedMetrics(compiled.Sections, -1), nil
	}
	idx := -1
	for i, s := range compiled.Sections {
		if s.ID == anchor {
			idx = i
			break
		}
	}
	if idx < 0 {
		return "", nil, model.NewRuntimeError("missing_anchor", fmt.Sprintf("anchor #%s not found in %s", anchor, compiled.Record.Ref), nil)
	}
	sec := compiled.Sections[idx]
	if !shallow {
		return strings.TrimRight(body[sec.StartByte:sec.EndByte], "\n"), nil, nil
	}
	end := sec.EndByte
	if idx+1 < len(compiled.Sections) && compiled.Sections[idx+1].Level > sec.Level {
		end = compiled.Sections[idx+1].StartByte
	}
	return strings.TrimRight(body[sec.StartByte:end], "\n"), skippedMetrics(compiled.Sections, idx), nil
}

func sliceShallowRoot(body string, sections []SectionSpan) string {
	for _, s := range sections {
		if s.Level >= 2 {
			return strings.TrimRight(body[:s.StartByte], "\n")
		}
	}
	return strings.TrimRight(body, "\n")
}

func skippedMetrics(sections []SectionSpan, parentIdx int) []SubheadingMetric {
	var out []SubheadingMetric
	if parentIdx < 0 {
		for _, s := range sections {
			if s.Level >= 2 {
				out = append(out, SubheadingMetric{ID: s.ID, Title: s.Title, Level: s.Level, Lines: s.Lines, Bytes: s.Bytes})
			}
		}
		return out
	}
	parentLevel := sections[parentIdx].Level
	for j := parentIdx + 1; j < len(sections); j++ {
		s := sections[j]
		if s.Level <= parentLevel {
			break
		}
		out = append(out, SubheadingMetric{ID: s.ID, Title: s.Title, Level: s.Level, Lines: s.Lines, Bytes: s.Bytes})
	}
	return out
}

// ParseLinkSpec parses "all" or comma-separated 1-based IDs and ranges (e.g. "1,4,10-12").
func ParseLinkSpec(spec string) (all bool, ids []int, err error) {
	trimmed := strings.TrimSpace(strings.ToLower(spec))
	if trimmed == "" {
		return false, nil, model.NewUsageError("--links requires 'all' or comma-separated positive IDs")
	}
	if trimmed == "all" {
		return true, nil, nil
	}
	seen := map[int]bool{}
	for part := range strings.SplitSeq(trimmed, ",") {
		part = strings.TrimSpace(part)
		if part == "" {
			return false, nil, model.NewUsageError(fmt.Sprintf("invalid --links spec %q", spec))
		}
		partIDs, err := expandLinkSpecPart(part)
		if err != nil {
			return false, nil, err
		}
		for _, id := range partIDs {
			if seen[id] {
				continue
			}
			seen[id] = true
			ids = append(ids, id)
			if len(ids) > maxLinkSpecIDs {
				return false, nil, model.NewUsageError("--links exceeds 10,000 IDs")
			}
		}
	}
	return false, ids, nil
}

func expandLinkSpecPart(part string) ([]int, error) {
	loStr, hiStr, isRange := strings.Cut(part, "-")
	if !isRange {
		id, err := strconv.Atoi(part)
		if err != nil || id < 1 {
			return nil, model.NewUsageError(fmt.Sprintf("invalid --links ID %q", part))
		}
		return []int{id}, nil
	}
	lo, err1 := strconv.Atoi(strings.TrimSpace(loStr))
	hi, err2 := strconv.Atoi(strings.TrimSpace(hiStr))
	if err1 != nil || err2 != nil || lo < 1 || hi < lo || hi-lo+1 > maxLinkSpecIDs {
		return nil, model.NewUsageError(fmt.Sprintf("invalid --links range %q", part))
	}
	out := make([]int, 0, hi-lo+1)
	for id := lo; id <= hi; id++ {
		out = append(out, id)
	}
	return out, nil
}

// ExtractLinkMap extracts deterministic 1-based deduplicated link entries from rawBody
// using the goldmark AST.
func ExtractLinkMap(rawBody string) []LinkEntry {
	src := []byte(rawBody)
	doc := mdEngine.Parser().Parse(text.NewReader(src))
	var out []LinkEntry
	seen := map[string]int{}
	add := func(href, label string) {
		href = strings.TrimSpace(href)
		if href == "" {
			return
		}
		if _, exists := seen[href]; exists {
			return
		}
		id := len(out) + 1
		seen[href] = id
		out = append(out, LinkEntry{ID: id, Href: href, Label: strings.TrimSpace(label)})
	}
	_ = ast.Walk(doc, func(n ast.Node, entering bool) (ast.WalkStatus, error) {
		if !entering {
			return ast.WalkContinue, nil
		}
		switch node := n.(type) {
		case *ast.FencedCodeBlock, *ast.CodeBlock, *ast.CodeSpan:
			return ast.WalkSkipChildren, nil
		case *ast.Link:
			add(string(node.Destination), extractInlinePlain(node, src))
		case *ast.Image:
			add(string(node.Destination), extractInlinePlain(node, src))
		case *ast.AutoLink:
			add(string(node.URL(src)), "")
		}
		return ast.WalkContinue, nil
	})
	return out
}

// ResolveLinks resolves link IDs against a compiled note and normalizes targets.
func ResolveLinks(compiled *CompiledNote, anchor, spec, siblingPrefix string, siblingRoots map[string]string) (resolved []ResolvedLink, missing []int, err error) {
	all, ids, err := ParseLinkSpec(spec)
	if err != nil {
		return nil, nil, err
	}
	fullMap := ExtractLinkMap(compiled.RawBody)
	byID := make(map[int]LinkEntry, len(fullMap))
	for _, e := range fullMap {
		byID[e.ID] = e
	}
	selected := ids
	if all {
		selected, err = selectAllLinkIDs(compiled, anchor, fullMap)
		if err != nil {
			return nil, nil, err
		}
	}

	noteRef := compiled.Record.Ref
	for _, id := range selected {
		entry, ok := byID[id]
		if !ok {
			missing = append(missing, id)
			continue
		}
		normRef, kind := normalizeResolvedHref(entry.Href, noteRef, siblingPrefix, siblingRoots)
		resolved = append(resolved, ResolvedLink{
			ID:    entry.ID,
			Href:  entry.Href,
			Ref:   normRef,
			Kind:  kind,
			Label: entry.Label,
		})
	}
	return resolved, missing, nil
}

func selectAllLinkIDs(compiled *CompiledNote, anchor string, fullMap []LinkEntry) ([]int, error) {
	targetText := compiled.RawBody
	if anchor != "" {
		secText, _, err := ExtractSection(compiled, anchor, false)
		if err != nil {
			return nil, err
		}
		targetText = secText
	}
	fullByHref := make(map[string]int, len(fullMap))
	for _, e := range fullMap {
		fullByHref[e.Href] = e.ID
	}
	var out []int
	for _, se := range ExtractLinkMap(targetText) {
		if id, ok := fullByHref[se.Href]; ok {
			out = append(out, id)
		}
	}
	return out, nil
}

func normalizeResolvedHref(href, noteRef, siblingPrefix string, siblingRoots map[string]string) (ref, kind string) {
	pl, err := ParseLink(href, ParseLinkOptions{
		BasePath:               noteRef,
		RelativeBase:           true,
		AllowRootSlash:         true,
		AllowBrainRootUnprefix: true,
		SiblingRoots:           siblingRoots,
	})
	if err != nil {
		return href, "url"
	}
	switch pl.Kind {
	case "record", "url":
		return pl.To, pl.Kind
	case "brain":
		out := pl.Host + "/" + pl.To
		if pl.Anchor != "" {
			out += "#" + pl.Anchor
		}
		return out, "brain"
	default:
		out := pl.To
		if siblingPrefix != "" {
			out = path.Clean(siblingPrefix + "/" + pl.To)
		}
		if pl.Anchor != "" {
			out += "#" + pl.Anchor
		}
		return out, "note"
	}
}

var refDefLineRe = regexp.MustCompile(`^ {0,3}\[([^\]]+)\]:\s+(\S+)`)

// StripURLs removes inline, reference, and autolink targets outside code blocks and spans.
func StripURLs(rawMD string) string {
	return rewriteMarkdownLinks(rawMD, nil)
}

// ReplaceWithLinkIDs replaces link targets with deterministic [label][N] / ![alt][N] / [N] markers.
func ReplaceWithLinkIDs(rawMD string, fullMap []LinkEntry) string {
	hrefToID := make(map[string]int, len(fullMap))
	for _, e := range fullMap {
		hrefToID[e.Href] = e.ID
	}
	return rewriteMarkdownLinks(rawMD, hrefToID)
}

func rewriteMarkdownLinks(rawMD string, hrefToID map[string]int) string {
	src := []byte(rawMD)
	doc := mdBlockEngine.Parser().Parse(text.NewReader(src))
	codeLines := collectCodeLines(doc, src)

	lines := strings.Split(rawMD, "\n")
	refDefs := collectRefDefs(lines, codeLines)
	maxRefKeyLen := maxRefDefKeyLen(refDefs)
	out := make([]string, 0, len(lines))
	for i, line := range lines {
		if codeLines[i] {
			out = append(out, line)
			continue
		}
		if refDefLineRe.MatchString(line) && !strings.HasPrefix(strings.TrimLeft(line, " "), "[^") {
			continue
		}
		out = append(out, rewriteInlineLine(line, hrefToID, refDefs, maxRefKeyLen))
	}
	return collapseBlankLines(strings.Join(out, "\n"))
}

func collectRefDefs(lines []string, codeLines map[int]bool) map[string]string {
	defs := map[string]string{}
	for i, line := range lines {
		if codeLines[i] || strings.HasPrefix(strings.TrimLeft(line, " "), "[^") {
			continue
		}
		if m := refDefLineRe.FindStringSubmatch(line); len(m) == 3 {
			key := strings.ToLower(strings.TrimSpace(m[1]))
			defs[key] = strings.Trim(m[2], "<>")
		}
	}
	return defs
}

func rewriteInlineLine(line string, hrefToID map[string]int, refDefs map[string]string, maxRefKeyLen int) string {
	sc := newInlineScan(line, refDefs, maxRefKeyLen)
	var b strings.Builder
	b.Grow(len(line))
	for i := 0; i < len(line); {
		if line[i] == '`' {
			end := sc.skipCodeSpan(i)
			b.WriteString(line[i:end])
			i = end
			continue
		}
		if line[i] == '<' {
			if repl, next, ok := tryRewriteAutoLink(sc, i, hrefToID); ok {
				b.WriteString(repl)
				i = next
				continue
			}
		}
		isImg := line[i] == '!' && i+1 < len(line) && line[i+1] == '['
		if isImg || line[i] == '[' {
			if repl, next, ok := tryRewriteBracketLink(sc, i, isImg, hrefToID, refDefs); ok {
				b.WriteString(repl)
				i = next
				continue
			}
		}
		b.WriteByte(line[i])
		i++
	}
	return b.String()
}

func tryRewriteAutoLink(sc *inlineScan, start int, hrefToID map[string]int) (string, int, bool) {
	end := sc.matchAngleAutoLink(start)
	if end <= start {
		return "", start, false
	}
	rawURL := sc.line[start+1 : end-1]
	if hrefToID != nil {
		if id, ok := hrefToID[rawURL]; ok {
			return fmt.Sprintf("[%d]", id), end, true
		}
	}
	return rawURL, end, true
}

func tryRewriteBracketLink(sc *inlineScan, start int, isImg bool, hrefToID map[string]int, refDefs map[string]string) (string, int, bool) {
	openIdx := start
	if isImg {
		openIdx = start + 1
	}
	labelEnd := sc.closingBracket(openIdx)
	if labelEnd < 0 {
		return "", start, false
	}
	label := sc.line[openIdx+1 : labelEnd]
	after := labelEnd + 1
	if after < len(sc.line) && sc.line[after] == '(' {
		closeParen := sc.closingParen(after)
		if closeParen < 0 {
			return "", start, false
		}
		dest := strings.TrimSpace(sc.line[after+1 : closeParen])
		if sp := strings.IndexAny(dest, " \t"); sp >= 0 {
			dest = dest[:sp]
		}
		dest = strings.Trim(dest, "<>")
		return formatRewrittenLink(label, dest, isImg, hrefToID), closeParen + 1, true
	}
	if dest, next, ok := resolveRefLink(sc, after, label, refDefs); ok {
		return formatRewrittenLink(label, dest, isImg, hrefToID), next, true
	}
	return "", start, false
}

func resolveRefLink(sc *inlineScan, after int, label string, refDefs map[string]string) (string, int, bool) {
	if len(refDefs) == 0 {
		return "", 0, false
	}
	if after < len(sc.line) && sc.line[after] == '[' {
		if dest, next, ok := resolveExplicitRefLink(sc, after, label, refDefs); ok {
			return dest, next, true
		}
	}
	if strings.HasPrefix(label, "^") {
		return "", 0, false
	}
	key := normalizeRefLabel(label)
	if key == "" || len(key) > sc.maxRefKeyLen {
		return "", 0, false
	}
	if dest, ok := refDefs[key]; ok {
		return dest, after, true
	}
	return "", 0, false
}

func resolveExplicitRefLink(sc *inlineScan, after int, label string, refDefs map[string]string) (string, int, bool) {
	refEnd := sc.closingBracket(after)
	if refEnd < 0 {
		return "", 0, false
	}
	key := normalizeRefLabel(sc.line[after+1 : refEnd])
	if key == "" {
		key = normalizeRefLabel(label)
	}
	if key == "" || len(key) > sc.maxRefKeyLen {
		return "", 0, false
	}
	dest, ok := refDefs[key]
	return dest, refEnd + 1, ok
}

func normalizeRefLabel(raw string) string {
	// CommonMark link labels are capped at 999 characters; reject oversized spans in O(1).
	if len(raw) > maxRefLabelLen {
		return ""
	}
	cleaned := stripBlockquoteMarkers(raw)
	fields := strings.Fields(cleaned)
	if len(fields) == 0 {
		return ""
	}
	return strings.ToLower(strings.Join(fields, " "))
}

func stripBlockquoteMarkers(s string) string {
	if !strings.Contains(s, "\n") {
		return s
	}
	lines := strings.Split(s, "\n")
	for i := 1; i < len(lines); i++ {
		lines[i] = stripLeadingQuotePrefix(lines[i])
	}
	return strings.Join(lines, "\n")
}

func stripLeadingQuotePrefix(line string) string {
	s := line
	for {
		trimmed := strings.TrimLeft(s, " \t")
		if after, ok := strings.CutPrefix(trimmed, ">"); ok {
			s = after
			continue
		}
		return s
	}
}

func formatRewrittenLink(label, dest string, isImg bool, hrefToID map[string]int) string {
	if hrefToID != nil {
		if id, ok := hrefToID[dest]; ok {
			if isImg {
				return fmt.Sprintf("![%s][%d]", label, id)
			}
			return fmt.Sprintf("[%s][%d]", label, id)
		}
	}
	return label
}
