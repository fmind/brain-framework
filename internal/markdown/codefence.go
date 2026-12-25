package markdown

import (
	"bytes"
	"strings"

	"github.com/yuin/goldmark/ast"
	extast "github.com/yuin/goldmark/extension/ast"
	"github.com/yuin/goldmark/text"

	"github.com/fmind/brain-framework/v41/internal/model"
)

// collectCodeLines derives code line coverage directly from the goldmark AST so
// unclosed fences inside nested lists never mask subsequent document sections.
func collectCodeLines(doc ast.Node, src []byte) map[int]bool {
	codeLines := map[int]bool{}
	if doc == nil {
		return codeLines
	}
	lineOffs := computeLineOffsets(src)
	strLines := strings.Split(string(src), "\n")
	fenceSpans := computeFenceSpans(doc, lineOffs, strLines)
	for _, r := range fenceSpans {
		for ln := r[0]; ln < r[1]; ln++ {
			codeLines[ln] = true
		}
	}
	_ = ast.Walk(doc, func(n ast.Node, entering bool) (ast.WalkStatus, error) {
		if !entering {
			return ast.WalkContinue, nil
		}
		if cb, ok := n.(*ast.CodeBlock); ok {
			for i := range cb.Lines().Len() {
				seg := cb.Lines().At(i)
				codeLines[byteToLine(lineOffs, seg.Start)] = true
			}
			return ast.WalkSkipChildren, nil
		}
		return ast.WalkContinue, nil
	})
	return codeLines
}

func computeFenceSpans(doc ast.Node, lineOffs []int, lines []string) map[*ast.FencedCodeBlock][2]int {
	spans := map[*ast.FencedCodeBlock][2]int{}
	if doc == nil {
		return spans
	}
	nextLine := 0
	var savedNext []int
	_ = ast.Walk(doc, func(n ast.Node, entering bool) (ast.WalkStatus, error) {
		if entering {
			if fn, ok := n.(*extast.Footnote); ok {
				savedNext = append(savedNext, nextLine)
				nextLine = footnoteStartLine(fn, lineOffs, lines)
				return ast.WalkContinue, nil
			}
			if fb, ok := n.(*ast.FencedCodeBlock); ok {
				s, e := fencedBlockLineSpan(fb, lineOffs, lines, nextLine)
				spans[fb] = [2]int{s, e}
				nextLine = max(nextLine, e)
				return ast.WalkSkipChildren, nil
			}
			if t, ok := n.(*ast.Text); ok && t.Segment.Stop > t.Segment.Start {
				nextLine = max(nextLine, byteToLine(lineOffs, t.Segment.Stop-1)+1)
			}
			return ast.WalkContinue, nil
		}
		if _, ok := n.(*extast.Footnote); ok && len(savedNext) > 0 {
			nextLine = savedNext[len(savedNext)-1]
			savedNext = savedNext[:len(savedNext)-1]
			return ast.WalkContinue, nil
		}
		if n.Type() == ast.TypeBlock && n.Lines().Len() > 0 {
			lastSeg := n.Lines().At(n.Lines().Len() - 1)
			nextLine = max(nextLine, byteToLine(lineOffs, max(lastSeg.Stop-1, lastSeg.Start))+1)
		}
		return ast.WalkContinue, nil
	})
	return spans
}

func footnoteStartLine(fn *extast.Footnote, lineOffs []int, lines []string) int {
	minLine := -1
	update := func(b int) {
		ln := byteToLine(lineOffs, b)
		if minLine < 0 || ln < minLine {
			minLine = ln
		}
	}
	_ = ast.Walk(fn, func(c ast.Node, entering bool) (ast.WalkStatus, error) {
		if !entering {
			return ast.WalkContinue, nil
		}
		if c.Type() == ast.TypeBlock && c.Lines().Len() > 0 {
			update(c.Lines().At(0).Start)
		}
		if fb, ok := c.(*ast.FencedCodeBlock); ok && fb.Info != nil && fb.Info.Segment.Len() > 0 {
			update(fb.Info.Segment.Start)
		}
		if t, ok := c.(*ast.Text); ok && t.Segment.Stop > t.Segment.Start {
			update(t.Segment.Start)
		}
		return ast.WalkContinue, nil
	})
	if minLine < 0 {
		return 0
	}
	for i := min(minLine, len(lines)-1); i >= 0; i-- {
		cur := stripContainerPrefix([]byte(lines[i]))
		if bytes.HasPrefix(cur, []byte("[^")) {
			if idx := bytes.Index(cur, []byte("]:")); idx > 2 && !bytes.ContainsAny(cur[:idx], " \t") {
				return i
			}
		}
	}
	return 0
}

func stripBlockPrefix(line []byte) []byte {
	cur := line
	for {
		next := stripOneBlockPrefix(cur)
		if len(next) == len(cur) {
			return next
		}
		cur = next
	}
}

func stripOneBlockPrefix(line []byte) []byte {
	cur := stripFootnotePrefix(stripContainerPrefix(line))
	if len(cur) == 0 {
		return cur
	}
	switch cur[0] {
	case '-', '*', '+':
		if len(cur) == 1 || cur[1] == ' ' || cur[1] == '\t' {
			return bytes.TrimLeft(cur[1:], " \t")
		}
	default:
		if cur[0] >= '0' && cur[0] <= '9' {
			i := 0
			for i < len(cur) && cur[i] >= '0' && cur[i] <= '9' {
				i++
			}
			if i < len(cur) && (cur[i] == '.' || cur[i] == ')') && (i+1 == len(cur) || cur[i+1] == ' ' || cur[i+1] == '\t') {
				return bytes.TrimLeft(cur[i+1:], " \t")
			}
		}
	}
	return cur
}

func stripFootnotePrefix(cur []byte) []byte {
	if !bytes.HasPrefix(cur, []byte("[^")) {
		return cur
	}
	if idx := bytes.Index(cur, []byte("]:")); idx > 2 && !bytes.ContainsAny(cur[:idx], " \t") {
		return bytes.TrimLeft(cur[idx+2:], " \t")
	}
	return cur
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

type mdBlock struct {
	text      string
	isHeading bool
	level     int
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
	doc := mdBlockEngine.Parser().Parse(text.NewReader(src))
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
		firstBody := byteToLine(lineOffs, n.Lines().At(0).Start)
		lastSeg := n.Lines().At(n.Lines().Len() - 1)
		lastBody := byteToLine(lineOffs, max(lastSeg.Stop-1, lastSeg.Start))
		start = max(firstBody-1, 0)
		end = lastBody + 1
	} else {
		if fb, ok := n.(*ast.FencedCodeBlock); ok && fb.Info != nil && fb.Info.Segment.Len() > 0 {
			start = byteToLine(lineOffs, fb.Info.Segment.Start)
		} else {
			start = findFenceStartLine(lines, floor)
		}
		end = start + 1
	}
	if start >= len(lines) {
		return len(lines), len(lines)
	}
	fenceChar, fenceLen, ok := parseFenceOpen(stripBlockPrefix([]byte(lines[start])))
	if ok && end < len(lines) && isFenceClose(stripContainerPrefix([]byte(lines[end])), fenceChar, fenceLen) {
		end++
	}
	return start, end
}

func findFenceStartLine(lines []string, floor int) int {
	for i := floor; i < len(lines); i++ {
		if _, _, ok := parseFenceOpen(stripBlockPrefix([]byte(lines[i]))); ok {
			return i
		}
	}
	return len(lines)
}
