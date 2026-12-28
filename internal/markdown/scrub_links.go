package markdown

import (
	"regexp"
	"strings"

	"github.com/yuin/goldmark/text"
	"go.yaml.in/yaml/v4"

	"github.com/fmind/brain-framework/v44/internal/model"
)

var embeddedRecordRefRe = regexp.MustCompile(`(?i)\b([a-z][a-z0-9-]*):([^\s\]\)"` + "`" + `]+)`)

// ScrubOutOfViewLinks strips out-of-view frontmatter links/superseded_by, drops
// out-of-view reference definitions, and unwraps out-of-view Markdown links while
// preserving code blocks, code spans, images, URLs, and allowed targets.
func ScrubOutOfViewLinks(
	raw []byte,
	noteRef string,
	allowedNotes map[string]bool,
	allowedSources map[string]bool,
	allowedAnchors map[string]map[string]bool,
	siblingRoots map[string]string,
) ([]byte, error) {
	fm, rawFM, body, err := SplitFrontmatter(raw, noteRef, true)
	if err != nil {
		return nil, err
	}
	newFM, fmChanged, err := scrubFrontmatterOutOfView(fm, rawFM, noteRef, allowedNotes, allowedSources, allowedAnchors, siblingRoots)
	if err != nil {
		return nil, err
	}
	newBody, bodyChanged := scrubBodyOutOfView(body, noteRef, allowedNotes, allowedSources, allowedAnchors, siblingRoots)
	if !fmChanged && !bodyChanged {
		return raw, nil
	}
	return []byte(newFM + newBody), nil
}

func scrubFrontmatterOutOfView(
	fm map[string]any, //allow:dynamic-map scrubs links across arbitrary YAML frontmatter trees
	rawFM, noteRef string,
	allowedNotes, allowedSources map[string]bool,
	allowedAnchors map[string]map[string]bool,
	siblingRoots map[string]string,
) (string, bool, error) {
	if rawFM == "" {
		return "", false, nil
	}
	opts := ParseLinkOptions{
		BasePath:               noteRef,
		RelativeBase:           false,
		AllowRootSlash:         true,
		AllowBrainRootUnprefix: true,
		SiblingRoots:           siblingRoots,
	}
	changed := scrubSupersededByFM(fm, noteRef, opts, allowedNotes, allowedSources, allowedAnchors)
	if scrubLinksListFM(fm, noteRef, opts, allowedNotes, allowedSources, allowedAnchors) {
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
	allowedNotes, allowedSources map[string]bool,
	allowedAnchors map[string]map[string]bool,
) bool {
	rawSup, ok := fm["superseded_by"]
	if !ok || rawSup == nil {
		return false
	}
	sup, isStr := rawSup.(string)
	if isStr && isParsedTargetAllowed(sup, noteRef, opts, allowedNotes, allowedSources, allowedAnchors, true) {
		return false
	}
	delete(fm, "superseded_by")
	return true
}

func scrubLinksListFM(
	fm map[string]any, //allow:dynamic-map scrubs links across arbitrary YAML frontmatter trees
	noteRef string,
	opts ParseLinkOptions,
	allowedNotes, allowedSources map[string]bool,
	allowedAnchors map[string]map[string]bool,
) bool {
	rawLinks, ok := fm["links"]
	if !ok || rawLinks == nil {
		return false
	}
	list, isList := rawLinks.([]any)
	if !isList {
		return false
	}
	kept := make([]any, 0, len(list))
	for _, item := range list {
		if isFMLinkEntryAllowed(item, noteRef, opts, allowedNotes, allowedSources, allowedAnchors) {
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

func isFMLinkEntryAllowed(
	item any,
	noteRef string,
	opts ParseLinkOptions,
	allowedNotes, allowedSources map[string]bool,
	allowedAnchors map[string]map[string]bool,
) bool {
	var target string
	switch tv := item.(type) {
	case string:
		target = tv
	case map[string]any: //allow:dynamic-map scrubs links across arbitrary YAML frontmatter trees
		target = model.StringField(tv, "to")
	default:
		return false
	}
	if strings.TrimSpace(target) == "" {
		return false
	}
	return isParsedTargetAllowed(target, noteRef, opts, allowedNotes, allowedSources, allowedAnchors, false)
}

func isParsedTargetAllowed(
	rawTarget, noteRef string,
	opts ParseLinkOptions,
	allowedNotes, allowedSources map[string]bool,
	allowedAnchors map[string]map[string]bool,
	noteOnly bool,
) bool {
	trimmed := firstLinkToken(rawTarget)
	if trimmed == "" {
		return true
	}
	if after, isHash := strings.CutPrefix(trimmed, "#"); isHash {
		return isAnchorAllowed(noteRef, after, allowedAnchors)
	}
	pl, err := ParseLink(trimmed, opts)
	if err != nil {
		return false
	}
	switch pl.Kind {
	case "url":
		return !noteOnly
	case "note":
		if !allowedNotes[pl.To] {
			return false
		}
		return isAnchorAllowed(pl.To, pl.Anchor, allowedAnchors)
	case "record":
		if noteOnly {
			return false
		}
		src, _, ok := ParseRecordRef(pl.To)
		return ok && allowedSources[src]
	default:
		return false
	}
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

func firstLinkToken(raw string) string {
	s := strings.TrimSpace(raw)
	if s == "" {
		return ""
	}
	if sp := strings.IndexAny(s, " \t"); sp >= 0 {
		s = s[:sp]
	}
	return strings.Trim(s, "<>")
}

func scrubBodyOutOfView(
	body, noteRef string,
	allowedNotes, allowedSources map[string]bool,
	allowedAnchors map[string]map[string]bool,
	siblingRoots map[string]string,
) (string, bool) {
	src := []byte(body)
	doc := mdBlockEngine.Parser().Parse(text.NewReader(src))
	codeLines := collectCodeLines(doc, src)
	lines := strings.Split(body, "\n")
	refDefs := collectRefDefs(lines, codeLines)
	maxRefKeyLen := maxRefDefKeyLen(refDefs)
	opts := ParseLinkOptions{
		BasePath:               noteRef,
		RelativeBase:           true,
		AllowRootSlash:         false,
		AllowBrainRootUnprefix: false,
		SiblingRoots:           siblingRoots,
	}
	changed := false
	out := make([]string, 0, len(lines))
	for i, line := range lines {
		if codeLines[i] {
			out = append(out, line)
			continue
		}
		if m := refDefLineRe.FindStringSubmatch(line); len(m) == 3 && !strings.HasPrefix(strings.TrimLeft(line, " "), "[^") {
			if !isParsedTargetAllowed(m[2], noteRef, opts, allowedNotes, allowedSources, allowedAnchors, false) {
				changed = true
				continue
			}
			out = append(out, line)
			continue
		}
		rewritten, lineChanged := scrubInlineLine(line, noteRef, opts, refDefs, maxRefKeyLen, allowedNotes, allowedSources, allowedAnchors)
		if lineChanged {
			changed = true
		}
		out = append(out, rewritten)
	}
	if !changed {
		return body, false
	}
	return collapseBlankLines(strings.Join(out, "\n")), true
}

func scrubInlineLine(
	line, noteRef string,
	opts ParseLinkOptions,
	refDefs map[string]string,
	maxRefKeyLen int,
	allowedNotes, allowedSources map[string]bool,
	allowedAnchors map[string]map[string]bool,
) (string, bool) {
	sc := newInlineScan(line, refDefs, maxRefKeyLen)
	var b strings.Builder
	changed := false
	for i := 0; i < len(line); {
		if line[i] == '`' {
			end := sc.skipCodeSpan(i)
			b.WriteString(line[i:end])
			i = end
			continue
		}
		if line[i] == '!' && i+1 < len(line) && line[i+1] == '[' {
			if end, ok := matchImageSpan(sc, i, refDefs); ok {
				b.WriteString(line[i:end])
				i = end
				continue
			}
		}
		if line[i] == '[' {
			if label, dest, end, ok := matchBracketLinkSpan(sc, i, refDefs); ok {
				if isParsedTargetAllowed(dest, noteRef, opts, allowedNotes, allowedSources, allowedAnchors, false) {
					b.WriteString(line[i:end])
				} else {
					b.WriteString(sanitizeUnwrappedLabel(label, allowedSources))
					changed = true
				}
				i = end
				continue
			}
		}
		b.WriteByte(line[i])
		i++
	}
	if !changed {
		return line, false
	}
	return b.String(), true
}

func matchImageSpan(sc *inlineScan, start int, refDefs map[string]string) (int, bool) {
	openIdx := start + 1
	labelEnd := sc.closingBracket(openIdx)
	if labelEnd < 0 {
		return start, false
	}
	after := labelEnd + 1
	if after < len(sc.line) && sc.line[after] == '(' {
		closeParen := sc.closingParen(after)
		if closeParen < 0 {
			return start, false
		}
		return closeParen + 1, true
	}
	if _, next, ok := resolveRefLink(sc, after, sc.line[openIdx+1:labelEnd], refDefs); ok {
		return next, true
	}
	return start, false
}

func matchBracketLinkSpan(sc *inlineScan, openIdx int, refDefs map[string]string) (label, dest string, end int, ok bool) {
	labelEnd := sc.closingBracket(openIdx)
	if labelEnd < 0 {
		return "", "", openIdx, false
	}
	label = sc.line[openIdx+1 : labelEnd]
	after := labelEnd + 1
	if after < len(sc.line) && sc.line[after] == '(' {
		closeParen := sc.closingParen(after)
		if closeParen < 0 {
			return "", "", openIdx, false
		}
		return label, firstLinkToken(sc.line[after+1 : closeParen]), closeParen + 1, true
	}
	if resolved, next, found := resolveRefLink(sc, after, label, refDefs); found {
		return label, firstLinkToken(resolved), next, true
	}
	return "", "", openIdx, false
}

func sanitizeUnwrappedLabel(label string, allowedSources map[string]bool) string {
	for _, m := range embeddedRecordRefRe.FindAllStringSubmatch(label, -1) {
		scheme := strings.ToLower(m[1])
		id := m[2]
		if urlSchemes[scheme] || allowedSources[scheme] || !model.NameRe.MatchString(scheme) {
			continue
		}
		if IsValidRecordID(id) {
			return "redacted"
		}
	}
	return label
}
