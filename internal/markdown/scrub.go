package markdown

import (
	"slices"
	"strings"

	"github.com/yuin/goldmark/ast"
	extast "github.com/yuin/goldmark/extension/ast"
	"github.com/yuin/goldmark/text"
)

// ScrubMarkdownByAttrs removes notes, heading sections (including blockquoted heading
// subtrees), list items, table rows, paragraphs, and full multi-paragraph footnotes
// matching excludeAttrs for bf view export. Fails closed on malformed heading attrs.
func ScrubMarkdownByAttrs(raw []byte, excludeAttrs map[string][]string) (scrubbed []byte, dropNote bool, err error) {
	if len(excludeAttrs) == 0 {
		return raw, false, nil
	}
	fm, rawFM, body, err := SplitFrontmatter(raw, "note", true)
	if err != nil {
		return nil, false, err
	}
	if FrontmatterMatchesAttrs(fm, excludeAttrs) {
		return nil, true, nil
	}
	bodyBytes := []byte(body)
	doc := mdEngine.Parser().Parse(text.NewReader(bodyBytes))
	lineOffs := computeLineOffsets(bodyBytes)
	bodyLines := strings.Split(body, "\n")
	codeLines := collectCodeLines(doc, bodyBytes)
	fenceSpans := computeFenceSpans(doc, lineOffs, bodyLines)

	var drops [][2]int
	sections, secErr := scrubMarkdownSectionsStrict(body, codeLines)
	if secErr != nil {
		return nil, false, secErr
	}
	for _, s := range sections {
		if AttrsMatch(s.Meta, excludeAttrs) {
			drops = append(drops, [2]int{s.StartLine, s.EndLine})
		}
	}
	inlineDrops, idErr := collectInlineDropRanges(doc, bodyBytes, lineOffs, bodyLines, fenceSpans, excludeAttrs)
	if idErr != nil {
		return nil, false, idErr
	}
	drops = append(drops, inlineDrops...)
	if len(drops) == 0 {
		return raw, false, nil
	}
	merged := mergeRanges(drops)
	dropLine := make([]bool, len(bodyLines))
	for _, r := range merged {
		for i := max(0, r[0]); i < min(len(bodyLines), r[1]); i++ {
			dropLine[i] = true
		}
	}
	var kept []string
	for i, line := range bodyLines {
		if !dropLine[i] {
			kept = append(kept, line)
		}
	}
	cleanBody := collapseBlankLines(strings.Join(kept, "\n"))
	return []byte(rawFM + cleanBody), false, nil
}

func scrubMarkdownSectionsStrict(body string, codeLines map[int]bool) ([]SectionSpan, error) {
	secs, err := ParseMarkdownSectionsStrict(body)
	if err != nil {
		return nil, err
	}
	lines := strings.Split(body, "\n")
	for i, line := range lines {
		if codeLines[i] {
			continue
		}
		trimmed := strings.TrimLeft(line, " \t>")
		if strings.HasPrefix(trimmed, "#") {
			rest := strings.TrimLeft(trimmed, "#")
			if strings.HasPrefix(rest, " ") || strings.HasPrefix(rest, "\t") {
				if _, _, _, err := SplitTrailingAttrs(strings.TrimSpace(rest)); err != nil {
					return nil, err
				}
			}
		}
	}
	return secs, nil
}

func collectInlineDropRanges(doc ast.Node, src []byte, lineOffs []int, lines []string, fenceSpans map[*ast.FencedCodeBlock][2]int, excludeAttrs map[string][]string) ([][2]int, error) {
	var drops [][2]int
	err := ast.Walk(doc, func(n ast.Node, entering bool) (ast.WalkStatus, error) {
		if !entering {
			return ast.WalkContinue, nil
		}
		switch node := n.(type) {
		case *ast.FencedCodeBlock, *ast.CodeBlock:
			return ast.WalkSkipChildren, nil
		case *ast.Blockquote:
			bqDrops, bqErr := collectBlockquoteHeadingDrops(node, src, lineOffs, lines, fenceSpans, excludeAttrs)
			if bqErr != nil {
				return ast.WalkStop, bqErr
			}
			drops = append(drops, bqDrops...)
		case *extast.Footnote:
			r, drop, attrErr := footnoteDropRange(node, src, lineOffs, lines, fenceSpans, excludeAttrs)
			if attrErr != nil {
				return ast.WalkStop, attrErr
			}
			if drop {
				drops = append(drops, r)
				return ast.WalkSkipChildren, nil
			}
		case *ast.Heading, *ast.ListItem, *extast.TableHeader, *extast.TableRow, *ast.Paragraph:
			r, drop, attrErr := inlineNodeDropRange(n, src, lineOffs, lines, fenceSpans, excludeAttrs)
			if attrErr != nil {
				return ast.WalkStop, attrErr
			}
			if drop {
				drops = append(drops, r)
				return ast.WalkSkipChildren, nil
			}
		}
		return ast.WalkContinue, nil
	})
	return drops, err
}

func collectBlockquoteHeadingDrops(bq *ast.Blockquote, src []byte, lineOffs []int, lines []string, fenceSpans map[*ast.FencedCodeBlock][2]int, excludeAttrs map[string][]string) ([][2]int, error) {
	bqRange, hasBQ := nodeLineRange(bq, lineOffs, lines, fenceSpans)
	if !hasBQ {
		return nil, nil
	}
	var drops [][2]int
	for child := bq.FirstChild(); child != nil; child = child.NextSibling() {
		h, ok := child.(*ast.Heading)
		if !ok || !endsWithTextNode(h) {
			continue
		}
		txt := strings.TrimSpace(extractInlinePlain(h, src))
		_, attrs, found, err := SplitTrailingAttrs(txt)
		if err != nil {
			return nil, err
		}
		if !found || !AttrsMatch(attrs.Meta, excludeAttrs) {
			continue
		}
		hr, ok := nodeLineRange(h, lineOffs, lines, fenceSpans)
		if !ok {
			continue
		}
		endLine := bqRange[1]
		for sib := h.NextSibling(); sib != nil; sib = sib.NextSibling() {
			if nextH, isH := sib.(*ast.Heading); isH && nextH.Level <= h.Level {
				if nr, ok := nodeLineRange(nextH, lineOffs, lines, fenceSpans); ok {
					endLine = nr[0]
				}
				break
			}
		}
		drops = append(drops, [2]int{hr[0], endLine})
	}
	return drops, nil
}

func footnoteDropRange(fn *extast.Footnote, src []byte, lineOffs []int, lines []string, fenceSpans map[*ast.FencedCodeBlock][2]int, excludeAttrs map[string][]string) ([2]int, bool, error) {
	for child := fn.FirstChild(); child != nil; child = child.NextSibling() {
		match, err := blockMatchesExcludeAttrs(child, src, excludeAttrs, true)
		if err != nil {
			return [2]int{}, false, err
		}
		if match {
			r, ok := nodeLineRange(fn, lineOffs, lines, fenceSpans)
			return r, ok, nil
		}
	}
	return [2]int{}, false, nil
}

func inlineNodeDropRange(node ast.Node, src []byte, lineOffs []int, lines []string, fenceSpans map[*ast.FencedCodeBlock][2]int, excludeAttrs map[string][]string) ([2]int, bool, error) {
	match, attrErr := nodeMatchesExcludeAttrs(node, src, excludeAttrs)
	if attrErr != nil {
		return [2]int{}, false, attrErr
	}
	if !match {
		return [2]int{}, false, nil
	}
	r, ok := nodeLineRange(node, lineOffs, lines, fenceSpans)
	return r, ok, nil
}

func nodeMatchesExcludeAttrs(node ast.Node, src []byte, excludeAttrs map[string][]string) (bool, error) {
	switch node.Kind() {
	case extast.KindTableHeader, extast.KindTableRow:
		for cell := node.FirstChild(); cell != nil; cell = cell.NextSibling() {
			match, err := inlineLinesMatchExcludeAttrs(cell, src, excludeAttrs)
			if err != nil || match {
				return match, err
			}
		}
		return false, nil
	case ast.KindListItem:
		for child := node.FirstChild(); child != nil; child = child.NextSibling() {
			match, err := blockMatchesExcludeAttrs(child, src, excludeAttrs, false)
			if err != nil || match {
				return match, err
			}
		}
		return false, nil
	default:
		return inlineLinesMatchExcludeAttrs(node, src, excludeAttrs)
	}
}

func blockMatchesExcludeAttrs(block ast.Node, src []byte, excludeAttrs map[string][]string, recurseLists bool) (bool, error) {
	switch block.Kind() {
	case ast.KindFencedCodeBlock, ast.KindCodeBlock:
		return false, nil
	case ast.KindList, ast.KindListItem:
		if !recurseLists {
			return false, nil
		}
		for child := block.FirstChild(); child != nil; child = child.NextSibling() {
			match, err := blockMatchesExcludeAttrs(child, src, excludeAttrs, recurseLists)
			if err != nil || match {
				return match, err
			}
		}
		return false, nil
	case ast.KindParagraph, ast.KindTextBlock, ast.KindHeading:
		return inlineLinesMatchExcludeAttrs(block, src, excludeAttrs)
	default:
		for child := block.FirstChild(); child != nil; child = child.NextSibling() {
			match, err := blockMatchesExcludeAttrs(child, src, excludeAttrs, recurseLists)
			if err != nil || match {
				return match, err
			}
		}
		return false, nil
	}
}

func inlineLinesMatchExcludeAttrs(n ast.Node, src []byte, excludeAttrs map[string][]string) (bool, error) {
	if n.FirstChild() == nil {
		return false, nil
	}
	var segBuf strings.Builder
	var lastChild ast.Node
	checkSeg := func() (bool, error) {
		if lastChild == nil {
			segBuf.Reset()
			return false, nil
		}
		_, isText := lastChild.(*ast.Text)
		txt := strings.TrimSpace(segBuf.String())
		segBuf.Reset()
		lastChild = nil
		if !isText || txt == "" {
			return false, nil
		}
		_, attrs, found, err := SplitTrailingAttrs(txt)
		if err != nil {
			return false, err
		}
		return found && AttrsMatch(attrs.Meta, excludeAttrs), nil
	}
	for c := n.FirstChild(); c != nil; c = c.NextSibling() {
		if _, isBacklink := c.(*extast.FootnoteBacklink); isBacklink {
			continue
		}
		if t, ok := c.(*ast.Text); ok {
			segBuf.Write(t.Segment.Value(src))
			lastChild = c
			if t.SoftLineBreak() || t.HardLineBreak() {
				match, err := checkSeg()
				if err != nil || match {
					return match, err
				}
			}
			continue
		}
		segBuf.WriteString(extractInlinePlain(c, src))
		lastChild = c
	}
	return checkSeg()
}

func nodeLineRange(n ast.Node, lineOffs []int, lines []string, fenceSpans map[*ast.FencedCodeBlock][2]int) ([2]int, bool) {
	minLine, maxLine := -1, -1
	expand := func(s, e int) {
		if minLine < 0 || s < minLine {
			minLine = s
		}
		if e > maxLine {
			maxLine = e
		}
	}
	update := func(startByte, stopByte int) {
		expand(byteToLine(lineOffs, startByte), byteToLine(lineOffs, max(stopByte-1, startByte))+1)
	}
	_ = ast.Walk(n, func(c ast.Node, entering bool) (ast.WalkStatus, error) {
		if !entering {
			return ast.WalkContinue, nil
		}
		if fb, isFence := c.(*ast.FencedCodeBlock); isFence {
			fs, fe := fenceNodeSpan(fb, lineOffs, lines, fenceSpans, max(0, minLine))
			expand(fs, fe)
			return ast.WalkSkipChildren, nil
		}
		if c.Type() == ast.TypeBlock {
			for i := range c.Lines().Len() {
				seg := c.Lines().At(i)
				update(seg.Start, seg.Stop)
			}
		}
		if t, ok := c.(*ast.Text); ok {
			update(t.Segment.Start, t.Segment.Stop)
		}
		return ast.WalkContinue, nil
	})
	if minLine < 0 {
		return [2]int{}, false
	}
	return [2]int{minLine, maxLine}, true
}

func fenceNodeSpan(fb *ast.FencedCodeBlock, lineOffs []int, lines []string, fenceSpans map[*ast.FencedCodeBlock][2]int, floor int) (start, end int) {
	if r, ok := fenceSpans[fb]; ok {
		return r[0], r[1]
	}
	return fencedBlockLineSpan(fb, lineOffs, lines, floor)
}

func mergeRanges(in [][2]int) [][2]int {
	if len(in) == 0 {
		return nil
	}
	slices.SortFunc(in, func(a, b [2]int) int {
		if a[0] != b[0] {
			return a[0] - b[0]
		}
		return a[1] - b[1]
	})
	out := [][2]int{in[0]}
	for _, r := range in[1:] {
		last := &out[len(out)-1]
		if r[0] <= last[1] {
			last[1] = max(last[1], r[1])
		} else {
			out = append(out, r)
		}
	}
	return out
}

func collapseBlankLines(s string) string {
	for strings.Contains(s, "\n\n\n") {
		s = strings.ReplaceAll(s, "\n\n\n", "\n\n")
	}
	return s
}
