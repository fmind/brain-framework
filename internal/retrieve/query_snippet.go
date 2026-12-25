package retrieve

import (
	"slices"
	"sort"
	"strings"

	"github.com/fmind/brain-framework/v41/internal/fsx"
	"github.com/fmind/brain-framework/v41/internal/index"
	"github.com/fmind/brain-framework/v41/internal/markdown"
	"github.com/fmind/brain-framework/v41/internal/model"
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
	terms, phrase := queryTermsAndPhrase(clauses)
	needles := termsWithPhrase(terms, phrase)
	if h.Record.Kind == "note" && h.Anchor != "" && markdown.IsAllowedNotePath(h.Record.Ref) {
		sliceText := extractPlainSectionText(h.Record, h.Anchor)
		if sliceText == "" && h.SectionBytes > 0 {
			sliceText = readSectionMarkdown(store, h.Record.Ref, h.SectionStart, h.SectionBytes)
		}
		if sliceText != "" {
			snip := centerSnippet(sliceText, needles, width)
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
	terms, phrase := queryTermsAndPhrase(clauses)
	needles := termsWithPhrase(terms, phrase)
	if len(terms) > 0 {
		for _, tk := range rec.Tasks {
			if tk.Text != "" && containsAnyFolded(tk.Text, terms) {
				return centerSnippet(tk.Text, needles, width)
			}
		}
		if rec.Text != "" && containsAnyFolded(rec.Text, terms) {
			return centerSnippet(rec.Text, needles, width)
		}
	}
	return centerSnippet(fallbackContextText(rec), terms, width)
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

func containsAnyFolded(s string, terms []string) bool {
	fs := model.FoldASCII(s)
	return slices.ContainsFunc(terms, func(t string) bool { return strings.Contains(fs, t) })
}

func termsWithPhrase(terms []string, phrase string) []string {
	if phrase == "" {
		return terms
	}
	return append([]string{phrase}, terms...)
}

func queryTermsAndPhrase(clauses []index.QueryClause) (terms []string, phrase string) {
	var all []string
	var long []string
	seen := map[string]bool{}
	for _, c := range clauses {
		for _, tok := range tokenizeFolded(c.Text) {
			if seen[tok] {
				continue
			}
			seen[tok] = true
			all = append(all, tok)
			if len([]rune(tok)) >= 2 {
				long = append(long, tok)
			}
		}
	}
	terms = long
	if len(terms) == 0 {
		terms = all
	}
	if len(terms) >= 2 {
		phrase = strings.Join(terms, " ")
	}
	return terms, phrase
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

func centerSnippet(body string, needles []string, width int) string {
	flat := strings.Join(strings.Fields(stripHeadingAttrSuffixes(body)), " ")
	if flat == "" {
		return ""
	}
	runes := []rune(flat)
	if len(runes) <= width {
		return flat
	}
	folded := model.FoldASCII(flat)
	bestByte := -1
	for _, n := range needles {
		if n == "" {
			continue
		}
		if idx := strings.Index(folded, n); idx >= 0 {
			if strings.Contains(n, " ") {
				bestByte = idx
				break
			}
			if bestByte < 0 || idx < bestByte {
				bestByte = idx
			}
		}
	}
	if bestByte < 0 {
		return truncateRunes(flat, width)
	}
	bestRune := foldedByteToRuneIndex(runes, bestByte)
	rStart := 0
	if bestRune > width/3 {
		rStart = min(bestRune-width/3, len(runes)-width)
	}
	rEnd := min(rStart+width, len(runes))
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
	sort.Slice(scored, func(i, j int) bool {
		if scored[i].hits != scored[j].hits {
			return scored[i].hits > scored[j].hits
		}
		if scored[i].title != scored[j].title {
			return scored[i].title > scored[j].title
		}
		return scored[i].idx < scored[j].idx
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
