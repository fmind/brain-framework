package markdown

import (
	"slices"
	"strings"
)

const maxRefLabelLen = 999

type inlineScan struct {
	line         string
	closeBracket map[int]int
	closeParen   map[int]int
	ticksBuilt   bool
	tickLen      map[int]int
	tickEnd      map[int]int
	nextGT       int
	nextWS       int
	refDefs      map[string]string
	maxRefKeyLen int
	noCloseTitle map[byte]int
}

func maxRefDefKeyLen(refDefs map[string]string) int {
	maxKey := 0
	for k := range refDefs {
		if len(k) > maxKey {
			maxKey = len(k)
			if maxKey >= maxRefLabelLen {
				return maxRefLabelLen
			}
		}
	}
	return maxKey
}

func newInlineScan(line string, refDefs map[string]string, maxRefKeyLen int) *inlineScan {
	return &inlineScan{
		line:         line,
		nextGT:       -1,
		nextWS:       -1,
		refDefs:      refDefs,
		maxRefKeyLen: maxRefKeyLen,
	}
}

func (sc *inlineScan) buildTickIndex() {
	if sc.ticksBuilt {
		return
	}
	sc.ticksBuilt = true
	type tickRun struct {
		pos int
		n   int
	}
	var runs []tickRun
	for i := 0; i < len(sc.line); {
		if sc.line[i] != '`' {
			i++
			continue
		}
		j := i
		for j < len(sc.line) && sc.line[j] == '`' {
			j++
		}
		runs = append(runs, tickRun{pos: i, n: j - i})
		i = j
	}
	if len(runs) == 0 {
		return
	}
	sc.tickLen = make(map[int]int, len(runs))
	sc.tickEnd = make(map[int]int, len(runs))
	lastByLen := map[int]int{}
	for _, r := range slices.Backward(runs) {
		sc.tickLen[r.pos] = r.n
		if end, ok := lastByLen[r.n]; ok {
			sc.tickEnd[r.pos] = end
		}
		lastByLen[r.n] = r.pos + r.n
	}
}

func (sc *inlineScan) skipCodeSpan(start int) int {
	sc.buildTickIndex()
	if end, ok := sc.tickEnd[start]; ok {
		return end
	}
	if n, ok := sc.tickLen[start]; ok {
		return start + n
	}
	ticks := 0
	for start+ticks < len(sc.line) && sc.line[start+ticks] == '`' {
		ticks++
	}
	return start + ticks
}

func (sc *inlineScan) matchAngleAutoLink(start int) int {
	if sc.nextGT == -2 {
		return start
	}
	if sc.nextGT == -1 || sc.nextGT <= start {
		idx := strings.IndexByte(sc.line[start+1:], '>')
		if idx < 0 {
			sc.nextGT = -2
			return start
		}
		sc.nextGT = start + 1 + idx
	}
	inner := sc.line[start+1 : sc.nextGT]
	if !strings.HasPrefix(inner, "https://") && !strings.HasPrefix(inner, "http://") && !strings.HasPrefix(inner, "mailto:") {
		return start
	}
	if sc.nextWS == -1 || (sc.nextWS >= 0 && sc.nextWS <= start) {
		if idx := strings.IndexAny(sc.line[start+1:], " \t"); idx < 0 {
			sc.nextWS = -2
		} else {
			sc.nextWS = start + 1 + idx
		}
	}
	if sc.nextWS >= 0 && sc.nextWS < sc.nextGT {
		return start
	}
	return sc.nextGT + 1
}

func (sc *inlineScan) closingBracket(openIdx int) int {
	if sc.closeBracket == nil {
		sc.closeBracket = map[int]int{}
		var stack []int
		for i := 0; i < len(sc.line); i++ {
			switch sc.line[i] {
			case '\\':
				if i+1 < len(sc.line) {
					i++
				}
			case '`':
				i = sc.skipCodeSpan(i) - 1
			case '[':
				stack = append(stack, i)
			case ']':
				if n := len(stack); n > 0 {
					sc.closeBracket[stack[n-1]] = i
					stack = stack[:n-1]
				}
			}
		}
	}
	if end, ok := sc.closeBracket[openIdx]; ok {
		return end
	}
	return -1
}

func (sc *inlineScan) closingParen(openIdx int) int {
	if sc.closeParen == nil {
		sc.closeParen = map[int]int{}
		var stack []int
		for i := 0; i < len(sc.line); i++ {
			switch sc.line[i] {
			case '\\':
				if len(stack) > 0 {
					i++
				}
			case '(':
				stack = append(stack, i)
			case ')':
				if n := len(stack); n > 0 {
					sc.closeParen[stack[n-1]] = i
					stack = stack[:n-1]
				}
			}
		}
	}
	if end, ok := sc.closeParen[openIdx]; ok {
		return end
	}
	return -1
}
