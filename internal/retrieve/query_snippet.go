package retrieve

import (
	"cmp"
	"slices"
	"strings"
	"unicode"
	"unicode/utf8"

	"github.com/fmind/brain-framework/v44/internal/fsx"
	"github.com/fmind/brain-framework/v44/internal/index"
	"github.com/fmind/brain-framework/v44/internal/markdown"
	"github.com/fmind/brain-framework/v44/internal/model"
)

func recordToQueryItem(rec model.Record, score float64, anchor string, secBytes int, extra []string) QueryItem {
	var anchors []string
	if anchor != "" && len(extra) > 0 {
		anchors = append([]string{anchor}, extra...)
	}
	if anchor == "" {
		secBytes = 0
	}
	return QueryItem{
		Ref:          rec.Ref,
		Source:       rec.Source,
		Kind:         rec.Kind,
		Title:        rec.Title,
		Description:  rec.Description,
		Type:         rec.Type,
		Status:       rec.Status,
		Updated:      rec.Updated,
		Created:      rec.Created,
		Tags:         rec.Tags,
		Score:        score,
		Anchor:       anchor,
		SectionBytes: secBytes,
		Anchors:      anchors,
		Bytes:        int64(len(rec.Text)),
		SupersededBy: rec.SupersededBy,
	}
}

// buildFTSSnippet generates a snippet from the ranked section's compiled plain text
// (falling back to raw Markdown or rec.Text when plain section text is unavailable).
func buildFTSSnippet(store *fsx.Store, h index.SearchHit, clauses []index.QueryClause, width int) string {
	spec := buildSnippetSpec(clauses)
	if h.Record.Kind == "note" && h.Anchor != "" && markdown.IsAllowedNotePath(h.Record.Ref) {
		sliceText := extractPlainSectionText(h.Record, h.Anchor)
		if sliceText == "" && h.SectionBytes > 0 {
			sliceText = readSectionMarkdown(store, h.Record.Ref, h.SectionStart, h.SectionBytes)
		}
		if sliceText != "" {
			snip := centerSnippet(sliceText, spec, width)
			if snip != h.Record.Description {
				return snip
			}
			return ""
		}
	}
	snip := buildScanSnippet(h.Record, clauses, width)
	if snip == h.Record.Description {
		return ""
	}
	return snip
}

func extractPlainSectionText(rec model.Record, anchor string) string {
	if len(rec.Headings) == 0 || rec.Text == "" {
		return ""
	}
	targetIdx := -1
	for i, h := range rec.Headings {
		if h.ID == anchor {
			targetIdx = i
			break
		}
	}
	if targetIdx < 0 {
		return ""
	}
	foldedBody := model.FoldASCII(rec.Text)
	starts := computeHeadingOffsets(rec.Headings, foldedBody)
	start := starts[targetIdx]
	if start < 0 || start >= len(foldedBody) {
		return ""
	}
	nextStart := len(foldedBody)
	for j := targetIdx + 1; j < len(rec.Headings); j++ {
		if starts[j] >= start {
			nextStart = starts[j]
			break
		}
	}
	runes := []rune(rec.Text)
	rStart := min(foldedByteToRuneIndex(runes, start), len(runes))
	rEnd := min(foldedByteToRuneIndex(runes, nextStart), len(runes))
	if rEnd <= rStart {
		return ""
	}
	return strings.TrimSpace(string(runes[rStart:rEnd]))
}

func readSectionMarkdown(store *fsx.Store, ref string, startByte, byteLen int) string {
	raw, err := fsx.ReadRegular(store.Root(), ref, model.MaxNote, false)
	if err != nil {
		return ""
	}
	_, _, body, err := markdown.SplitFrontmatter(raw, ref, false)
	if err != nil || startByte < 0 || startByte >= len(body) {
		return ""
	}
	end := min(len(body), startByte+byteLen)
	return body[startByte:end]
}

func buildScanSnippet(rec model.Record, clauses []index.QueryClause, width int) string {
	return buildScanSnippetWithSpec(rec, buildSnippetSpec(clauses), width)
}

func buildScanSnippetWithSpec(rec model.Record, spec snippetSpec, width int) string {
	if len(spec.terms) == 0 {
		return centerSnippet(fallbackContextText(rec), spec, width)
	}
	if len(rec.Tasks) == 0 {
		if rec.Text != "" {
			snip, phraseHit, distinct := centerSnippetMatch(rec.Text, spec, width)
			if phraseHit || distinct > 0 || fallbackContextText(rec) == rec.Text {
				return snip
			}
		}
		return centerSnippet(fallbackContextText(rec), spec, width)
	}
	bestSnip, bestPhrase, bestDistinct := "", false, 0
	for _, tk := range rec.Tasks {
		if tk.Text == "" {
			continue
		}
		snip, phraseHit, distinct := centerSnippetMatch(tk.Text, spec, width)
		if betterSnippetMatch(phraseHit, distinct, bestPhrase, bestDistinct) {
			bestSnip, bestPhrase, bestDistinct = snip, phraseHit, distinct
		}
		if isOptimalSnippetMatch(bestPhrase, bestDistinct, spec) {
			return bestSnip
		}
	}
	textSnip, textTried := "", false
	if rec.Text != "" {
		textTried = true
		snip, phraseHit, distinct := centerSnippetMatch(rec.Text, spec, width)
		textSnip = snip
		if betterSnippetMatch(phraseHit, distinct, bestPhrase, bestDistinct) {
			return snip
		}
	}
	if bestPhrase || bestDistinct > 0 {
		return bestSnip
	}
	fb := fallbackContextText(rec)
	if textTried && fb == rec.Text {
		return textSnip
	}
	return centerSnippet(fb, spec, width)
}

func betterSnippetMatch(candPhrase bool, candDistinct int, bestPhrase bool, bestDistinct int) bool {
	if candPhrase != bestPhrase {
		return candPhrase
	}
	return candDistinct > bestDistinct
}

func isOptimalSnippetMatch(phraseHit bool, distinct int, spec snippetSpec) bool {
	if len(spec.explicitPhrases) > 0 {
		return phraseHit
	}
	return distinct == len(spec.terms)
}

func countDistinctTokens(toks []string) int {
	n := 0
	for i, tok := range toks {
		if !slices.Contains(toks[:i], tok) {
			n++
		}
	}
	return n
}

func fallbackContextText(rec model.Record) string {
	if rec.Description != "" {
		return rec.Description
	}
	if rec.Title != "" {
		return rec.Title
	}
	if rec.Text != "" {
		return rec.Text
	}
	return rec.Ref
}

type snippetTerm struct {
	text   string
	prefix bool
}

type snippetSpec struct {
	terms           []snippetTerm
	explicitPhrases [][]string
	fallbackPhrase  []string
}

func buildSnippetSpec(clauses []index.QueryClause) snippetSpec {
	var all []snippetTerm
	var long []snippetTerm
	idxByText := map[string]int{}
	var explicit [][]string
	for _, c := range clauses {
		toks := tokenizeFolded(c.Text)
		if c.Phrase && len(toks) >= 2 {
			explicit = append(explicit, toks)
		}
		for _, tok := range toks {
			if idx, ok := idxByText[tok]; ok {
				if c.Prefix && !c.Phrase {
					all[idx].prefix = true
				}
				continue
			}
			idxByText[tok] = len(all)
			all = append(all, snippetTerm{text: tok, prefix: c.Prefix && !c.Phrase})
		}
	}
	for _, t := range all {
		if len([]rune(t.text)) >= 2 {
			long = append(long, t)
		}
	}
	terms := long
	if len(terms) == 0 {
		terms = all
	}
	var fallback []string
	hasPrefix := slices.ContainsFunc(terms, func(t snippetTerm) bool { return t.prefix })
	if len(explicit) == 0 && len(terms) >= 2 && !hasPrefix {
		fallback = make([]string, len(terms))
		for i, t := range terms {
			fallback[i] = t.text
		}
	}
	return snippetSpec{terms: terms, explicitPhrases: explicit, fallbackPhrase: fallback}
}

func stripHeadingAttrSuffixes(body string) string {
	lines := strings.Split(body, "\n")
	changed := false
	for i, ln := range lines {
		trim := strings.TrimLeft(ln, " \t")
		if strings.HasPrefix(trim, "#") {
			if clean, _, found, err := markdown.SplitTrailingAttrs(ln); err == nil && found {
				lines[i] = clean
				changed = true
			}
		}
	}
	if !changed {
		return body
	}
	return strings.Join(lines, "\n")
}

type phraseMatcher struct {
	toks   []string
	lps    []int
	starts []int
	pos    int
}

func newPhraseMatcher(toks []string) phraseMatcher {
	lps := make([]int, len(toks))
	for i, j := 1, 0; i < len(toks); {
		if toks[i] == toks[j] {
			j++
			lps[i] = j
			i++
			continue
		}
		if j > 0 {
			j = lps[j-1]
			continue
		}
		i++
	}
	return phraseMatcher{toks: toks, lps: lps, starts: make([]int, len(toks))}
}

func (pm *phraseMatcher) step(tok []byte, overflow bool, tokStart, tokIdx int) (int, bool) {
	m := len(pm.toks)
	pm.starts[tokIdx%m] = tokStart
	if overflow {
		pm.pos = 0
		return 0, false
	}
	for pm.pos > 0 && string(tok) != pm.toks[pm.pos] {
		pm.pos = pm.lps[pm.pos-1]
	}
	if string(tok) == pm.toks[pm.pos] {
		pm.pos++
		if pm.pos == m {
			pm.pos = pm.lps[m-1]
			return pm.starts[(tokIdx-m+1)%m], true
		}
	}
	return 0, false
}

type snippetMatcher struct {
	terms     []snippetTerm
	exactID   map[string]int
	prefixes  [256][]int
	hasPrefix bool
	maxBytes  int
	explicit  []phraseMatcher
	fallback  *phraseMatcher
}

func newSnippetMatcher(spec snippetSpec) snippetMatcher {
	sm := snippetMatcher{
		terms:   spec.terms,
		exactID: make(map[string]int, len(spec.terms)),
	}
	for i, t := range spec.terms {
		sm.maxBytes = max(sm.maxBytes, len(t.text))
		if t.prefix {
			sm.hasPrefix = true
			sm.prefixes[t.text[0]] = append(sm.prefixes[t.text[0]], i)
			continue
		}
		sm.exactID[t.text] = i
	}
	if len(spec.explicitPhrases) > 0 {
		sm.explicit = make([]phraseMatcher, len(spec.explicitPhrases))
		for i, p := range spec.explicitPhrases {
			for _, tok := range p {
				sm.maxBytes = max(sm.maxBytes, len(tok))
			}
			sm.explicit[i] = newPhraseMatcher(p)
		}
	} else if len(spec.fallbackPhrase) >= 2 {
		pm := newPhraseMatcher(spec.fallbackPhrase)
		sm.fallback = &pm
	}
	return sm
}

func (sm *snippetMatcher) matchTerms(tok []byte, overflow bool, dst []int) []int {
	dst = dst[:0]
	if len(tok) == 0 {
		return dst
	}
	if !overflow {
		if id, ok := sm.exactID[string(tok)]; ok {
			dst = append(dst, id)
		}
	}
	if sm.hasPrefix {
		for _, id := range sm.prefixes[tok[0]] {
			pfx := sm.terms[id].text
			if len(tok) >= len(pfx) && string(tok[:len(pfx)]) == pfx {
				dst = append(dst, id)
			}
		}
	}
	return dst
}

type snippetHit struct {
	termID    int
	startRune int
}

type snippetWindow struct {
	width        int
	termCount    int
	counts       []int
	distinct     int
	q            []snippetHit
	head         int
	bestDistinct int
	bestStart    int
	bestEnd      int
}

func newSnippetWindow(width, termCount int) snippetWindow {
	return snippetWindow{
		width:     width,
		termCount: termCount,
		counts:    make([]int, termCount),
	}
}

func (sw *snippetWindow) add(matches []int, tokStart, tokEnd int) bool {
	winEnd := min(tokEnd, tokStart+sw.width)
	for sw.head < len(sw.q) && winEnd-sw.q[sw.head].startRune > sw.width {
		lt := sw.q[sw.head].termID
		sw.counts[lt]--
		if sw.counts[lt] == 0 {
			sw.distinct--
		}
		sw.head++
	}
	for _, id := range matches {
		if sw.counts[id] == 0 {
			sw.distinct++
		}
		sw.counts[id]++
		sw.q = append(sw.q, snippetHit{termID: id, startRune: tokStart})
	}
	if sw.distinct > sw.bestDistinct {
		sw.bestDistinct = sw.distinct
		sw.bestStart = sw.q[sw.head].startRune
		sw.bestEnd = tokEnd
	}
	if sw.head > 64 && sw.head*2 >= len(sw.q) {
		n := copy(sw.q, sw.q[sw.head:])
		sw.q = sw.q[:n]
		sw.head = 0
	}
	return sw.bestDistinct == sw.termCount
}

func isASCIIAlnum(r rune) bool {
	return (r >= 'a' && r <= 'z') || (r >= '0' && r <= '9') || (r >= 'A' && r <= 'Z')
}

func centerSnippet(body string, spec snippetSpec, width int) string {
	flat := strings.Join(strings.Fields(stripHeadingAttrSuffixes(body)), " ")
	if flat == "" {
		return ""
	}
	runes := []rune(flat)
	if len(runes) <= width {
		return flat
	}
	if len(spec.terms) == 0 && len(spec.explicitPhrases) == 0 {
		return truncateRunes(flat, width)
	}
	bestStart, bestEnd, found, _, _ := findBestSnippetSpan(runes, spec, width)
	if !found {
		return truncateRunes(flat, width)
	}
	return alignSnippetWindow(runes, bestStart, bestEnd, width)
}

func centerSnippetMatch(text string, spec snippetSpec, width int) (snippet string, phraseHit bool, distinct int) {
	flat := strings.Join(strings.Fields(stripHeadingAttrSuffixes(text)), " ")
	if flat == "" {
		return "", false, 0
	}
	runes := []rune(flat)
	if len(spec.terms) == 0 && len(spec.explicitPhrases) == 0 {
		if len(runes) <= width {
			return flat, false, 0
		}
		return truncateRunes(flat, width), false, 0
	}
	bestStart, bestEnd, found, phraseHit, distinct := findBestSnippetSpan(runes, spec, width)
	if len(runes) <= width {
		return flat, phraseHit, distinct
	}
	if !found {
		return truncateRunes(flat, width), false, 0
	}
	return alignSnippetWindow(runes, bestStart, bestEnd, width), phraseHit, distinct
}

type snippetScanner struct {
	sm         snippetMatcher
	win        snippetWindow
	buf        []byte
	matches    []int
	singleTerm bool
	inTok      bool
	overflow   bool
	tokStart   int
	tokEnd     int
	tokIdx     int
	bestStart  int
	bestEnd    int
	found      bool
	phraseHit  bool
	distinct   int
	done       bool
}

func newSnippetScanner(spec snippetSpec, width int) snippetScanner {
	sm := newSnippetMatcher(spec)
	return snippetScanner{
		sm:         sm,
		win:        newSnippetWindow(width, len(spec.terms)),
		buf:        make([]byte, 0, min(sm.maxBytes, 64)),
		matches:    make([]int, 0, 4),
		singleTerm: len(spec.terms) == 1 && len(sm.explicit) == 0,
	}
}

func (sc *snippetScanner) appendWordRune(fr rune, runeIdx int) {
	if !sc.inTok {
		sc.inTok = true
		sc.overflow = false
		sc.tokStart = runeIdx
		sc.buf = sc.buf[:0]
	}
	sc.tokEnd = runeIdx + 1
	if sc.overflow {
		return
	}
	if len(sc.buf)+utf8.RuneLen(fr) <= sc.sm.maxBytes {
		sc.buf = utf8.AppendRune(sc.buf, fr)
		return
	}
	sc.overflow = true
}

func (sc *snippetScanner) matchPhrases() bool {
	for i := range sc.sm.explicit {
		if pStart, ok := sc.sm.explicit[i].step(sc.buf, sc.overflow, sc.tokStart, sc.tokIdx); ok {
			sc.bestStart, sc.bestEnd, sc.found, sc.done = pStart, sc.tokEnd, true, true
			sc.phraseHit = true
			sc.distinct = max(sc.win.bestDistinct, countDistinctTokens(sc.sm.explicit[i].toks))
			return true
		}
	}
	if sc.sm.fallback != nil {
		if pStart, ok := sc.sm.fallback.step(sc.buf, sc.overflow, sc.tokStart, sc.tokIdx); ok {
			sc.bestStart, sc.bestEnd, sc.found, sc.done = pStart, sc.tokEnd, true, true
			sc.distinct = len(sc.sm.terms)
			return true
		}
	}
	return false
}

func (sc *snippetScanner) flush() {
	if !sc.inTok {
		return
	}
	sc.inTok = false
	if sc.matchPhrases() {
		sc.tokIdx++
		return
	}
	sc.tokIdx++
	sc.matches = sc.sm.matchTerms(sc.buf, sc.overflow, sc.matches)
	if len(sc.matches) == 0 {
		return
	}
	if sc.singleTerm {
		sc.bestStart, sc.bestEnd, sc.found, sc.done = sc.tokStart, sc.tokEnd, true, true
		sc.distinct = 1
		return
	}
	if sc.win.add(sc.matches, sc.tokStart, sc.tokEnd) && len(sc.sm.explicit) == 0 {
		sc.done = true
	}
}

func (sc *snippetScanner) feedRune(r rune, i int) {
	if r < 128 {
		if isASCIIAlnum(r) {
			if r >= 'A' && r <= 'Z' {
				r += 'a' - 'A'
			}
			sc.appendWordRune(r, i)
			return
		}
		sc.flush()
		return
	}
	folded := model.FoldASCII(string(r))
	if folded == "" {
		if sc.inTok {
			sc.tokEnd = i + 1
		}
		return
	}
	sc.feedFolded(folded, i)
}

func (sc *snippetScanner) feedFolded(folded string, runeIdx int) {
	for _, fr := range folded {
		if unicode.IsLetter(fr) || unicode.IsNumber(fr) {
			sc.appendWordRune(fr, runeIdx)
			continue
		}
		sc.flush()
		if sc.done {
			return
		}
	}
}

func findBestSnippetSpan(runes []rune, spec snippetSpec, width int) (bestStart, bestEnd int, found, phraseHit bool, distinct int) {
	sc := newSnippetScanner(spec, width)
	for i, r := range runes {
		sc.feedRune(r, i)
		if sc.done {
			break
		}
	}
	if !sc.done {
		sc.flush()
	}
	if sc.found {
		return sc.bestStart, sc.bestEnd, true, sc.phraseHit, sc.distinct
	}
	if sc.win.bestDistinct > 0 {
		return sc.win.bestStart, sc.win.bestEnd, true, false, sc.win.bestDistinct
	}
	return 0, 0, false, false, 0
}

func alignSnippetWindow(runes []rune, bestStart, bestEnd, width int) string {
	n := len(runes)
	span := bestEnd - bestStart
	rStart := bestStart
	if span < width {
		lead := min(width/3, (width-span)/2)
		rStart = bestStart - lead
	}
	rStart = max(0, min(rStart, n-width))
	rEnd := min(rStart+width, n)
	for rStart < bestStart && rStart < rEnd && unicode.Is(unicode.Mn, runes[rStart]) {
		rStart++
	}
	if rEnd < n && unicode.Is(unicode.Mn, runes[rEnd]) {
		cut := rEnd
		for cut > rStart && unicode.Is(unicode.Mn, runes[cut-1]) {
			cut--
		}
		if cut > rStart {
			cut--
		}
		if cut > rStart && cut >= bestEnd {
			rEnd = cut
		}
	}
	return string(runes[rStart:rEnd])
}

func foldedByteToRuneIndex(runes []rune, targetByte int) int {
	acc := 0
	for i, r := range runes {
		step := 1
		if r >= 128 {
			step = len(model.FoldASCII(string(r)))
		}
		if targetByte < acc+step {
			return i
		}
		acc += step
	}
	return len(runes)
}

func truncateRunes(s string, maxLen int) string {
	r := []rune(s)
	if len(r) <= maxLen {
		return s
	}
	return strings.TrimSpace(string(r[:maxLen])) + "..."
}

type secScore struct {
	hits  int
	title int
	idx   int
	id    string
	bytes int
}

func scanNoteSections(rec model.Record, clauses []index.QueryClause) (anchor string, secBytes int, extra []string) {
	if len(rec.Headings) == 0 {
		return "", 0, nil
	}
	foldedBody := model.FoldASCII(rec.Text)
	starts := computeHeadingOffsets(rec.Headings, foldedBody)
	tasksBySec := make(map[string][]string)
	for _, tk := range rec.Tasks {
		if tk.Text != "" {
			tasksBySec[tk.Section] = append(tasksBySec[tk.Section], tk.Text)
		}
	}
	var scored []secScore
	for i, h := range rec.Headings {
		if h.Level < 2 {
			continue
		}
		if s, ok := scoreOneSection(rec, starts, i, h, foldedBody, tasksBySec[h.ID], clauses); ok {
			scored = append(scored, s)
		}
	}
	if len(scored) == 0 {
		return "", 0, nil
	}
	slices.SortFunc(scored, func(a, b secScore) int {
		return cmp.Or(cmp.Compare(b.hits, a.hits), cmp.Compare(b.title, a.title), cmp.Compare(a.idx, b.idx))
	})
	return scored[0].id, scored[0].bytes, extraSectionAnchors(scored)
}

func scoreOneSection(rec model.Record, starts []int, idx int, h model.Heading, foldedBody string, secTasks []string, clauses []index.QueryClause) (secScore, bool) {
	leaf, sb := sectionSliceBytes(rec.Headings, starts, idx, h.Level, foldedBody, rec.Text, h.Title)
	comb := makeTokenizedField(h.Title+" "+leaf+" "+strings.Join(secTasks, " "), 1)
	tField := makeTokenizedField(h.Title, 1)
	hits, titleHits := 0, 0
	for _, c := range clauses {
		toks := tokenizeFolded(c.Text)
		if comb.matches(c, toks) {
			hits++
		}
		if tField.matches(c, toks) {
			titleHits++
		}
	}
	if hits == 0 {
		return secScore{}, false
	}
	return secScore{hits: hits, title: titleHits, idx: idx, id: h.ID, bytes: sb}, true
}

func extraSectionAnchors(scored []secScore) []string {
	seen := map[string]bool{scored[0].id: true}
	var extra []string
	for _, s := range scored[1:] {
		if s.id == "" || seen[s.id] {
			continue
		}
		seen[s.id] = true
		extra = append(extra, s.id)
		if len(extra) == 2 {
			break
		}
	}
	return extra
}

func computeHeadingOffsets(headings []model.Heading, foldedBody string) []int {
	starts := make([]int, len(headings))
	cur := 0
	for i, h := range headings {
		fh := model.FoldASCII(h.Title)
		if foldedBody != "" && fh != "" {
			if ix := strings.Index(foldedBody[cur:], fh); ix >= 0 {
				starts[i] = cur + ix
				cur += ix + len(fh)
				continue
			}
		}
		starts[i] = -1
	}
	return starts
}

func sectionSliceBytes(headings []model.Heading, starts []int, idx, lvl int, foldedBody, bodyTxt, title string) (leaf string, totalBytes int) {
	start := starts[idx]
	if start < 0 || bodyTxt == "" || start >= len(foldedBody) {
		return "", len(title)
	}
	nextStart := len(foldedBody)
	for j := idx + 1; j < len(headings); j++ {
		if starts[j] >= start {
			nextStart = starts[j]
			break
		}
	}
	endSec := len(foldedBody)
	for j := idx + 1; j < len(headings); j++ {
		if headings[j].Level <= lvl && starts[j] >= start {
			endSec = starts[j]
			break
		}
	}
	return foldedBody[start:nextStart], endSec - start
}
