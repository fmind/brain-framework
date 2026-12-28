package markdown

import (
	"bytes"
	"fmt"
	"maps"
	"strings"
	"unicode/utf8"

	"github.com/fmind/brain-framework/v44/internal/config"
	"github.com/fmind/brain-framework/v44/internal/model"
)

var reservedFrontmatter = map[string]bool{
	"id": true, "ref": true, "source": true, "kind": true,
	"text": true, "headings": true, "tasks": true, "sha256": true, "ingested_at": true,
}

// SplitFrontmatter strips UTF-8 BOM, normalizes line endings, and splits optional YAML 1.2 frontmatter.
func SplitFrontmatter(raw []byte, label string, parseYAML bool) (fm map[string]any, rawFM, body string, err error) { //allow:dynamic-map normalizes schema-less YAML frontmatter fields
	if int64(len(raw)) > model.MaxNote {
		return nil, "", "", model.NewRuntimeError("note_too_large", label+" exceeds 4 MiB limit", nil)
	}
	if !utf8.Valid(raw) {
		return nil, "", "", model.NewRuntimeError("invalid_utf8", label+": note must be valid UTF-8", nil)
	}
	raw = bytes.TrimPrefix(raw, []byte{0xEF, 0xBB, 0xBF})
	textStr := strings.ReplaceAll(strings.ReplaceAll(string(raw), "\r\n", "\n"), "\r", "\n")
	if textStr == "---" {
		return nil, "", "", model.NewRuntimeError("frontmatter_error", label+": unclosed YAML frontmatter", nil)
	}
	if !strings.HasPrefix(textStr, "---\n") {
		return map[string]any{}, "", textStr, nil //allow:dynamic-map normalizes schema-less YAML frontmatter fields
	}
	rest := textStr[4:]
	endIdx := -1
	pos := 0
	for pos <= len(rest) {
		nl := strings.IndexByte(rest[pos:], '\n')
		var line string
		var next int
		if nl < 0 {
			line = rest[pos:]
			next = len(rest) + 1
		} else {
			line = rest[pos : pos+nl]
			next = pos + nl + 1
		}
		if line == "---" {
			endIdx = pos
			body = ""
			if next <= len(rest) {
				body = rest[next:]
			}
			rawFM = textStr[:4+endIdx+3]
			if next <= len(rest) {
				rawFM = textStr[:4+next]
			}
			break
		}
		pos = next
	}
	if endIdx < 0 {
		return nil, "", "", model.NewRuntimeError("frontmatter_error", label+": unclosed YAML frontmatter", nil)
	}
	if !parseYAML {
		return map[string]any{}, rawFM, body, nil //allow:dynamic-map normalizes schema-less YAML frontmatter fields
	}
	fm, err = config.ParseYAML12ObjectStrict([]byte(rest[:endIdx]), label+" frontmatter")
	if err != nil {
		return nil, "", "", err
	}
	for k := range fm {
		if reservedFrontmatter[k] {
			return nil, "", "", model.NewRuntimeError("reserved_key", fmt.Sprintf("%s: frontmatter key %q is reserved and computed by bf build", label, k), nil)
		}
	}
	return fm, rawFM, body, nil
}

// CompileNoteMeta extracts frontmatter and title (first H1 or filename fallback)
// without parsing the full Markdown body AST.
func CompileNoteMeta(ref string, raw []byte, siblingRoots map[string]string) (model.Record, error) {
	fm, _, body, err := SplitFrontmatter(raw, ref, true)
	if err != nil {
		return model.Record{}, err
	}
	rec, _, err := normalizeFrontmatter(ref, fm, siblingRoots)
	if err != nil {
		return model.Record{}, err
	}
	if rec.Title == "" {
		if h1 := firstH1Title(body); h1 != "" {
			rec.Title = h1
		} else {
			rec.Title = stemTitle(ref)
		}
	}
	return rec, nil
}

func normalizeFrontmatter(ref string, fm map[string]any, siblingRoots map[string]string) (model.Record, []model.Link, error) { //allow:dynamic-map normalizes schema-less YAML frontmatter fields
	work := make(map[string]any, len(fm)) //allow:dynamic-map normalizes schema-less YAML frontmatter fields
	maps.Copy(work, fm)
	source, _, _ := strings.Cut(ref, "/")
	rec := model.Record{
		Ref:    ref,
		Source: source,
		Kind:   "note",
	}

	if err := normalizeFMDates(work, ref); err != nil {
		return model.Record{}, nil, err
	}
	if err := normalizeFMLists(work, ref); err != nil {
		return model.Record{}, nil, err
	}
	links, err := normalizeFMLinks(work, ref, siblingRoots)
	if err != nil {
		return model.Record{}, nil, err
	}
	if err := populateTypedRecord(&rec, work, ref); err != nil {
		return model.Record{}, nil, err
	}
	return rec, links, nil
}

func populateTypedRecord(rec *model.Record, work map[string]any, ref string) error { //allow:dynamic-map normalizes schema-less YAML frontmatter fields
	if err := takeFrontmatterStrings(rec, work, ref); err != nil {
		return err
	}
	return takeFrontmatterCollections(rec, work, ref)
}

func takeFrontmatterStrings(rec *model.Record, work map[string]any, ref string) error { //allow:dynamic-map normalizes schema-less YAML frontmatter fields
	for _, pair := range []struct {
		key string
		dst *string
	}{
		{"title", &rec.Title},
		{"description", &rec.Description},
		{"type", &rec.Type},
		{"status", &rec.Status},
		{"created", &rec.Created},
		{"updated", &rec.Updated},
		{"stale_after", &rec.StaleAfter},
		{"superseded_by", &rec.SupersededBy},
		{"url", &rec.URL},
		{"entity", &rec.Entity},
	} {
		if raw, ok := work[pair.key]; ok && raw != nil {
			s, isStr := raw.(string)
			if !isStr {
				return model.NewRuntimeError("invalid_frontmatter", fmt.Sprintf("%s: %s must be a string", ref, pair.key), nil)
			}
			*pair.dst = s
		}
		delete(work, pair.key)
	}
	return nil
}

func takeFrontmatterCollections(rec *model.Record, work map[string]any, ref string) error { //allow:dynamic-map normalizes schema-less YAML frontmatter fields
	if raw, ok := work["aliases"]; ok && raw != nil {
		aliases, err := strictStringList(raw, ref+": aliases must be a list of strings")
		if err != nil {
			return err
		}
		if len(aliases) > 0 {
			rec.Aliases = aliases
		}
	}
	delete(work, "aliases")
	if raw, ok := work["tags"]; ok && raw != nil {
		if tags := model.StringSlice(work, "tags"); len(tags) > 0 {
			rec.Tags = tags
		}
	}
	delete(work, "tags")
	if raw, ok := work["review_aliases"]; ok && raw != nil {
		b, ok := raw.(bool)
		if !ok {
			return model.NewRuntimeError("invalid_frontmatter", ref+": review_aliases must be a boolean", nil)
		}
		rec.ReviewAliases = b
	}
	delete(work, "review_aliases")
	if raw, ok := work["attributes"]; ok && raw != nil {
		attrs, ok := raw.(map[string]any) //allow:dynamic-map normalizes schema-less YAML frontmatter fields
		if !ok {
			return model.NewRuntimeError("invalid_frontmatter", ref+": attributes must be a mapping", nil)
		}
		if len(attrs) > 0 {
			rec.Attributes = attrs
		}
	}
	delete(work, "attributes")
	if len(work) > 0 {
		rec.Extra = work
	}
	return nil
}

func strictStringList(raw any, msg string) ([]string, error) {
	arr, ok := raw.([]any)
	if !ok {
		return nil, model.NewRuntimeError("invalid_frontmatter", msg, nil)
	}
	out := make([]string, 0, len(arr))
	for _, item := range arr {
		s, ok := item.(string)
		if !ok {
			return nil, model.NewRuntimeError("invalid_frontmatter", msg, nil)
		}
		out = append(out, s)
	}
	return out, nil
}

func normalizeFMDates(rec map[string]any, ref string) error { //allow:dynamic-map normalizes schema-less YAML frontmatter fields
	for _, key := range []string{"created", "updated"} {
		raw, ok := rec[key]
		if !ok || raw == nil {
			continue
		}
		s, ok := raw.(string)
		if !ok {
			return model.NewRuntimeError("invalid_date", fmt.Sprintf("%s: %s must be an ISO date/timestamp", ref, key), nil)
		}
		norm, err := model.NormalizeISODateOrTime(s, key)
		if err != nil {
			return err
		}
		rec[key] = norm
	}
	if raw, ok := rec["stale_after"]; ok && raw != nil {
		s, ok := raw.(string)
		if !ok {
			return model.NewRuntimeError("invalid_stale_after", ref+": stale_after must be a duration or ISO date", nil)
		}
		norm, err := model.ValidateStaleAfter(s, "stale_after")
		if err != nil {
			return err
		}
		rec["stale_after"] = norm
	}
	return nil
}

func normalizeFMLists(rec map[string]any, ref string) error { //allow:dynamic-map normalizes schema-less YAML frontmatter fields
	if raw, ok := rec["tags"]; ok {
		tags, err := NormalizeTags(raw)
		if err != nil {
			return err
		}
		if len(tags) > 0 {
			rec["tags"] = tags
		} else {
			delete(rec, "tags")
		}
	}
	if ent := model.StringField(rec, "entity"); strings.HasPrefix(ent, "bf://") {
		return model.NewRuntimeError("invalid_entity", ref+": legacy bf:// URI forbidden in entity", nil)
	}
	if raw, ok := rec["aliases"]; ok && raw != nil {
		for _, a := range model.StringSlice(rec, "aliases") {
			if strings.HasPrefix(a, "bf://") {
				return model.NewRuntimeError("invalid_alias", ref+": legacy bf:// URI forbidden in aliases", nil)
			}
		}
	}
	if rawURL, ok := rec["url"]; ok && rawURL != nil {
		s, ok := rawURL.(string)
		if !ok {
			return model.NewRuntimeError("invalid_url", ref+": url must be a string", nil)
		}
		clean, err := ValidateURL(s, "url")
		if err != nil {
			return err
		}
		rec["url"] = clean
	}
	return nil
}

func normalizeFMLinks(rec map[string]any, ref string, siblingRoots map[string]string) ([]model.Link, error) { //allow:dynamic-map normalizes schema-less YAML frontmatter fields
	opts := ParseLinkOptions{
		BasePath:               ref,
		RelativeBase:           false,
		AllowRootSlash:         true,
		AllowBrainRootUnprefix: true,
		SiblingRoots:           siblingRoots,
	}
	var out []model.Link
	if supLink, hasSup, err := normalizeSupersededBy(rec, ref, opts); err != nil {
		return nil, err
	} else if hasSup {
		out = append(out, supLink)
	}
	if raw, has := rec["links"]; has && raw != nil {
		rawLinks, ok := raw.([]any)
		if !ok {
			return nil, model.NewRuntimeError("invalid_links", ref+": links must be a list", nil)
		}
		for _, item := range rawLinks {
			lm, err := normalizeOneFMLink(item, ref, opts)
			if err != nil {
				return nil, err
			}
			out = append(out, lm)
		}
	}
	delete(rec, "links")
	return out, nil
}

func normalizeSupersededBy(rec map[string]any, ref string, opts ParseLinkOptions) (model.Link, bool, error) { //allow:dynamic-map normalizes schema-less YAML frontmatter fields
	sup := model.StringField(rec, "superseded_by")
	if sup == "" {
		return model.Link{}, false, nil
	}
	pl, err := ParseLink(sup, opts)
	if err != nil || (pl.Kind != "note" && pl.Kind != "brain") {
		return model.Link{}, false, model.NewRuntimeError("invalid_superseded_by", ref+": superseded_by must target a note", err)
	}
	if pl.Kind == "note" && pl.To == ref {
		return model.Link{}, false, model.NewRuntimeError("invalid_superseded_by", ref+": superseded_by cannot reference itself", nil)
	}
	norm := pl.To
	if pl.Kind == "brain" {
		norm = pl.Host + "/" + pl.To
	}
	if pl.Anchor != "" {
		norm += "#" + pl.Anchor
	}
	rec["superseded_by"] = norm
	return linkFromParsed(pl, "superseded-by", nil), true, nil
}

func normalizeOneFMLink(item any, ref string, opts ParseLinkOptions) (model.Link, error) {
	switch tv := item.(type) {
	case string:
		pl, err := ParseLink(tv, opts)
		if err != nil {
			return model.Link{}, model.NewRuntimeError("invalid_link", ref+": "+err.Error(), err)
		}
		return linkFromParsed(pl, "", nil), nil
	case map[string]any: //allow:dynamic-map normalizes schema-less YAML frontmatter fields
		to := model.StringField(tv, "to")
		if to == "" {
			return model.Link{}, model.NewRuntimeError("invalid_link", ref+": frontmatter link object missing 'to'", nil)
		}
		pl, err := ParseLink(to, opts)
		if err != nil {
			return model.Link{}, model.NewRuntimeError("invalid_link", ref+": "+err.Error(), err)
		}
		rel := model.StringField(tv, "rel")
		var meta map[string]string
		if rawMeta, ok := tv["meta"].(map[string]any); ok { //allow:dynamic-map normalizes schema-less YAML frontmatter fields
			meta = make(map[string]string, len(rawMeta))
			for k, v := range rawMeta {
				if s, ok := v.(string); ok {
					meta[k] = s
				}
			}
		}
		if rel != "" && meta["rel"] != "" && meta["rel"] != rel {
			return model.Link{}, model.NewRuntimeError("invalid_link", ref+": conflicting rel and meta.rel", nil)
		}
		return linkFromParsed(pl, rel, meta), nil
	default:
		return model.Link{}, model.NewRuntimeError("invalid_link", ref+": frontmatter link must be string or {to, rel?, meta?}", nil)
	}
}

func linkFromParsed(pl ParsedLink, rel string, meta map[string]string) model.Link {
	to := pl.To
	if pl.Kind == "brain" && pl.Host != "" {
		to = pl.Host + "/" + pl.To
	}
	lm := model.Link{To: to, Kind: pl.Kind, Anchor: pl.Anchor}
	if rel != "" {
		if meta == nil {
			meta = map[string]string{}
		}
		meta["rel"] = rel
	}
	if len(meta) > 0 {
		lm.Meta = meta
	}
	return lm
}
