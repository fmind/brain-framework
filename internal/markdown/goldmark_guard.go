package markdown

import (
	"sort"

	"github.com/yuin/goldmark"
	"github.com/yuin/goldmark/ast"
	"github.com/yuin/goldmark/extension"
	"github.com/yuin/goldmark/parser"
	"github.com/yuin/goldmark/text"
	"github.com/yuin/goldmark/util"
)

const (
	maxLinkDestScan   = 4096
	maxLinkParenDepth = 32
)

var (
	linkTokenCacheKey = parser.NewContextKey()
	mdBlockEngine     = goldmark.New(
		goldmark.WithParser(
			parser.NewParser(
				parser.WithBlockParsers(parser.DefaultBlockParsers()...),
				parser.WithParagraphTransformers(parser.DefaultParagraphTransformers()...),
			),
		),
		goldmark.WithExtensions(
			extension.Table,
			extension.TaskList,
			extension.Footnote,
		),
	)
)

type bareTokenCache struct {
	start int
	end   int
	bad   []bool
}

func (c *bareTokenCache) isBad(off int) bool {
	idx := off - c.start
	return idx >= 0 && idx < len(c.bad) && c.bad[idx]
}

func newGuardedMarkdownParser() parser.Parser {
	inlines := parser.DefaultInlineParsers()
	for i, pv := range inlines {
		if pv.Priority == 200 {
			if inner, ok := pv.Value.(parser.InlineParser); ok {
				inlines[i] = util.Prioritized(&guardedLinkParser{inner: inner}, pv.Priority)
			}
		}
	}
	return parser.NewParser(
		parser.WithBlockParsers(parser.DefaultBlockParsers()...),
		parser.WithInlineParsers(inlines...),
		parser.WithParagraphTransformers(parser.DefaultParagraphTransformers()...),
	)
}

type guardedLinkParser struct {
	inner parser.InlineParser
}

func (s *guardedLinkParser) Trigger() []byte {
	return []byte{'!', '[', ']'}
}

func (s *guardedLinkParser) Parse(parent ast.Node, block text.Reader, pc parser.Context) ast.Node {
	line, seg := block.PeekLine()
	if len(line) >= 2 && line[0] == ']' && line[1] == '(' {
		if isPathologicalLinkDest(block, line[2:], seg.Start+2, pc) {
			return s.inner.Parse(parent, &suppressParenReader{Reader: block, parenOffset: seg.Start + 1}, pc)
		}
	}
	return s.inner.Parse(parent, block, pc)
}

func peekNextDestLine(block text.Reader) ([]byte, int) {
	savedLine, savedPos := block.Position()
	block.Advance(2) // skip "]("
	block.SkipSpaces()
	nextLine, nextSeg := block.PeekLine()
	block.SetPosition(savedLine, savedPos)
	return nextLine, nextSeg.Start
}

func isPathologicalLinkDest(block text.Reader, rest []byte, destStart int, pc parser.Context) bool {
	i := 0
	for i < len(rest) && (rest[i] == ' ' || rest[i] == '\t') {
		i++
	}
	if i < len(rest) && util.IsSpace(rest[i]) {
		nextLine, nextStart := peekNextDestLine(block)
		if len(nextLine) == 0 {
			return true
		}
		rest = nextLine
		destStart = nextStart
		i = 0
	}
	if i >= len(rest) {
		return true
	}
	if rest[i] == ')' {
		return false
	}
	if rest[i] == '<' {
		return isPathologicalAngleDest(rest[i+1:])
	}
	return isPathologicalBareDest(rest[i:], destStart+i, pc)
}

func isPathologicalAngleDest(rest []byte) bool {
	for i := 0; i < len(rest); i++ {
		if i > maxLinkDestScan {
			return true
		}
		c := rest[i]
		if c == '\\' && i+1 < len(rest) && util.IsPunct(rest[i+1]) {
			i++
			continue
		}
		if c == '>' {
			return false
		}
		if c == '<' || c == '\n' || c == '\r' {
			return true
		}
	}
	return true
}

func isPathologicalBareDest(rest []byte, startOff int, pc parser.Context) bool {
	if cached, ok := pc.Get(linkTokenCacheKey).(*bareTokenCache); ok && startOff >= cached.start && startOff < cached.end {
		return cached.isBad(startOff)
	}
	opened, exceeded := 0, false
	for i := 0; i < len(rest); i++ {
		if i > maxLinkDestScan {
			exceeded = true
		}
		c := rest[i]
		if c == '\\' && i+1 < len(rest) && util.IsPunct(rest[i+1]) {
			i++
			continue
		}
		if c == '(' || c == ')' {
			var stop, bad bool
			opened, exceeded, stop, bad = stepBareParen(c, opened, exceeded)
			if stop {
				if bad {
					tc := buildBareTokenCache(rest[:i+1], startOff)
					pc.Set(linkTokenCacheKey, tc)
				}
				return bad
			}
			continue
		}
		if util.IsSpace(c) {
			if i <= maxLinkDestScan && !exceeded {
				return false
			}
			tc := buildBareTokenCache(rest[:i], startOff)
			pc.Set(linkTokenCacheKey, tc)
			return tc.isBad(startOff)
		}
	}
	tc := buildBareTokenCache(rest, startOff)
	pc.Set(linkTokenCacheKey, tc)
	return tc.isBad(startOff)
}

func stepBareParen(c byte, opened int, exceeded bool) (newOpened int, newExceeded, stop, bad bool) {
	if c == '(' {
		opened++
		return opened, exceeded || opened > maxLinkParenDepth, false, false
	}
	opened--
	if opened < 0 {
		return opened, exceeded, true, exceeded
	}
	return opened, exceeded, false, false
}

// buildBareTokenCache computes exact destination validity for every candidate byte
// in a single oversized bare token using monotonic stacks (O(M log M) worst case,
// zero false positives on later valid titled or angle-bracket links).
func tokenParenDepths(tok []byte) []int {
	n := len(tok)
	depth := make([]int, n+1)
	for i := 0; i < n; i++ {
		c := tok[i]
		depth[i+1] = depth[i]
		if c == '\\' && i+1 < n && util.IsPunct(tok[i+1]) {
			depth[i+2] = depth[i]
			i++
			continue
		}
		switch c {
		case '(':
			depth[i+1] = depth[i] + 1
		case ')':
			depth[i+1] = depth[i] - 1
		}
	}
	return depth
}

func isBareStartBad(depth, maxStack []int, j, n, closeAt int) bool {
	hasCloser := depth[closeAt] < depth[j]
	limit := closeAt
	if !hasCloser {
		limit = n + 1
	}
	peak := depth[j]
	if idx := sort.Search(len(maxStack), func(k int) bool { return maxStack[k] < limit }); idx < len(maxStack) {
		if depth[maxStack[idx]] > peak {
			peak = depth[maxStack[idx]]
		}
	}
	span := closeAt - j
	if hasCloser {
		span--
	}
	return span > maxLinkDestScan || peak-depth[j] > maxLinkParenDepth
}

func buildBareTokenCache(tok []byte, startOff int) *bareTokenCache {
	n := len(tok)
	depth := tokenParenDepths(tok)
	bad := make([]bool, n)
	var closeStack []int
	var maxStack []int
	for j := n; j >= 0; j-- {
		for len(closeStack) > 0 && depth[closeStack[len(closeStack)-1]] >= depth[j] {
			closeStack = closeStack[:len(closeStack)-1]
		}
		closeAt := n
		if len(closeStack) > 0 {
			closeAt = closeStack[len(closeStack)-1]
		}
		if j < n && isBareStartBad(depth, maxStack, j, n, closeAt) {
			bad[j] = true
		}
		closeStack = append(closeStack, j)
		for len(maxStack) > 0 && depth[maxStack[len(maxStack)-1]] <= depth[j] {
			maxStack = maxStack[:len(maxStack)-1]
		}
		maxStack = append(maxStack, j)
	}
	return &bareTokenCache{start: startOff, end: startOff + n, bad: bad}
}

type suppressParenReader struct {
	text.Reader

	parenOffset int
}

func (r *suppressParenReader) Peek() byte {
	_, seg := r.PeekLine()
	if seg.Start == r.parenOffset {
		return 0
	}
	return r.Reader.Peek()
}
