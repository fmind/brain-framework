package markdown

import (
	"bytes"
	"fmt"
	"path"
	"regexp"
	"strconv"
	"strings"

	"github.com/yuin/goldmark/ast"
	extast "github.com/yuin/goldmark/extension/ast"
	"github.com/yuin/goldmark/text"

	"github.com/fmind/brain-framework/v41/internal/model"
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
		return sliceShallow(body, compiled.Sections, -1), skippedMetrics(compiled.Sections, -1), nil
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

func sliceShallow(body string, sections []SectionSpan, parentIdx int) string {
	if parentIdx < 0 {
		for _, s := range sections {
			if s.Level >= 2 {
				return strings.TrimRight(body[:s.StartByte], "\n")
			}
		}
		return strings.TrimRight(body, "\n")
	}
	return strings.TrimRight(body[sections[parentIdx].StartByte:sections[parentIdx].LeafEnd], "\n")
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
	doc := mdEngine.Parser().Parse(text.NewReader(src))
	codeLines := collectCodeLines(doc, src)

	lines := strings.Split(rawMD, "\n")
	refDefs := collectRefDefs(lines, codeLines)
	out := make([]string, 0, len(lines))
	for i, line := range lines {
		if codeLines[i] {
			out = append(out, line)
			continue
		}
		if refDefLineRe.MatchString(line) && !strings.HasPrefix(strings.TrimLeft(line, " "), "[^") {
			continue
		}
		out = append(out, rewriteInlineLine(line, hrefToID, refDefs))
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

// collectCodeLines derives code line coverage directly from the goldmark AST so
// unclosed fences inside nested lists never mask subsequent document sections.
func collectCodeLines(doc ast.Node, src []byte) map[int]bool {
	codeLines := map[int]bool{}
	if doc == nil {
		return codeLines
	}
	lineOffs := computeLineOffsets(src)
	lines := bytes.Split(src, []byte{'\n'})
	_ = ast.Walk(doc, func(n ast.Node, entering bool) (ast.WalkStatus, error) {
		if !entering {
			return ast.WalkContinue, nil
		}
		switch node := n.(type) {
		case *ast.CodeBlock:
			for i := range node.Lines().Len() {
				seg := node.Lines().At(i)
				ln := byteToLine(lineOffs, seg.Start)
				codeLines[ln] = true
			}
			return ast.WalkSkipChildren, nil
		case *ast.FencedCodeBlock:
			markFencedCodeLines(node, lines, lineOffs, codeLines)
			return ast.WalkSkipChildren, nil
		}
		return ast.WalkContinue, nil
	})
	return codeLines
}

func markFencedCodeLines(node *ast.FencedCodeBlock, lines [][]byte, lineOffs []int, codeLines map[int]bool) {
	if node.Lines().Len() == 0 {
		markEmptyFenceLines(node, lines, lineOffs, codeLines)
		return
	}
	firstLn := byteToLine(lineOffs, node.Lines().At(0).Start)
	lastSeg := node.Lines().At(node.Lines().Len() - 1)
	lastLn := byteToLine(lineOffs, max(lastSeg.Stop-1, lastSeg.Start))
	for ln := firstLn; ln <= lastLn; ln++ {
		codeLines[ln] = true
	}
	markFenceDelimiters(lines, firstLn-1, lastLn+1, codeLines)
}

func markEmptyFenceLines(node *ast.FencedCodeBlock, lines [][]byte, lineOffs []int, codeLines map[int]bool) {
	if node.Info == nil || node.Info.Segment.Len() == 0 {
		return
	}
	openLn := byteToLine(lineOffs, node.Info.Segment.Start)
	codeLines[openLn] = true
	markFenceDelimiters(lines, openLn, openLn+1, codeLines)
}

func markFenceDelimiters(lines [][]byte, openLn, closeLn int, codeLines map[int]bool) {
	if openLn < 0 || openLn >= len(lines) {
		return
	}
	ch, run, ok := parseFenceOpen(stripContainerPrefix(lines[openLn]))
	if !ok {
		return
	}
	codeLines[openLn] = true
	if closeLn >= 0 && closeLn < len(lines) && isFenceClose(stripContainerPrefix(lines[closeLn]), ch, run) {
		codeLines[closeLn] = true
	}
}

func stripContainerPrefix(line []byte) []byte {
	cur := line
	for {
		cur = bytes.TrimLeft(cur, " \t")
		if len(cur) > 0 && cur[0] == '>' {
			cur = cur[1:]
			continue
		}
		break
	}
	return cur
}

func parseFenceOpen(line []byte) (ch byte, run int, ok bool) {
	trimmed := line
	spaces := 0
	for spaces < len(trimmed) && spaces < 3 && trimmed[spaces] == ' ' {
		spaces++
	}
	trimmed = trimmed[spaces:]
	if len(trimmed) < 3 || (trimmed[0] != '`' && trimmed[0] != '~') {
		return 0, 0, false
	}
	ch = trimmed[0]
	for run < len(trimmed) && trimmed[run] == ch {
		run++
	}
	if run < 3 {
		return 0, 0, false
	}
	if ch == '`' && bytes.IndexByte(trimmed[run:], '`') >= 0 {
		return 0, 0, false
	}
	return ch, run, true
}

func isFenceClose(line []byte, fenceChar byte, fenceLen int) bool {
	trimmed := line
	spaces := 0
	for spaces < len(trimmed) && spaces < 3 && trimmed[spaces] == ' ' {
		spaces++
	}
	trimmed = trimmed[spaces:]
	n := 0
	for n < len(trimmed) && trimmed[n] == fenceChar {
		n++
	}
	if n < fenceLen {
		return false
	}
	return len(bytes.Trim(trimmed[n:], " \t\r")) == 0
}

func rewriteInlineLine(line string, hrefToID map[string]int, refDefs map[string]string) string {
	var b strings.Builder
	b.Grow(len(line))
	for i := 0; i < len(line); {
		if line[i] == '`' {
			end := skipCodeSpan(line, i)
			b.WriteString(line[i:end])
			i = end
			continue
		}
		if line[i] == '<' {
			if repl, next, ok := tryRewriteAutoLink(line, i, hrefToID); ok {
				b.WriteString(repl)
				i = next
				continue
			}
		}
		isImg := line[i] == '!' && i+1 < len(line) && line[i+1] == '['
		if isImg || line[i] == '[' {
			if repl, next, ok := tryRewriteBracketLink(line, i, isImg, hrefToID, refDefs); ok {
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

func tryRewriteAutoLink(line string, start int, hrefToID map[string]int) (string, int, bool) {
	end := matchAngleAutoLink(line, start)
	if end <= start {
		return "", start, false
	}
	rawURL := line[start+1 : end-1]
	if hrefToID != nil {
		if id, ok := hrefToID[rawURL]; ok {
			return fmt.Sprintf("[%d]", id), end, true
		}
	}
	return rawURL, end, true
}

func skipCodeSpan(line string, start int) int {
	ticks := 0
	for start+ticks < len(line) && line[start+ticks] == '`' {
		ticks++
	}
	needle := strings.Repeat("`", ticks)
	if idx := strings.Index(line[start+ticks:], needle); idx >= 0 {
		return start + ticks + idx + ticks
	}
	return start + ticks
}

func matchAngleAutoLink(line string, start int) int {
	end := strings.IndexByte(line[start+1:], '>')
	if end < 0 {
		return start
	}
	inner := line[start+1 : start+1+end]
	if strings.HasPrefix(inner, "https://") || strings.HasPrefix(inner, "http://") || strings.HasPrefix(inner, "mailto:") {
		if !strings.ContainsAny(inner, " \t") {
			return start + 1 + end + 1
		}
	}
	return start
}

func findClosingBracket(line string, start int) int {
	depth := 1
	for i := start; i < len(line); i++ {
		switch line[i] {
		case '\\':
			i++
		case '`':
			i = skipCodeSpan(line, i) - 1
		case '[':
			depth++
		case ']':
			depth--
			if depth == 0 {
				return i
			}
		}
	}
	return -1
}

func tryRewriteBracketLink(line string, start int, isImg bool, hrefToID map[string]int, refDefs map[string]string) (string, int, bool) {
	labelStart := start + 1
	if isImg {
		labelStart = start + 2
	}
	labelEnd := findClosingBracket(line, labelStart)
	if labelEnd < 0 {
		return "", start, false
	}
	label := line[labelStart:labelEnd]
	after := labelEnd + 1
	if after < len(line) && line[after] == '(' {
		closeParen := findClosingParen(line, after+1)
		if closeParen < 0 {
			return "", start, false
		}
		dest := strings.TrimSpace(line[after+1 : closeParen])
		if sp := strings.IndexAny(dest, " \t"); sp >= 0 {
			dest = dest[:sp]
		}
		dest = strings.Trim(dest, "<>")
		return formatRewrittenLink(label, dest, isImg, hrefToID), closeParen + 1, true
	}
	if dest, next, ok := resolveRefLink(line, after, label, refDefs); ok {
		return formatRewrittenLink(label, dest, isImg, hrefToID), next, true
	}
	return "", start, false
}

func resolveRefLink(line string, after int, label string, refDefs map[string]string) (string, int, bool) {
	if after < len(line) && line[after] == '[' {
		if dest, next, ok := resolveExplicitRefLink(line, after, label, refDefs); ok {
			return dest, next, true
		}
	}
	if dest, ok := refDefs[strings.ToLower(strings.TrimSpace(label))]; ok && !strings.HasPrefix(label, "^") {
		return dest, after, true
	}
	return "", 0, false
}

func resolveExplicitRefLink(line string, after int, label string, refDefs map[string]string) (string, int, bool) {
	refEnd := findClosingBracket(line, after+1)
	if refEnd < 0 {
		return "", 0, false
	}
	refKey := strings.ToLower(strings.TrimSpace(line[after+1 : refEnd]))
	if refKey == "" {
		refKey = strings.ToLower(strings.TrimSpace(label))
	}
	dest, ok := refDefs[refKey]
	return dest, refEnd + 1, ok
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

func findClosingParen(line string, start int) int {
	depth := 1
	for i := start; i < len(line); i++ {
		switch line[i] {
		case '(':
			depth++
		case ')':
			depth--
			if depth == 0 {
				return i
			}
		}
	}
	return -1
}

type mdBlock struct {
	text      string
	isHeading bool
	level     int
	isTable   bool
}

// FilterMatchingBlocks performs accent-folded block-level AND matching over rawMD.
func FilterMatchingBlocks(rawMD, query string, contextN int) (filtered string, matchCount int) {
	terms := parseFoldedTerms(query)
	if len(terms) == 0 {
		return rawMD, 0
	}
	blocks := splitMarkdownBlocks(rawMD)
	keep := make([]bool, len(blocks))
	for i, blk := range blocks {
		if blockMatchesAll(blk.text, terms) {
			keep[i] = true
			matchCount++
			expandBlockContext(blocks, keep, i, contextN)
			keepEnclosingHeadings(blocks, keep, i)
		}
	}
	if matchCount == 0 {
		return "", 0
	}
	var out []string
	for i, blk := range blocks {
		if keep[i] {
			out = append(out, blk.text)
		}
	}
	return strings.Join(out, "\n\n"), matchCount
}

func parseFoldedTerms(query string) []string {
	var out []string
	for tok := range strings.FieldsSeq(model.FoldASCII(query)) {
		tok = strings.Trim(tok, `"`)
		if tok != "" {
			out = append(out, tok)
		}
	}
	return out
}

func blockMatchesAll(txt string, terms []string) bool {
	folded := model.FoldASCII(txt)
	for _, t := range terms {
		if !strings.Contains(folded, t) {
			return false
		}
	}
	return true
}

func expandBlockContext(blocks []mdBlock, keep []bool, idx, contextN int) {
	if contextN <= 0 {
		return
	}
	for d := 1; d <= contextN && idx-d >= 0; d++ {
		if blocks[idx-d].isHeading {
			break
		}
		keep[idx-d] = true
	}
	for d := 1; d <= contextN && idx+d < len(blocks); d++ {
		if blocks[idx+d].isHeading {
			break
		}
		keep[idx+d] = true
	}
}

func keepEnclosingHeadings(blocks []mdBlock, keep []bool, idx int) {
	minLevel := 7
	if blocks[idx].isHeading {
		minLevel = blocks[idx].level
	}
	for j := idx - 1; j >= 0; j-- {
		if blocks[j].isHeading && blocks[j].level < minLevel {
			keep[j] = true
			minLevel = blocks[j].level
			if minLevel == 1 {
				break
			}
		}
	}
}

func splitMarkdownBlocks(rawMD string) []mdBlock {
	src := []byte(rawMD)
	doc := mdEngine.Parser().Parse(text.NewReader(src))
	lineOffs := computeLineOffsets(src)
	var blocks []mdBlock
	var lastEnd int
	lines := strings.Split(rawMD, "\n")

	for child := doc.FirstChild(); child != nil; child = child.NextSibling() {
		startLine, endLine := blockLineSpan(child, lineOffs, lines, lastEnd)
		if startLine < lastEnd {
			startLine = lastEnd
		}
		if endLine > len(lines) {
			endLine = len(lines)
		}
		if startLine >= endLine {
			continue
		}
		txt := strings.TrimRight(strings.Join(lines[startLine:endLine], "\n"), "\n")
		if strings.TrimSpace(txt) == "" {
			continue
		}
		blk := mdBlock{text: txt}
		if h, ok := child.(*ast.Heading); ok {
			blk.isHeading = true
			blk.level = h.Level
		}
		if _, ok := child.(*extast.Table); ok {
			blk.isTable = true
		}
		blocks = append(blocks, blk)
		lastEnd = endLine
	}
	if len(blocks) == 0 && strings.TrimSpace(rawMD) != "" {
		return []mdBlock{{text: strings.TrimSpace(rawMD)}}
	}
	return blocks
}

func blockLineSpan(n ast.Node, lineOffs []int, lines []string, floor int) (start, end int) {
	if _, isFence := n.(*ast.FencedCodeBlock); isFence {
		return fencedBlockLineSpan(n, lineOffs, lines, floor)
	}
	if n.Lines().Len() > 0 {
		return byteRangeToLines(lineOffs, n.Lines().At(0).Start, n.Lines().At(n.Lines().Len()-1).Stop)
	}
	if minLine, maxLine, ok := walkBlockLineBounds(n, lineOffs, lines, floor); ok {
		return max(minLine, floor), maxLine
	}
	start = floor
	for start < len(lines) && strings.TrimSpace(lines[start]) == "" {
		start++
	}
	end = start
	for end < len(lines) && strings.TrimSpace(lines[end]) != "" {
		end++
	}
	return start, end
}

func byteRangeToLines(lineOffs []int, startByte, stopByte int) (startLine, endLine int) {
	s := byteToLine(lineOffs, startByte)
	e := byteToLine(lineOffs, max(stopByte-1, startByte)) + 1
	return s, e
}

func walkBlockLineBounds(n ast.Node, lineOffs []int, lines []string, floor int) (minLine, maxLine int, ok bool) {
	minLine, maxLine = -1, -1
	expand := func(s, e int) {
		if minLine < 0 || s < minLine {
			minLine = s
		}
		if e > maxLine {
			maxLine = e
		}
	}
	_ = ast.Walk(n, func(c ast.Node, entering bool) (ast.WalkStatus, error) {
		if !entering || c == n {
			return ast.WalkContinue, nil
		}
		if _, isFence := c.(*ast.FencedCodeBlock); isFence {
			expand(fencedBlockLineSpan(c, lineOffs, lines, floor))
			return ast.WalkSkipChildren, nil
		}
		if c.Type() == ast.TypeBlock {
			for i := range c.Lines().Len() {
				seg := c.Lines().At(i)
				expand(byteRangeToLines(lineOffs, seg.Start, seg.Stop))
			}
		}
		if t, isText := c.(*ast.Text); isText {
			expand(byteRangeToLines(lineOffs, t.Segment.Start, t.Segment.Stop))
		}
		return ast.WalkContinue, nil
	})
	return minLine, maxLine, minLine >= 0 && maxLine > minLine
}

func fencedBlockLineSpan(n ast.Node, lineOffs []int, lines []string, floor int) (start, end int) {
	if n.Lines().Len() > 0 {
		start = max(byteToLine(lineOffs, n.Lines().At(0).Start)-1, floor)
	} else {
		start = findFenceStartLine(lines, floor)
	}
	if start >= len(lines) {
		return len(lines), len(lines)
	}
	fenceChar, fenceLen, ok := parseFenceOpen([]byte(lines[start]))
	end = start + 1
	for end < len(lines) {
		closed := ok && isFenceClose([]byte(lines[end]), fenceChar, fenceLen)
		end++
		if closed {
			break
		}
	}
	return start, end
}

func findFenceStartLine(lines []string, floor int) int {
	for i := floor; i < len(lines); i++ {
		if _, _, ok := parseFenceOpen([]byte(lines[i])); ok {
			return i
		}
	}
	return len(lines)
}
