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

	"github.com/fmind/brain-framework/v43/internal/fsx"
	"github.com/fmind/brain-framework/v43/internal/model"
)

const (
	maxNoteDepth     = 64
	maxTaskTextBytes = 512
)

var (
	conflictMarkerRe = regexp.MustCompile(`^(?:<{7} |={7}$|>{7} )`)
	badAnchorAttrRe  = regexp.MustCompile(`\{#[A-Za-z0-9_-]+\?`)
	mdEngine         = goldmark.New(
		goldmark.WithParser(newGuardedMarkdownParser()),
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
	RawFM     string         // original frontmatter block including delimiters
	FrontMatt map[string]any //allow:dynamic-map stores arbitrary parsed YAML frontmatter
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
	}
	if err := w.walk(doc); err != nil {
		return nil, err
	}
	finalizeSections(w.sections, src)
	return w.sections, nil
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
