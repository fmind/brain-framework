package markdown

import (
	"fmt"
	"strings"

	"github.com/yuin/goldmark/ast"
	extast "github.com/yuin/goldmark/extension/ast"

	"github.com/fmind/brain-framework/v41/internal/model"
)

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
