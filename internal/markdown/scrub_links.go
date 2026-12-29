package markdown

import (
	"fmt"
	"regexp"
	"strings"

	"github.com/yuin/goldmark/ast"
	"github.com/yuin/goldmark/parser"
	"github.com/yuin/goldmark/text"
	"github.com/yuin/goldmark/util"
	"go.yaml.in/yaml/v4"

	"github.com/fmind/brain-framework/v45/internal/model"
)

const maxInlineScrubDepth = 64

var (
	embeddedRecordRefRe = regexp.MustCompile(`(?i)\b([a-z][a-z0-9-]*):([^\s\]\)"` + "`" + `]+)`)
	listMarkerPrefixRe  = regexp.MustCompile(`^[ \t]*(?:[-*+]|\d{1,9}[.)])(?:[ \t]+|$)`)
	autoLinkSchemeRe    = regexp.MustCompile(`^[A-Za-z][A-Za-z0-9+.-]{1,31}:[^\s<>]*$`)
)

// ExportLinkPolicy defines which targets survive bf export link scrubbing.
type ExportLinkPolicy struct {
	AllowedNotes      map[string]bool
	AllowedSources    map[string]bool
	AllowedAnchors    map[string]map[string]bool
	AllowedRecordRefs map[string]map[string]bool // non-nil entry restricts a filtered source to surviving refs
	SiblingRoots      map[string]string
}

// ScrubOutOfViewLinks strips out-of-view frontmatter links/superseded_by, drops
// out-of-view CommonMark reference definitions (including multiline and nested-container),
// and unwraps out-of-view Markdown links and autolinks while preserving code blocks,
// code spans, images, URLs, and allowed targets in linear time.
func ScrubOutOfViewLinks(raw []byte, noteRef string, policy ExportLinkPolicy) ([]byte, error) {
	fm, rawFM, body, err := SplitFrontmatter(raw, noteRef, true)
	if err != nil {
		return nil, err
	}
	newFM, fmChanged, err := scrubFrontmatterOutOfView(fm, rawFM, noteRef, policy)
	if err != nil {
		return nil, err
	}
	newBody, bodyChanged := scrubBodyOutOfView(body, noteRef, policy)
	if !fmChanged && !bodyChanged {
		return raw, nil
	}
	return []byte(newFM + newBody), nil
}

// ScrubRecordOutOfViewLinks removes out-of-view entries from a memory record's
// links and superseded_by fields in place, returning true when rec was modified.
func ScrubRecordOutOfViewLinks(rec map[string]any, policy ExportLinkPolicy) bool { //allow:dynamic-map scrubs links across arbitrary decoded JSONL records
	opts := structuredLinkOpts("", policy)
	changed := scrubSupersededByFM(rec, "", opts, policy)
	if scrubRecordLinksList(rec, opts, policy) {
		changed = true
	}
	return changed
}

// VerifyExportedRecordLinks fails closed if any memory record links or superseded_by
// entries violate policy.
func VerifyExportedRecordLinks(rec map[string]any, label string, policy ExportLinkPolicy) error { //allow:dynamic-map verifies arbitrary decoded JSONL records
	opts := structuredLinkOpts("", policy)
	if rawSup, ok := rec["superseded_by"]; ok && rawSup != nil {
		sup, isStr := rawSup.(string)
		if !isStr || !isStructuredTargetAllowed(sup, "", opts, policy, true) {
			return model.NewRuntimeError("export_link_leak", label+": out-of-view superseded_by survived export scrubbing", nil)
		}
	}
	rawLinks, ok := rec["links"]
	if !ok || rawLinks == nil {
		return nil
	}
	list, isList := rawLinks.([]any)
	if !isList {
		return model.NewRuntimeError("export_link_leak", label+": non-array links field survived export scrubbing", nil)
	}
	for _, item := range list {
		if !isRecordLinkEntryAllowed(item, opts, policy) {
			return model.NewRuntimeError("export_link_leak", label+": out-of-view memory link survived export scrubbing", nil)
		}
	}
	return nil
}

// VerifyExportedNoteRaw parses an exported Markdown note with goldmark and fails closed
// if any link, autolink, image-nested link, or link reference definition violates policy.
func VerifyExportedNoteRaw(raw []byte, noteRef string, policy ExportLinkPolicy) error {
	_, _, body, err := SplitFrontmatter(raw, noteRef, false)
	if err != nil {
		return err
	}
	src := []byte(body)
	pctx := parser.NewContext()
	doc := mdEngine.Parser().Parse(text.NewReader(src), parser.WithContext(pctx))
	opts := proseLinkOpts(noteRef, policy)
	for _, ref := range pctx.References() {
		dest := string(ref.Destination())
		if !isStructuredTargetAllowed(dest, noteRef, opts, policy, false) {
			return model.NewRuntimeError("export_link_leak", fmt.Sprintf("%s: out-of-view reference definition %q survived export scrubbing", noteRef, dest), nil)
		}
	}
	return ast.Walk(doc, func(n ast.Node, entering bool) (ast.WalkStatus, error) {
		if !entering {
			return ast.WalkContinue, nil
		}
		switch node := n.(type) {
		case *ast.Link:
			dest := string(node.Destination)
			if !isStructuredTargetAllowed(dest, noteRef, opts, policy, false) {
				return ast.WalkStop, model.NewRuntimeError("export_link_leak", fmt.Sprintf("%s: out-of-view link %q survived export scrubbing", noteRef, dest), nil)
			}
		case *ast.AutoLink:
			dest := string(node.URL(src))
			if !isStructuredTargetAllowed(dest, noteRef, opts, policy, false) {
				return ast.WalkStop, model.NewRuntimeError("export_link_leak", fmt.Sprintf("%s: out-of-view autolink %q survived export scrubbing", noteRef, dest), nil)
			}
		}
		return ast.WalkContinue, nil
	})
}

// IsExportLinkAllowed reports whether a compiled model.Link is permitted under policy.
func IsExportLinkAllowed(link model.Link, policy ExportLinkPolicy) bool {
	switch link.Kind {
	case "url":
		_, err := ValidateURL(link.To, "url")
		return err == nil
	case "note":
		if !policy.AllowedNotes[link.To] {
			return false
		}
		return isAnchorAllowed(link.To, link.Anchor, policy.AllowedAnchors)
	case "record":
		return isRecordRefAllowed(link.To, policy)
	default:
		return false
	}
}

func structuredLinkOpts(noteRef string, policy ExportLinkPolicy) ParseLinkOptions {
	return ParseLinkOptions{
		BasePath:               noteRef,
		RelativeBase:           false,
		AllowRootSlash:         true,
		AllowBrainRootUnprefix: true,
		SiblingRoots:           policy.SiblingRoots,
	}
}

func proseLinkOpts(noteRef string, policy ExportLinkPolicy) ParseLinkOptions {
	return ParseLinkOptions{
		BasePath:               noteRef,
		RelativeBase:           true,
		AllowRootSlash:         false,
		AllowBrainRootUnprefix: false,
		SiblingRoots:           policy.SiblingRoots,
	}
}

func scrubFrontmatterOutOfView(
	fm map[string]any, //allow:dynamic-map scrubs links across arbitrary YAML frontmatter trees
	rawFM, noteRef string,
	policy ExportLinkPolicy,
) (string, bool, error) {
	if rawFM == "" {
		return "", false, nil
	}
	opts := structuredLinkOpts(noteRef, policy)
	changed := scrubSupersededByFM(fm, noteRef, opts, policy)
	if scrubLinksListFM(fm, noteRef, opts, policy) {
		changed = true
	}
	if !changed {
		return rawFM, false, nil
	}
	if len(fm) == 0 {
		return "", true, nil
	}
	encoded, err := yaml.Marshal(fm)
	if err != nil {
		return "", false, err
	}
	return "---\n" + string(encoded) + "---\n", true, nil
}

func scrubSupersededByFM(
	fm map[string]any, //allow:dynamic-map scrubs links across arbitrary YAML frontmatter trees
	noteRef string,
	opts ParseLinkOptions,
	policy ExportLinkPolicy,
) bool {
	rawSup, ok := fm["superseded_by"]
	if !ok || rawSup == nil {
		return false
	}
	sup, isStr := rawSup.(string)
	if isStr && isStructuredTargetAllowed(sup, noteRef, opts, policy, true) {
		return false
	}
	delete(fm, "superseded_by")
	return true
}

func scrubLinksListFM(
	fm map[string]any, //allow:dynamic-map scrubs links across arbitrary YAML frontmatter trees
	noteRef string,
	opts ParseLinkOptions,
	policy ExportLinkPolicy,
) bool {
	rawLinks, ok := fm["links"]
	if !ok || rawLinks == nil {
		return false
	}
	list, isList := rawLinks.([]any)
	if !isList {
		delete(fm, "links")
		return true
	}
	kept := make([]any, 0, len(list))
	for _, item := range list {
		if isFMLinkEntryAllowed(item, noteRef, opts, policy) {
			kept = append(kept, item)
		}
	}
	if len(kept) == len(list) {
		return false
	}
	if len(kept) == 0 {
		delete(fm, "links")
	} else {
		fm["links"] = kept
	}
	return true
}

func scrubRecordLinksList(
	rec map[string]any, //allow:dynamic-map scrubs links across arbitrary decoded JSONL records
	opts ParseLinkOptions,
	policy ExportLinkPolicy,
) bool {
	rawLinks, ok := rec["links"]
	if !ok || rawLinks == nil {
		return false
	}
	list, isList := rawLinks.([]any)
	if !isList {
		delete(rec, "links")
		return true
	}
	kept := make([]any, 0, len(list))
	for _, item := range list {
		if isRecordLinkEntryAllowed(item, opts, policy) {
			kept = append(kept, item)
		}
	}
	if len(kept) == len(list) {
		return false
	}
	if len(kept) == 0 {
		delete(rec, "links")
	} else {
		rec["links"] = kept
	}
	return true
}

func isRecordLinkEntryAllowed(item any, opts ParseLinkOptions, policy ExportLinkPolicy) bool {
	switch tv := item.(type) {
	case string:
		return isStructuredTargetAllowed(tv, "", opts, policy, false)
	case map[string]any: //allow:dynamic-map inspects arbitrary decoded JSONL link objects
		target := strings.TrimSpace(model.StringField(tv, "to"))
		if target == "" {
			return false
		}
		kind := model.StringField(tv, "kind")
		anchor := strings.TrimSpace(model.StringField(tv, "anchor"))
		if kind == "url" {
			if anchor != "" {
				return false
			}
			_, err := ValidateURL(target, "url")
			return err == nil
		}
		if kind == "brain" {
			return false
		}
		pl, err := ParseLink(target, opts)
		if err != nil {
			return false
		}
		if kind != "" && pl.Kind != kind {
			return false
		}
		if !isParsedLinkAllowed(pl, policy, false) {
			return false
		}
		if anchor != "" {
			if pl.Kind != "note" || (pl.Anchor != "" && pl.Anchor != anchor) {
				return false
			}
			return isAnchorAllowed(pl.To, anchor, policy.AllowedAnchors)
		}
		return true
	default:
		return false
	}
}

func isFMLinkEntryAllowed(item any, noteRef string, opts ParseLinkOptions, policy ExportLinkPolicy) bool {
	var target string
	switch tv := item.(type) {
	case string:
		target = tv
	case map[string]any: //allow:dynamic-map scrubs links across arbitrary YAML frontmatter trees
		target = model.StringField(tv, "to")
	default:
		return false
	}
	return isStructuredTargetAllowed(target, noteRef, opts, policy, false)
}

func isStructuredTargetAllowed(rawTarget, noteRef string, opts ParseLinkOptions, policy ExportLinkPolicy, noteOnly bool) bool {
	trimmed := strings.TrimSpace(rawTarget)
	if trimmed == "" {
		return false
	}
	if after, isHash := strings.CutPrefix(trimmed, "#"); isHash {
		return noteRef != "" && isAnchorAllowed(noteRef, after, policy.AllowedAnchors)
	}
	pl, err := ParseLink(trimmed, opts)
	if err != nil {
		return false
	}
	return isParsedLinkAllowed(pl, policy, noteOnly)
}

func isParsedLinkAllowed(pl ParsedLink, policy ExportLinkPolicy, noteOnly bool) bool {
	switch pl.Kind {
	case "url":
		return !noteOnly
	case "note":
		if !policy.AllowedNotes[pl.To] {
			return false
		}
		return isAnchorAllowed(pl.To, pl.Anchor, policy.AllowedAnchors)
	case "record":
		if noteOnly {
			return false
		}
		return isRecordRefAllowed(pl.To, policy)
	default:
		return false
	}
}

func isRecordRefAllowed(ref string, policy ExportLinkPolicy) bool {
	src, _, ok := ParseRecordRef(ref)
	if !ok || !policy.AllowedSources[src] {
		return false
	}
	if allowedRefs := policy.AllowedRecordRefs[src]; allowedRefs != nil {
		return allowedRefs[ref]
	}
	return true
}

func isAnchorAllowed(noteRef, anchor string, allowedAnchors map[string]map[string]bool) bool {
	if anchor == "" {
		return true
	}
	ancs, ok := allowedAnchors[noteRef]
	if !ok || ancs == nil {
		return true
	}
	return ancs[anchor]
}

func collectGoldmarkRefDefs(pctx parser.Context) map[string]string {
	refs := pctx.References()
	defs := make(map[string]string, len(refs))
	for _, r := range refs {
		key := normalizeRefLabel(string(r.Label()))
		if key == "" {
			continue
		}
		if _, exists := defs[key]; !exists {
			defs[key] = string(r.Destination())
		}
	}
	return defs
}

func scrubBodyOutOfView(body, noteRef string, policy ExportLinkPolicy) (string, bool) {
	src := []byte(body)
	pctx := parser.NewContext()
	doc := mdEngine.Parser().Parse(text.NewReader(src), parser.WithContext(pctx))
	codeLines := collectCodeLines(doc, src)
	refDefs := collectGoldmarkRefDefs(pctx)
	maxRefKeyLen := maxRefDefKeyLen(refDefs)
	opts := proseLinkOpts(noteRef, policy)

	lines := strings.Split(body, "\n")
	lines, codeLines, refChanged := stripDisallowedRefDefs(lines, codeLines, refDefs, noteRef, opts, policy)

	changed := refChanged
	out := make([]string, 0, len(lines))
	for i := 0; i < len(lines); {
		if codeLines[i] || isChunkBoundaryLine(lines[i]) {
			out = append(out, lines[i])
			i++
			continue
		}
		start := i
		for i < len(lines) && !codeLines[i] && !isChunkBoundaryLine(lines[i]) {
			i++
		}
		chunk := strings.Join(lines[start:i], "\n")
		sc := newInlineScan(chunk, refDefs, maxRefKeyLen)
		rewritten, chunkChanged := scrubInlineRange(sc, 0, len(chunk), noteRef, opts, refDefs, policy, 0)
		if chunkChanged {
			changed = true
			out = append(out, strings.Split(rewritten, "\n")...)
		} else {
			out = append(out, lines[start:i]...)
		}
	}
	if !changed {
		return body, false
	}
	return collapseBlankLines(strings.Join(out, "\n")), true
}

func isChunkBoundaryLine(line string) bool {
	return strings.TrimSpace(stripLeadingQuotePrefix(line)) == ""
}

func stripRefDefContainerPrefix(line string) string {
	s := line
	for {
		prev := s
		s = stripLeadingQuotePrefix(s)
		if loc := listMarkerPrefixRe.FindStringIndex(s); loc != nil {
			s = s[loc[1]:]
		}
		if s == prev {
			break
		}
	}
	return strings.TrimLeft(s, " \t")
}

func stripDisallowedRefDefs(
	lines []string,
	codeLines map[int]bool,
	refDefs map[string]string,
	noteRef string,
	opts ParseLinkOptions,
	policy ExportLinkPolicy,
) ([]string, map[int]bool, bool) {
	if len(refDefs) == 0 {
		return lines, codeLines, false
	}
	out := make([]string, 0, len(lines))
	newCode := make(map[int]bool, len(codeLines))
	noCloseAfter := map[byte]int{}
	changed := false
	for i := 0; i < len(lines); {
		if codeLines[i] {
			newCode[len(out)] = true
			out = append(out, lines[i])
			i++
			continue
		}
		if labelKey, dest, endIdx, ok := matchRefDefSpan(lines, codeLines, i, noCloseAfter); ok {
			if gmDest, exists := refDefs[labelKey]; exists {
				if !isStructuredTargetAllowed(dest, noteRef, opts, policy, false) || !isStructuredTargetAllowed(gmDest, noteRef, opts, policy, false) {
					changed = true
					i = endIdx + 1
					continue
				}
				// Advance past kept multiline ref def so continuation lines are not rescanned.
				out = append(out, lines[i:endIdx+1]...)
				i = endIdx + 1
				continue
			}
		}
		out = append(out, lines[i])
		i++
	}
	if !changed {
		return lines, codeLines, false
	}
	return out, newCode, true
}

func matchRefDefSpan(lines []string, codeLines map[int]bool, start int, noCloseAfter map[byte]int) (labelKey, dest string, endIdx int, ok bool) {
	first := stripRefDefContainerPrefix(lines[start])
	if !strings.HasPrefix(first, "[") || strings.HasPrefix(first, "[^") {
		return "", "", start, false
	}
	var labelBuf strings.Builder
	cur := start
	rest := first[1:]
	for {
		closeIdx, badBracket := findUnescapedBracket(rest)
		if badBracket {
			return "", "", start, false
		}
		if closeIdx >= 0 {
			labelBuf.WriteString(rest[:closeIdx])
			after := rest[closeIdx+1:]
			if !strings.HasPrefix(after, ":") {
				return "", "", start, false
			}
			rest = after[1:]
			break
		}
		labelBuf.WriteString(rest)
		labelBuf.WriteByte('\n')
		if labelBuf.Len() > maxRefLabelLen {
			return "", "", start, false
		}
		cur++
		if cur >= len(lines) || codeLines[cur] || isChunkBoundaryLine(lines[cur]) {
			return "", "", start, false
		}
		rest = stripRefDefContainerPrefix(lines[cur])
	}
	labelKey = normalizeRefLabel(labelBuf.String())
	if labelKey == "" {
		return "", "", start, false
	}
	rest = strings.TrimSpace(rest)
	if rest == "" {
		cur++
		if cur >= len(lines) || codeLines[cur] || isChunkBoundaryLine(lines[cur]) {
			return "", "", start, false
		}
		rest = strings.TrimSpace(stripRefDefContainerPrefix(lines[cur]))
	}
	dest, rem := splitRefDestToken(rest)
	if dest == "" {
		return "", "", start, false
	}
	endIdx = consumeOptionalRefTitle(lines, codeLines, cur, rem, noCloseAfter)
	return labelKey, dest, endIdx, true
}

func findUnescapedBracket(s string) (idx int, badBracket bool) {
	for i := 0; i < len(s); i++ {
		switch s[i] {
		case '\\':
			i++
		case '[':
			return -1, true
		case ']':
			return i, false
		}
	}
	return -1, false
}

func splitRefDestToken(s string) (dest, rem string) {
	if s == "" {
		return "", ""
	}
	if s[0] == '<' {
		for i := 1; i < len(s); i++ {
			if s[i] == '\\' {
				i++
				continue
			}
			if s[i] == '<' {
				return "", ""
			}
			if s[i] == '>' {
				return s[1:i], strings.TrimSpace(s[i+1:])
			}
		}
		return "", ""
	}
	if sp := strings.IndexAny(s, " \t"); sp >= 0 {
		return s[:sp], strings.TrimSpace(s[sp:])
	}
	return s, ""
}

func consumeOptionalRefTitle(lines []string, codeLines map[int]bool, cur int, rem string, noCloseAfter map[byte]int) int {
	if rem != "" {
		return consumeInlineRefTitle(lines, codeLines, cur, rem, noCloseAfter)
	}
	return consumeNextLineRefTitle(lines, codeLines, cur, noCloseAfter)
}

func consumeInlineRefTitle(lines []string, codeLines map[int]bool, cur int, rem string, noCloseAfter map[byte]int) int {
	delim, ok := titleCloseDelim(rem[0])
	if !ok {
		return cur
	}
	if findTitleEnd(rem[1:], delim) >= 0 {
		return cur
	}
	if lim, blocked := noCloseAfter[delim]; blocked && cur >= lim {
		return cur
	}
	for next := cur + 1; next < len(lines) && !codeLines[next] && !isChunkBoundaryLine(lines[next]); next++ {
		if findTitleEnd(stripRefDefContainerPrefix(lines[next]), delim) >= 0 {
			return next
		}
	}
	noCloseAfter[delim] = cur
	return cur
}

func consumeNextLineRefTitle(lines []string, codeLines map[int]bool, cur int, noCloseAfter map[byte]int) int {
	next := cur + 1
	if next >= len(lines) || codeLines[next] || isChunkBoundaryLine(lines[next]) {
		return cur
	}
	cand := strings.TrimSpace(stripRefDefContainerPrefix(lines[next]))
	if cand == "" {
		return cur
	}
	delim, ok := titleCloseDelim(cand[0])
	if !ok {
		return cur
	}
	if closeIdx := findTitleEnd(cand[1:], delim); closeIdx >= 0 {
		if strings.TrimSpace(cand[2+closeIdx:]) == "" {
			return next
		}
		return cur
	}
	if lim, blocked := noCloseAfter[delim]; blocked && next >= lim {
		return cur
	}
	for j := next + 1; j < len(lines) && !codeLines[j] && !isChunkBoundaryLine(lines[j]); j++ {
		line := strings.TrimSpace(stripRefDefContainerPrefix(lines[j]))
		if closeIdx := findTitleEnd(line, delim); closeIdx >= 0 {
			if strings.TrimSpace(line[closeIdx+1:]) == "" {
				return j
			}
			return cur
		}
	}
	noCloseAfter[delim] = next
	return cur
}

func titleCloseDelim(open byte) (byte, bool) {
	switch open {
	case '"':
		return '"', true
	case '\'':
		return '\'', true
	case '(':
		return ')', true
	default:
		return 0, false
	}
}

func findTitleEnd(s string, delim byte) int {
	for i := 0; i < len(s); i++ {
		if s[i] == '\\' {
			i++
			continue
		}
		if s[i] == delim {
			return i
		}
	}
	return -1
}

func scrubInlineRange(
	sc *inlineScan,
	lo, hi int,
	noteRef string,
	opts ParseLinkOptions,
	refDefs map[string]string,
	policy ExportLinkPolicy,
	depth int,
) (string, bool) {
	chunk := sc.line
	var b strings.Builder
	changed := false
	for i := lo; i < hi; {
		if repl, next, stepChanged, handled := scrubInlineTokenAt(sc, i, hi, noteRef, opts, refDefs, policy, depth); handled {
			b.WriteString(repl)
			if stepChanged {
				changed = true
			}
			i = next
			continue
		}
		b.WriteByte(chunk[i])
		i++
	}
	if !changed {
		return chunk[lo:hi], false
	}
	return b.String(), true
}

func scrubInlineTokenAt(
	sc *inlineScan,
	pos, hi int,
	noteRef string,
	opts ParseLinkOptions,
	refDefs map[string]string,
	policy ExportLinkPolicy,
	depth int,
) (repl string, next int, changed, handled bool) {
	chunk := sc.line
	switch chunk[pos] {
	case '\\':
		if pos+1 < hi && util.IsPunct(chunk[pos+1]) {
			return chunk[pos : pos+2], pos + 2, false, true
		}
	case '`':
		end := min(sc.skipCodeSpan(pos), hi)
		return chunk[pos:end], end, false, true
	case '<':
		return scrubAutoLinkAt(chunk, pos, hi, noteRef, opts, policy)
	case '!':
		if pos+1 < hi && chunk[pos+1] == '[' {
			return scrubImageAt(sc, pos, hi, noteRef, opts, refDefs, policy, depth)
		}
	case '[':
		return scrubBracketLinkAt(sc, pos, hi, noteRef, opts, refDefs, policy, depth)
	}
	return "", pos, false, false
}

func scrubAutoLinkAt(chunk string, pos, hi int, noteRef string, opts ParseLinkOptions, policy ExportLinkPolicy) (repl string, end int, changed, matched bool) {
	gt := strings.IndexByte(chunk[pos+1:hi], '>')
	if gt < 0 {
		return "", pos, false, false
	}
	inner := chunk[pos+1 : pos+1+gt]
	if !autoLinkSchemeRe.MatchString(inner) {
		return "", pos, false, false
	}
	end = pos + 1 + gt + 1
	if isStructuredTargetAllowed(inner, noteRef, opts, policy, false) {
		return chunk[pos:end], end, false, true
	}
	return "redacted", end, true, true
}

func scrubImageAt(
	sc *inlineScan,
	pos, hi int,
	noteRef string,
	opts ParseLinkOptions,
	refDefs map[string]string,
	policy ExportLinkPolicy,
	depth int,
) (repl string, end int, changed, matched bool) {
	altEnd, end, ok := matchImageSpanBounded(sc, pos, hi, refDefs)
	if !ok {
		return "", pos, false, false
	}
	if depth < maxInlineScrubDepth && strings.ContainsAny(sc.line[pos+2:altEnd], "[<") {
		if scrubbedAlt, altChanged := scrubInlineRange(sc, pos+2, altEnd, noteRef, opts, refDefs, policy, depth+1); altChanged {
			return "![" + scrubbedAlt + sc.line[altEnd:end], end, true, true
		}
	}
	return sc.line[pos:end], end, false, true
}

func scrubBracketLinkAt(
	sc *inlineScan,
	pos, hi int,
	noteRef string,
	opts ParseLinkOptions,
	refDefs map[string]string,
	policy ExportLinkPolicy,
	depth int,
) (repl string, end int, changed, matched bool) {
	labelEnd, dest, end, ok := matchBracketLinkSpanBounded(sc, pos, hi, refDefs)
	if !ok {
		return "", pos, false, false
	}
	label := sc.line[pos+1 : labelEnd]
	innerChanged := false
	if depth < maxInlineScrubDepth && strings.ContainsAny(label, "[<") {
		if scrubbedInner, ic := scrubInlineRange(sc, pos+1, labelEnd, noteRef, opts, refDefs, policy, depth+1); ic {
			label = scrubbedInner
			innerChanged = true
		}
	}
	if isStructuredTargetAllowed(dest, noteRef, opts, policy, false) {
		if innerChanged {
			return "[" + label + sc.line[labelEnd:end], end, true, true
		}
		return sc.line[pos:end], end, false, true
	}
	return sanitizeUnwrappedLabel(label, policy), end, true, true
}

func matchImageSpanBounded(sc *inlineScan, start, hi int, refDefs map[string]string) (altEnd, end int, ok bool) {
	openIdx := start + 1
	altEnd = sc.closingBracket(openIdx)
	if altEnd < 0 || altEnd >= hi {
		return 0, start, false
	}
	after := altEnd + 1
	if after < hi && sc.line[after] == '(' {
		if _, closeParen, matched := parseInlineLinkTail(sc, after, hi); matched {
			return altEnd, closeParen + 1, true
		}
		return 0, start, false
	}
	if _, next, found := resolveRefLink(sc, after, sc.line[openIdx+1:altEnd], refDefs); found && next <= hi {
		return altEnd, next, true
	}
	return 0, start, false
}

func matchBracketLinkSpanBounded(sc *inlineScan, openIdx, hi int, refDefs map[string]string) (labelEnd int, dest string, end int, ok bool) {
	labelEnd = sc.closingBracket(openIdx)
	if labelEnd < 0 || labelEnd >= hi {
		return 0, "", openIdx, false
	}
	after := labelEnd + 1
	if after < hi && sc.line[after] == '(' {
		d, closeParen, matched := parseInlineLinkTail(sc, after, hi)
		if !matched {
			return 0, "", openIdx, false
		}
		return labelEnd, d, closeParen + 1, true
	}
	if resolved, next, found := resolveRefLink(sc, after, sc.line[openIdx+1:labelEnd], refDefs); found && next <= hi {
		return labelEnd, resolved, next, true
	}
	return 0, "", openIdx, false
}

// parseInlineLinkTail parses CommonMark §6.3 `(destination [title])` starting at openParen.
func parseInlineLinkTail(sc *inlineScan, openParen, hi int) (dest string, closeParen int, ok bool) {
	s := sc.line
	i := skipInlineLinkWS(s, openParen+1, hi)
	if i < hi && s[i] == ')' {
		return "", i, true
	}
	dest, i, ok = parseInlineDest(s, i, hi)
	if !ok {
		return "", openParen, false
	}
	wsStart := i
	i = skipInlineLinkWS(s, i, hi)
	if i < hi && s[i] == ')' {
		return dest, i, true
	}
	if i == wsStart || i >= hi {
		return "", openParen, false
	}
	i, ok = parseInlineTitle(sc, i, hi)
	if !ok {
		return "", openParen, false
	}
	i = skipInlineLinkWS(s, i, hi)
	if i < hi && s[i] == ')' {
		return dest, i, true
	}
	return "", openParen, false
}

func skipInlineLinkWS(s string, i, hi int) int {
	for i < hi {
		switch s[i] {
		case ' ', '\t', '\r':
			i++
		case '\n':
			i++
			for i < hi && (s[i] == ' ' || s[i] == '\t' || s[i] == '>') {
				i++
			}
		default:
			return i
		}
	}
	return i
}

func parseInlineDest(s string, start, hi int) (dest string, next int, ok bool) {
	if start >= hi {
		return "", start, false
	}
	if s[start] == '<' {
		return parseAngleInlineDest(s, start, hi)
	}
	return parseBareInlineDest(s, start, hi)
}

func parseAngleInlineDest(s string, start, hi int) (dest string, next int, ok bool) {
	for i := start + 1; i < hi; i++ {
		if s[i] == '\\' && i+1 < hi && util.IsPunct(s[i+1]) {
			i++
			continue
		}
		if s[i] == '\n' || s[i] == '<' {
			return "", start, false
		}
		if s[i] == '>' {
			return s[start+1 : i], i + 1, true
		}
	}
	return "", start, false
}

func parseBareInlineDest(s string, start, hi int) (dest string, next int, ok bool) {
	depth := 0
	i := start
	for i < hi {
		c := s[i]
		if c == '\\' && i+1 < hi && util.IsPunct(s[i+1]) {
			i += 2
			continue
		}
		if c <= 0x20 || c == 0x7f {
			break
		}
		if c == '(' {
			depth++
		} else if c == ')' {
			if depth == 0 {
				break
			}
			depth--
		}
		i++
	}
	if depth != 0 || i == start {
		return "", start, false
	}
	return s[start:i], i, true
}

func parseInlineTitle(sc *inlineScan, start, hi int) (int, bool) {
	s := sc.line
	delim, ok := titleCloseDelim(s[start])
	if !ok {
		return start, false
	}
	if sc.noCloseTitle != nil {
		if lim, blocked := sc.noCloseTitle[delim]; blocked && start >= lim {
			return start, false
		}
	}
	for i := start + 1; i < hi; i++ {
		if s[i] == '\\' && i+1 < hi && util.IsPunct(s[i+1]) {
			i++
			continue
		}
		if delim == ')' && s[i] == '(' {
			return start, false
		}
		if s[i] == delim {
			return i + 1, true
		}
	}
	if sc.noCloseTitle == nil {
		sc.noCloseTitle = map[byte]int{}
	}
	sc.noCloseTitle[delim] = start
	return start, false
}

func sanitizeUnwrappedLabel(label string, policy ExportLinkPolicy) string {
	for _, m := range embeddedRecordRefRe.FindAllStringSubmatch(label, -1) {
		scheme := strings.ToLower(m[1])
		id := m[2]
		if urlSchemes[scheme] || !model.NameRe.MatchString(scheme) || model.ReservedMemorySources[scheme] {
			continue
		}
		if IsValidRecordID(id) && !isRecordRefAllowed(scheme+":"+id, policy) {
			return "redacted"
		}
	}
	return label
}
