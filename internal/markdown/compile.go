package markdown

import (
	"bytes"
	"fmt"
	"os"
	"path"
	"regexp"
	"slices"
	"strings"

	"github.com/yuin/goldmark"
	"github.com/yuin/goldmark/ast"
	"github.com/yuin/goldmark/extension"
	extast "github.com/yuin/goldmark/extension/ast"
	"github.com/yuin/goldmark/text"

	"github.com/fmind/brain-framework/v41/internal/fsx"
	"github.com/fmind/brain-framework/v41/internal/model"
)

const (
	maxNoteDepth     = 64
	maxTaskTextBytes = 512
)

var (
	conflictMarkerRe = regexp.MustCompile(`^(?:<{7} |={7}$|>{7} )`)
	badAnchorAttrRe  = regexp.MustCompile(`\{#[A-Za-z0-9_-]+\?`)
	mdEngine         = goldmark.New(
		goldmark.WithExtensions(
			extension.Table,
			extension.Strikethrough,
			extension.TaskList,
			extension.Footnote,
		),
	)
)

// SectionSpan maps a heading to its exact byte and line spans in the Markdown body.
type SectionSpan struct {
	ID        string
	Title     string
	Level     int
	StartByte int
	EndByte   int // subtree end (next heading <= level or EOF)
	LeafEnd   int // leaf end (next heading of any level or EOF)
	StartLine int // 0-indexed inside body
	EndLine   int // exclusive
	Lines     int
	Bytes     int
	Meta      map[string]string
}

// CompiledNote holds the compiled typed record plus rich AST metadata for build/check/read.
type CompiledNote struct {
	Record    model.Record
	RawBody   string
	RawFM     string // original frontmatter block including delimiters
	FrontMatt map[string]any
	Sections  []SectionSpan
	Citations [][2]string
	AnchorIDs map[string]bool
	SHA256    string
}

// NoteRole classifies an authored note path ("flat", "bundle", or "").
func NoteRole(rel string) string {
	if !IsAllowedNotePath(rel) || !strings.HasSuffix(rel, ".md") {
		return ""
	}
	parts := strings.Split(rel, "/")
	if len(parts) >= 3 && parts[len(parts)-1] == "index.md" {
		return "bundle"
	}
	return "flat"
}

// AuthoredNotes discovers all flat and bundle authored Markdown notes under concepts/, projects/, and actions/.
func AuthoredNotes(store *fsx.Store) ([]string, error) {
	var notes []string
	count := 0
	for _, dir := range model.DefaultNoteDirs {
		if err := scanNoteDir(store, dir, 0, false, &notes, &count); err != nil {
			return nil, err
		}
	}
	slices.Sort(notes)
	return notes, nil
}

func scanNoteDir(store *fsx.Store, rel string, depth int, insideBundle bool, notes *[]string, count *int) error {
	if depth > maxNoteDepth {
		return model.NewRuntimeError("note_depth", "note directory exceeds depth limit 64: "+rel, nil)
	}
	entries, err := readDirEntries(store, rel)
	if err != nil {
		return err
	}
	if entries == nil {
		return nil
	}
	hasIndex, flatSlugs, err := classifyNoteEntries(entries, depth, insideBundle, count)
	if err != nil {
		return err
	}
	if hasIndex && !insideBundle {
		return appendBundleIndex(store, rel, notes)
	}
	for _, e := range entries {
		if err := visitNoteEntry(store, rel, e, depth, insideBundle, flatSlugs, notes, count); err != nil {
			return err
		}
	}
	return nil
}

func readDirEntries(store *fsx.Store, rel string) ([]os.DirEntry, error) {
	entries, err := fsx.ReadDirNoFollow(store.Root(), rel, false)
	if err != nil {
		if fsx.IsNotExist(err) {
			return nil, nil
		}
		return nil, err
	}
	return entries, nil
}

func classifyNoteEntries(entries []os.DirEntry, depth int, insideBundle bool, count *int) (hasIndex bool, flatSlugs map[string]bool, err error) {
	flatSlugs = map[string]bool{}
	for _, e := range entries {
		name := e.Name()
		if strings.HasPrefix(name, ".") {
			continue
		}
		*count++
		if *count > model.MaxFiles {
			return false, nil, model.NewRuntimeError("too_many_files", "note scan exceeds 100,000 entries", nil)
		}
		if name == "index.md" && depth >= 1 && !insideBundle {
			hasIndex = true
		}
		if strings.HasSuffix(name, ".md") && e.Type().IsRegular() {
			flatSlugs[strings.TrimSuffix(name, ".md")] = true
		}
	}
	return hasIndex, flatSlugs, nil
}

func appendBundleIndex(store *fsx.Store, rel string, notes *[]string) error {
	info, err := store.Root().Lstat(rel + "/index.md")
	if err != nil {
		if fsx.IsNotExist(err) {
			return nil
		}
		return err
	}
	if info.Mode()&os.ModeSymlink != 0 {
		return fmt.Errorf("%w: %s/index.md", fsx.ErrSymlink, rel)
	}
	if info.Mode().IsRegular() {
		*notes = append(*notes, rel+"/index.md")
	}
	return nil
}

func visitNoteEntry(store *fsx.Store, dir string, e os.DirEntry, depth int, insideBundle bool, flatSlugs map[string]bool, notes *[]string, count *int) error {
	name := e.Name()
	if strings.HasPrefix(name, ".") {
		return nil
	}
	child := dir + "/" + name
	info, err := store.Root().Lstat(child)
	if err != nil {
		return err
	}
	if info.Mode()&os.ModeSymlink != 0 {
		return fmt.Errorf("%w: %s", fsx.ErrSymlink, child)
	}
	if info.IsDir() {
		if strings.HasPrefix(dir, "actions") && depth >= 1 && (strings.EqualFold(name, "inputs") || strings.EqualFold(name, "outputs")) {
			return nil
		}
		if flatSlugs[name] {
			if _, idxErr := store.Root().Lstat(child + "/index.md"); idxErr == nil {
				return model.NewRuntimeError("note_collision", fmt.Sprintf("collision between %s.md and %s/index.md", child, child), nil)
			}
		}
		return scanNoteDir(store, child, depth+1, insideBundle, notes, count)
	}
	if !info.Mode().IsRegular() || !strings.HasSuffix(name, ".md") || insideBundle {
		return nil
	}
	*notes = append(*notes, child)
	return nil
}

// CompileNote parses a Markdown note using the unified goldmark AST, returning the
// canonical typed record and exact section byte spans.
func CompileNote(ref string, raw []byte, siblingRoots map[string]string, collectCitations bool) (*CompiledNote, error) {
	fm, rawFM, body, err := SplitFrontmatter(raw, ref, true)
	if err != nil {
		return nil, err
	}
	rec, links, err := normalizeFrontmatter(ref, fm, siblingRoots)
	if err != nil {
		return nil, err
	}
	bodyBytes := []byte(body)
	doc := mdEngine.Parser().Parse(text.NewReader(bodyBytes))

	walker := &astWalker{
		ref:              ref,
		src:              bodyBytes,
		lineOffsets:      computeLineOffsets(bodyBytes),
		siblingRoots:     siblingRoots,
		collectCitations: collectCitations,
		anchors:          map[string]bool{},
		usedIDs:          map[string]int{},
	}
	if err := walker.walk(doc); err != nil {
		return nil, err
	}
	finalizeSections(walker.sections, bodyBytes)

	if rec.Title == "" {
		if walker.firstH1 != "" {
			rec.Title = walker.firstH1
		} else {
			rec.Title = stemTitle(ref)
		}
	}
	sha := model.DigestHex(raw)
	rec.SHA256 = sha
	rec.Text = strings.TrimSpace(walker.plainText.String())
	rec.Headings = walker.headings
	allLinks := make([]model.Link, 0, len(links)+len(walker.links))
	allLinks = append(allLinks, links...)
	allLinks = append(allLinks, walker.links...)
	if len(allLinks) > 0 {
		rec.Links = dedupeLinks(allLinks)
	}
	rec.Tasks = walker.tasks
	return &CompiledNote{
		Record:    rec,
		RawBody:   body,
		RawFM:     rawFM,
		FrontMatt: fm,
		Sections:  walker.sections,
		Citations: walker.citations,
		AnchorIDs: walker.anchors,
		SHA256:    sha,
	}, nil
}

// ParseMarkdownSections parses headings and exact byte spans from arbitrary Markdown text.
// Relative link validation is skipped so ../ links never truncate heading extraction.
func ParseMarkdownSections(body string) []SectionSpan {
	secs, _ := extractMarkdownSections(body)
	return secs
}

// ParseMarkdownSectionsStrict parses headings and exact byte spans from Markdown text,
// skipping link validation while failing closed on malformed heading attributes.
func ParseMarkdownSectionsStrict(body string) ([]SectionSpan, error) {
	return extractMarkdownSections(body)
}

func extractMarkdownSections(body string) ([]SectionSpan, error) {
	src := []byte(body)
	doc := mdEngine.Parser().Parse(text.NewReader(src))
	w := &astWalker{
		src:         src,
		lineOffsets: computeLineOffsets(src),
		skipLinks:   true,
		anchors:     map[string]bool{},
		usedIDs:     map[string]int{},
	}
	if err := w.walk(doc); err != nil {
		return nil, err
	}
	finalizeSections(w.sections, src)
	return w.sections, nil
}

type astWalker struct {
	ref              string
	src              []byte
	lineOffsets      []int
	siblingRoots     map[string]string
	skipLinks        bool
	collectCitations bool
	citeBuf          strings.Builder
	firstH1          string
	curSection       string
	blockquoteDepth  int
	headingCursor    int
	headings         []model.Heading
	sections         []SectionSpan
	links            []model.Link
	tasks            []model.Task
	citations        [][2]string
	anchors          map[string]bool
	usedIDs          map[string]int
	footnoteSections map[int]string
	curFootnoteSec   string
	inFootnote       bool
	plainText        strings.Builder
}

func (w *astWalker) flushCitations() {
	if !w.collectCitations || w.citeBuf.Len() == 0 {
		w.citeBuf.Reset()
		return
	}
	w.citations = append(w.citations, ScanCitations(w.citeBuf.String())...)
	w.citeBuf.Reset()
}

func (w *astWalker) walk(doc ast.Node) error {
	w.footnoteSections = make(map[int]string)
	err := ast.Walk(doc, func(n ast.Node, entering bool) (ast.WalkStatus, error) {
		return w.visitNode(n, entering)
	})
	w.flushCitations()
	return err
}

func (w *astWalker) visitNode(n ast.Node, entering bool) (ast.WalkStatus, error) {
	switch node := n.(type) {
	case *ast.Blockquote:
		w.stepBlockquote(entering)
	case *ast.Heading:
		w.flushCitations()
		return w.visitHeading(node, entering)
	case *ast.Link:
		return w.visitLink(node, entering)
	case *ast.AutoLink:
		return w.visitAutoLink(node, entering)
	case *extast.FootnoteLink:
		w.recordFootnoteLink(node, entering)
	case *extast.Footnote:
		w.stepFootnote(node, entering)
	case *extast.TableCell:
		if !entering {
			w.flushCitations()
			w.plainText.WriteByte(' ')
		}
	case *extast.TableRow, *extast.TableHeader:
		if !entering {
			w.flushCitations()
			w.plainText.WriteByte('\n')
		}
	case *ast.ListItem:
		if entering && w.blockquoteDepth == 0 {
			w.handleTaskItem(node)
		} else if !entering {
			w.flushCitations()
		}
	case *ast.Text:
		w.visitText(node, entering)
	case *ast.CodeSpan:
		if entering {
			w.flushCitations()
		}
		return w.visitCodeSpan(node, entering)
	case *ast.FencedCodeBlock, *ast.CodeBlock:
		w.flushCitations()
		return w.visitCodeBlock(node, entering)
	case *ast.Paragraph:
		if !entering {
			w.flushCitations()
		}
		return w.visitParagraph(node, entering)
	case *ast.TextBlock:
		if !entering {
			w.flushCitations()
			w.plainText.WriteByte('\n')
		}
	}
	return ast.WalkContinue, nil
}

func (w *astWalker) stepBlockquote(entering bool) {
	if entering {
		w.blockquoteDepth++
	} else {
		w.blockquoteDepth--
	}
}

func (w *astWalker) visitHeading(node *ast.Heading, entering bool) (ast.WalkStatus, error) {
	if !entering {
		return ast.WalkContinue, nil
	}
	if err := w.handleHeading(node); err != nil {
		return ast.WalkStop, err
	}
	return ast.WalkSkipChildren, nil
}

func (w *astWalker) visitLink(node *ast.Link, entering bool) (ast.WalkStatus, error) {
	if entering {
		w.flushCitations()
		if !w.skipLinks {
			if err := w.handleLink(node); err != nil {
				return ast.WalkStop, err
			}
		}
	}
	return ast.WalkContinue, nil
}

func (w *astWalker) visitAutoLink(node *ast.AutoLink, entering bool) (ast.WalkStatus, error) {
	if entering {
		w.flushCitations()
		if !w.skipLinks {
			if err := w.handleAutoLink(node); err != nil {
				return ast.WalkStop, err
			}
		}
	}
	return ast.WalkContinue, nil
}

func (w *astWalker) recordFootnoteLink(node *extast.FootnoteLink, entering bool) {
	if !entering {
		return
	}
	if _, seen := w.footnoteSections[node.Index]; !seen && w.curSection != "" {
		w.footnoteSections[node.Index] = w.curSection
	}
}

func (w *astWalker) stepFootnote(node *extast.Footnote, entering bool) {
	if entering {
		w.inFootnote = true
		w.curFootnoteSec = w.footnoteSections[node.Index]
		return
	}
	w.inFootnote = false
	w.curFootnoteSec = ""
}

func (w *astWalker) visitText(node *ast.Text, entering bool) {
	if !entering {
		return
	}
	seg := node.Segment.Value(w.src)
	w.plainText.Write(seg)
	if w.collectCitations {
		w.citeBuf.Write(seg)
	}
	if node.SoftLineBreak() || node.HardLineBreak() {
		w.plainText.WriteByte('\n')
		w.flushCitations()
	}
}

func (w *astWalker) visitCodeSpan(node *ast.CodeSpan, entering bool) (ast.WalkStatus, error) {
	if !entering {
		return ast.WalkContinue, nil
	}
	txt := string(collectNodeText(node, w.src))
	w.plainText.WriteString(txt)
	if w.collectCitations {
		if c, ok := ScanExactCitation(txt); ok {
			w.citations = append(w.citations, c)
		}
	}
	return ast.WalkSkipChildren, nil
}

func (w *astWalker) visitCodeBlock(node ast.Node, entering bool) (ast.WalkStatus, error) {
	if !entering {
		return ast.WalkContinue, nil
	}
	for i := range node.Lines().Len() {
		seg := node.Lines().At(i)
		w.plainText.Write(seg.Value(w.src))
	}
	w.plainText.WriteByte('\n')
	return ast.WalkSkipChildren, nil
}

func (w *astWalker) visitParagraph(node *ast.Paragraph, entering bool) (ast.WalkStatus, error) {
	if !entering {
		w.plainText.WriteByte('\n')
		return ast.WalkContinue, nil
	}
	if w.blockquoteDepth == 0 {
		if err := w.checkProseGuards(node); err != nil {
			return ast.WalkStop, err
		}
	}
	return ast.WalkContinue, nil
}

func (w *astWalker) checkProseGuards(p *ast.Paragraph) error {
	raw := string(collectRawBlockText(p, w.src))
	for line := range strings.SplitSeq(raw, "\n") {
		if conflictMarkerRe.MatchString(line) {
			return model.NewRuntimeError("merge_conflict", w.ref+": Git merge conflict marker detected", nil)
		}
	}
	for c := p.FirstChild(); c != nil; c = c.NextSibling() {
		if t, ok := c.(*ast.Text); ok {
			if badAnchorAttrRe.Match(t.Segment.Value(w.src)) {
				return model.NewRuntimeError("invalid_attr", w.ref+": malformed {#id?k=v} attribute; use spaces", nil)
			}
		}
	}
	return nil
}

func (w *astWalker) handleHeading(h *ast.Heading) error {
	rawTitle := strings.TrimSpace(extractInlinePlain(h, w.src))
	if endsWithTextNode(h) {
		cleanTitle, attrs, found, err := SplitTrailingAttrs(rawTitle)
		if err != nil {
			return model.NewRuntimeError("invalid_attr", w.ref+": "+err.Error(), err)
		}
		if found {
			return w.finishHeading(h, cleanTitle, attrs)
		}
	}
	return w.finishHeading(h, rawTitle, ParsedAttrs{})
}

func (w *astWalker) finishHeading(h *ast.Heading, rawTitle string, attrs ParsedAttrs) error {
	if !w.skipLinks {
		walkErr := ast.Walk(h, func(n ast.Node, entering bool) (ast.WalkStatus, error) {
			if !entering {
				return ast.WalkContinue, nil
			}
			switch node := n.(type) {
			case *ast.Link:
				if err := w.handleLink(node); err != nil {
					return ast.WalkStop, err
				}
			case *ast.AutoLink:
				if err := w.handleAutoLink(node); err != nil {
					return ast.WalkStop, err
				}
			}
			return ast.WalkContinue, nil
		})
		if walkErr != nil {
			return walkErr
		}
	}
	w.plainText.WriteString(rawTitle)
	w.plainText.WriteByte('\n')

	if h.Level == 1 && w.firstH1 == "" && w.blockquoteDepth == 0 {
		w.firstH1 = rawTitle
	}
	if w.blockquoteDepth > 0 {
		return nil
	}
	id, err := w.resolveHeadingID(attrs.ID, rawTitle)
	if err != nil {
		return err
	}
	startByte := headingStartByte(h, w.src, &w.headingCursor)
	startLine := byteToLine(w.lineOffsets, startByte)
	w.headings = append(w.headings, model.Heading{
		ID:    id,
		Title: rawTitle,
		Level: h.Level,
		Meta:  attrs.Meta,
	})
	w.sections = append(w.sections, SectionSpan{
		ID:        id,
		Title:     rawTitle,
		Level:     h.Level,
		StartByte: startByte,
		StartLine: startLine,
		Meta:      attrs.Meta,
	})
	w.curSection = id
	return nil
}

func (w *astWalker) resolveHeadingID(explicit, title string) (string, error) {
	if explicit != "" {
		if strings.HasSuffix(explicit, ".md") || model.HasInvisible(explicit) {
			return "", model.NewRuntimeError("invalid_anchor", fmt.Sprintf("%s: invalid anchor id %q", w.ref, explicit), nil)
		}
		if w.anchors[explicit] {
			return "", model.NewRuntimeError("duplicate_anchor", fmt.Sprintf("%s: duplicate anchor id %q", w.ref, explicit), nil)
		}
		w.anchors[explicit] = true
		return explicit, nil
	}
	base := model.Slugify(title)
	cand := base
	n := 1
	for w.anchors[cand] {
		cand = fmt.Sprintf("%s_%d", base, n)
		n++
	}
	w.anchors[cand] = true
	return cand, nil
}

func (w *astWalker) activeSection() string {
	if w.inFootnote && w.curFootnoteSec != "" {
		return w.curFootnoteSec
	}
	return w.curSection
}

func (w *astWalker) handleAutoLink(al *ast.AutoLink) error {
	dest := string(al.URL(w.src))
	if dest == "" {
		return nil
	}
	cleaned, err := ValidateURL(dest, "url")
	if err != nil {
		return model.NewRuntimeError("invalid_link", w.ref+": "+err.Error(), err)
	}
	w.links = append(w.links, model.Link{
		To:      cleaned,
		Kind:    "url",
		Section: w.activeSection(),
		Meta:    map[string]string{"rel": "related-to"},
	})
	return nil
}

func (w *astWalker) handleLink(lk *ast.Link) error {
	if next, ok := lk.NextSibling().(*ast.Text); ok {
		txt := string(next.Segment.Value(w.src))
		if strings.HasPrefix(txt, "{") && strings.Contains(txt, "}") {
			end := strings.IndexByte(txt, '}')
			if looksLikeAttrBlock(strings.TrimSpace(txt[1:end])) {
				return model.NewRuntimeError("invalid_link", w.ref+": inline link attributes {rel=...} are forbidden; use frontmatter links:", nil)
			}
		}
	}
	dest := string(lk.Destination)
	if dest == "" {
		return nil
	}
	pl, err := ParseLink(dest, ParseLinkOptions{
		BasePath:     w.ref,
		RelativeBase: true,
		SiblingRoots: w.siblingRoots,
	})
	if err != nil {
		return model.NewRuntimeError("invalid_link", w.ref+": "+err.Error(), err)
	}
	to := pl.To
	if pl.Kind == "brain" && pl.Host != "" {
		to = pl.Host + "/" + pl.To
	}
	var meta map[string]string
	if pl.Kind != "record" {
		meta = map[string]string{"rel": "related-to"}
	}
	w.links = append(w.links, model.Link{
		To:      to,
		Kind:    pl.Kind,
		Anchor:  pl.Anchor,
		Section: w.activeSection(),
		Meta:    meta,
	})
	return nil
}

func (w *astWalker) handleTaskItem(li *ast.ListItem) {
	first := li.FirstChild()
	if first == nil {
		return
	}
	var cb *extast.TaskCheckBox
	if firstChild := first.FirstChild(); firstChild != nil {
		if tcb, ok := firstChild.(*extast.TaskCheckBox); ok {
			cb = tcb
		}
	}
	if cb == nil {
		return
	}
	raw := strings.TrimSpace(extractInlinePlain(first, w.src))
	var attrs ParsedAttrs
	if endsWithTextNode(first) {
		clean, parsed, found, err := SplitTrailingAttrs(raw)
		if err == nil && found {
			raw = clean
			attrs = parsed
		}
	}
	if len(raw) > maxTaskTextBytes {
		raw = truncateWord(raw, maxTaskTextBytes)
	}
	if raw == "" {
		return
	}
	w.tasks = append(w.tasks, model.Task{
		Text:    raw,
		Done:    cb.IsChecked,
		Section: w.curSection,
		Meta:    attrs.Meta,
	})
}

func endsWithTextNode(n ast.Node) bool {
	last := n.LastChild()
	if last == nil {
		return false
	}
	_, ok := last.(*ast.Text)
	return ok
}

func dedupeLinks(links []model.Link) []model.Link {
	seen := make(map[string]bool, len(links))
	out := make([]model.Link, 0, len(links))
	for _, lm := range links {
		key, err := model.EncodeJSON(lm)
		if err != nil {
			continue
		}
		ks := string(key)
		if seen[ks] {
			continue
		}
		seen[ks] = true
		out = append(out, lm)
	}
	return out
}

func computeLineOffsets(src []byte) []int {
	offs := []int{0}
	for i, b := range src {
		if b == '\n' {
			offs = append(offs, i+1)
		}
	}
	return offs
}

func byteToLine(lineOffsets []int, pos int) int {
	idx, exact := slices.BinarySearch(lineOffsets, pos)
	if exact {
		return idx
	}
	return max(idx-1, 0)
}

func headingStartByte(h *ast.Heading, src []byte, cursor *int) int {
	if h.Lines().Len() > 0 {
		start := h.Lines().At(0).Start
		for start > 0 && src[start-1] != '\n' {
			start--
		}
		if end := bytes.IndexByte(src[start:], '\n'); end >= 0 {
			*cursor = start + end + 1
		} else {
			*cursor = len(src)
		}
		return start
	}
	// Empty ATX heading (e.g. "## "): advance from previous heading cursor.
	pos := *cursor
	prefix := bytes.Repeat([]byte{'#'}, h.Level)
	for pos < len(src) {
		nl := bytes.IndexByte(src[pos:], '\n')
		lineEnd := len(src)
		nextPos := len(src)
		if nl >= 0 {
			lineEnd = pos + nl
			nextPos = lineEnd + 1
		}
		trimmed := bytes.TrimLeft(src[pos:lineEnd], " \t")
		if bytes.HasPrefix(trimmed, prefix) {
			rest := trimmed[len(prefix):]
			if len(rest) == 0 || rest[0] == ' ' || rest[0] == '\t' {
				*cursor = nextPos
				return pos
			}
		}
		pos = nextPos
	}
	return *cursor
}

func finalizeSections(sections []SectionSpan, src []byte) {
	total := len(src)
	totalLines := bytes.Count(src, []byte{'\n'})
	if total > 0 && src[total-1] != '\n' {
		totalLines++
	}
	for i := range sections {
		if i+1 < len(sections) {
			sections[i].LeafEnd = sections[i+1].StartByte
		} else {
			sections[i].LeafEnd = total
		}
		endByte := total
		endLine := totalLines
		for j := i + 1; j < len(sections); j++ {
			if sections[j].Level <= sections[i].Level {
				endByte = sections[j].StartByte
				endLine = sections[j].StartLine
				break
			}
		}
		sections[i].EndByte = endByte
		sections[i].EndLine = endLine
		sections[i].Bytes = max(0, endByte-sections[i].StartByte)
		sections[i].Lines = max(0, endLine-sections[i].StartLine)
	}
}

func extractInlinePlain(n ast.Node, src []byte) string {
	var b strings.Builder
	_ = ast.Walk(n, func(c ast.Node, entering bool) (ast.WalkStatus, error) {
		if !entering {
			if _, isCell := c.(*extast.TableCell); isCell && c.NextSibling() != nil {
				b.WriteByte(' ')
			}
			return ast.WalkContinue, nil
		}
		switch node := c.(type) {
		case *ast.Text:
			b.Write(node.Segment.Value(src))
			if node.SoftLineBreak() || node.HardLineBreak() {
				b.WriteByte(' ')
			}
		case *ast.CodeSpan:
			b.Write(collectNodeText(node, src))
			return ast.WalkSkipChildren, nil
		case *ast.String:
			b.Write(node.Value)
		}
		return ast.WalkContinue, nil
	})
	return b.String()
}

func collectNodeText(n ast.Node, src []byte) []byte {
	var buf bytes.Buffer
	for c := n.FirstChild(); c != nil; c = c.NextSibling() {
		if t, ok := c.(*ast.Text); ok {
			buf.Write(t.Segment.Value(src))
		}
	}
	return buf.Bytes()
}

func collectRawBlockText(n ast.Node, src []byte) []byte {
	var buf bytes.Buffer
	for i := range n.Lines().Len() {
		seg := n.Lines().At(i)
		buf.Write(seg.Value(src))
	}
	return buf.Bytes()
}

func firstH1Title(body string) string {
	src := []byte(body)
	doc := mdEngine.Parser().Parse(text.NewReader(src))
	title := ""
	_ = ast.Walk(doc, func(n ast.Node, entering bool) (ast.WalkStatus, error) {
		if !entering {
			return ast.WalkContinue, nil
		}
		if _, ok := n.(*ast.Blockquote); ok {
			return ast.WalkSkipChildren, nil
		}
		if h, ok := n.(*ast.Heading); ok && h.Level == 1 {
			raw := strings.TrimSpace(extractInlinePlain(h, src))
			clean, _, found, err := SplitTrailingAttrs(raw)
			if err == nil && found {
				raw = clean
			}
			title = raw
			return ast.WalkStop, nil
		}
		return ast.WalkContinue, nil
	})
	return title
}

func stemTitle(ref string) string {
	base := path.Base(ref)
	if base == "index.md" {
		base = path.Base(path.Dir(ref))
	} else {
		base = strings.TrimSuffix(base, ".md")
	}
	return strings.ReplaceAll(base, "-", " ")
}

func truncateWord(s string, maxBytes int) string {
	if len(s) <= maxBytes {
		return s
	}
	cut := model.TrimIncompleteUTF8([]byte(s[:maxBytes]))
	if sp := bytes.LastIndexByte(cut, ' '); sp > maxBytes/2 {
		cut = cut[:sp]
	}
	return strings.TrimSpace(string(cut))
}
