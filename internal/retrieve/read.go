package retrieve

import (
	"bytes"
	"context"
	"encoding/json/v2"
	"fmt"
	"maps"
	"path"
	"slices"
	"strings"

	"github.com/fmind/brain-framework/v44/internal/config"
	"github.com/fmind/brain-framework/v44/internal/fsx"
	"github.com/fmind/brain-framework/v44/internal/index"
	"github.com/fmind/brain-framework/v44/internal/markdown"
	"github.com/fmind/brain-framework/v44/internal/model"
)

// ReadProjection enumerates mutually exclusive bf read projections.
type ReadProjection uint8

const (
	// ProjDefault returns deduplicated note/memory metadata extras and text.
	ProjDefault ReadProjection = iota
	// ProjMeta returns frontmatter/record metadata and byte size without body AST walk.
	ProjMeta
	// ProjOutline returns heading tree with line/byte sizes.
	ProjOutline
	// ProjFull returns complete compiled model.Record JSON including derived arrays.
	ProjFull
	// ProjLinks resolves 1-based link IDs (--links SPEC) to ready-to-pass refs.
	ProjLinks
)

// ReadOptions configures single or batch bf read.
type ReadOptions struct {
	Targets    []string
	Format     string // "json", "text", "raw"
	Projection ReadProjection
	LinksSpec  string
	Shallow    bool
	NoURLs     bool
	LinkIDs    bool
	Match      string
	Context    int
	MaxBytes   int
	Budget     int
	View       *config.ViewSpec
}

// ReadEnvelope represents a single bf read result object.
type ReadEnvelope struct {
	OK           bool                        `json:"ok"`
	Brain        string                      `json:"brain,omitempty"`
	Root         string                      `json:"root,omitempty"`
	Kind         string                      `json:"kind"` // "note", "section", "memory", "file", "meta", "outline", "links"
	Ref          string                      `json:"ref"`
	Path         string                      `json:"path,omitempty"`
	Source       string                      `json:"source,omitempty"`
	Anchor       string                      `json:"anchor,omitempty"`
	Heading      string                      `json:"heading,omitempty"`
	Title        string                      `json:"title,omitempty"`
	TargetKind   string                      `json:"target_kind,omitempty"`
	Status       string                      `json:"status,omitempty"`
	SupersededBy string                      `json:"superseded_by,omitempty"`
	Updated      string                      `json:"updated,omitempty"`
	Created      string                      `json:"created,omitempty"`
	Bytes        int                         `json:"bytes,omitzero"`
	Shallow      bool                        `json:"shallow,omitzero"`
	Subheadings  []markdown.SubheadingMetric `json:"subheadings,omitempty"`
	Text         string                      `json:"text,omitempty"`
	Meta         map[string]any              `json:"meta,omitempty"` //allow:dynamic-map returns extensible record meta and extra fields
	Record       *model.Record               `json:"record,omitempty"`
	Headings     []OutlineHeading            `json:"headings,omitempty"`
	LinksCount   int                         `json:"links_count,omitzero"`
	OpenTasks    int                         `json:"open_tasks,omitzero"`
	Links        []markdown.ResolvedLink     `json:"links,omitempty"`
	MissingIDs   []int                       `json:"missing_ids,omitempty"`
	Match        string                      `json:"match,omitempty"`
	MatchCount   int                         `json:"match_count,omitzero"`
	Truncated    bool                        `json:"truncated,omitzero"`
	Error        string                      `json:"error,omitempty"`
}

// OutlineHeading represents one heading row in bf read --outline.
type OutlineHeading struct {
	ID    string `json:"id"`
	Title string `json:"title"`
	Level int    `json:"level"`
	Lines int    `json:"lines"`
	Bytes int    `json:"bytes"`
}

// BatchReadResult wraps multi-target bf read responses.
type BatchReadResult struct {
	OK      bool           `json:"ok"`
	Brain   string         `json:"brain"`
	Root    string         `json:"root"`
	Count   int            `json:"count"`
	Found   int            `json:"found"`
	Missing int            `json:"missing"`
	Results []ReadEnvelope `json:"results"`
}

// ValidateReadOptions enforces the exact mutually exclusive bf read flag matrix.
func ValidateReadOptions(opts *ReadOptions) error {
	if len(opts.Targets) == 0 {
		return model.NewUsageError("bf read requires at least one target")
	}
	opts.Targets = dedupeKeepOrder(opts.Targets)
	if len(opts.Targets) > model.MaxReadTargets {
		return model.NewUsageError(fmt.Sprintf("bf read accepts at most %d targets", model.MaxReadTargets))
	}
	if opts.Format == "" {
		opts.Format = "text"
	}
	if opts.Format != "json" && opts.Format != "text" && opts.Format != "raw" {
		return model.NewUsageError(fmt.Sprintf("invalid output mode %q (expected --json, plain text, or --raw)", opts.Format))
	}
	if opts.Format == "raw" && len(opts.Targets) > 1 {
		return model.NewUsageError("--raw supports only a single target")
	}
	if opts.Budget < 0 {
		return model.NewUsageError("--budget must be >= 256 bytes")
	}
	if opts.MaxBytes < 0 {
		return model.NewUsageError("--max-bytes must be > 0")
	}
	if opts.Budget > 0 && opts.MaxBytes > 0 {
		return model.NewUsageError("--budget and --max-bytes are mutually exclusive")
	}
	if opts.Budget > 0 {
		if opts.Format != "text" {
			return model.NewUsageError("--budget requires plain text output")
		}
		if opts.Budget < 256 {
			return model.NewUsageError("--budget must be >= 256 bytes")
		}
	}
	if opts.Context < 0 || opts.Context > 20 {
		return model.NewUsageError("--context must be between 0 and 20")
	}
	if opts.Context > 0 && opts.Match == "" {
		return model.NewUsageError("--context requires --match")
	}
	return validateProjectionConflicts(*opts)
}

func validateProjectionConflicts(opts ReadOptions) error {
	if opts.Projection == ProjMeta || opts.Projection == ProjOutline || opts.Projection == ProjLinks {
		if opts.Shallow || opts.NoURLs || opts.LinkIDs || opts.Match != "" || opts.Context > 0 {
			return model.NewUsageError("--meta, --outline, and --links cannot combine with --shallow, --no-urls, --link-ids, or --match")
		}
	}
	if (opts.Projection == ProjMeta || opts.Projection == ProjOutline || opts.Projection == ProjLinks) && opts.Format == "raw" {
		return model.NewUsageError("--meta, --outline, and --links cannot be used with --raw")
	}
	if opts.Projection == ProjFull && opts.Format != "json" {
		return model.NewUsageError("--full requires --json")
	}
	if opts.LinkIDs && opts.NoURLs {
		return model.NewUsageError("--link-ids and --no-urls are mutually exclusive")
	}
	if opts.Shallow && opts.Projection == ProjFull {
		return model.NewUsageError("--shallow and --full are mutually exclusive")
	}
	return nil
}

// ReadOne reads a single target strictly read-only.
func ReadOne(ctx context.Context, store *fsx.Store, cfg *config.Config, opts ReadOptions, target string) (ReadEnvelope, error) {
	return readOneWithReader(ctx, store, cfg, opts, target, nil)
}

func readOneWithReader(ctx context.Context, store *fsx.Store, cfg *config.Config, opts ReadOptions, target string, sharedRdr *index.Reader) (ReadEnvelope, error) {
	if err := rejectLiveExcludeAttrs(opts.View); err != nil {
		return ReadEnvelope{}, err
	}
	rdr := sharedRdr
	if rdr == nil {
		rdr = index.OpenReader(ctx, store)
		defer func() { _ = rdr.Close() }()
	}
	env, err := resolveAndRead(ctx, store, cfg, rdr, opts, target)
	if err != nil {
		return ReadEnvelope{}, err
	}
	env.Brain = cfg.Name
	env.Root = store.RootPath()
	if opts.MaxBytes > 0 {
		if err := applyMaxBytes(&env, opts.Format, opts.MaxBytes); err != nil {
			return ReadEnvelope{}, err
		}
	}
	return env, nil
}

// ReadBatch reads 1..100 deduplicated targets returning a BatchReadResult.
func ReadBatch(ctx context.Context, store *fsx.Store, cfg *config.Config, opts ReadOptions) (BatchReadResult, error) {
	if err := rejectLiveExcludeAttrs(opts.View); err != nil {
		return BatchReadResult{}, err
	}
	rdr := index.OpenReader(ctx, store)
	defer func() { _ = rdr.Close() }()
	res := BatchReadResult{
		OK:      true,
		Brain:   cfg.Name,
		Root:    store.RootPath(),
		Count:   len(opts.Targets),
		Results: make([]ReadEnvelope, 0, len(opts.Targets)),
	}
	for _, target := range opts.Targets {
		env, err := resolveAndRead(ctx, store, cfg, rdr, opts, target)
		if err != nil {
			res.OK = false
			res.Missing++
			res.Results = append(res.Results, ReadEnvelope{
				OK:    false,
				Ref:   target,
				Error: err.Error(),
			})
			continue
		}
		if opts.MaxBytes > 0 {
			if cerr := applyMaxBytes(&env, opts.Format, opts.MaxBytes); cerr != nil {
				res.OK = false
				res.Missing++
				res.Results = append(res.Results, ReadEnvelope{OK: false, Ref: target, Error: cerr.Error()})
				continue
			}
		}
		res.Found++
		res.Results = append(res.Results, env)
	}
	return res, nil
}

func resolveAndRead(ctx context.Context, store *fsx.Store, cfg *config.Config, rdr *index.Reader, opts ReadOptions, rawTarget string) (ReadEnvelope, error) {
	if !strings.ContainsAny(rawTarget, "/:?") && !strings.HasSuffix(rawTarget, ".md") {
		base, anchor, hasAnchor := strings.Cut(rawTarget, "#")
		if base == "" {
			return ReadEnvelope{}, model.NewUsageError("bare #anchor requires a note or alias")
		}
		ref, err := resolveAliasTarget(ctx, store, cfg, rdr, opts.View, base)
		if err != nil {
			return ReadEnvelope{}, err
		}
		if hasAnchor && anchor != "" {
			ref += "#" + anchor
		}
		return readByParsed(ctx, store, cfg, rdr, opts, ref)
	}
	return readByParsed(ctx, store, cfg, rdr, opts, rawTarget)
}

func readByParsed(ctx context.Context, store *fsx.Store, cfg *config.Config, rdr *index.Reader, opts ReadOptions, rawTarget string) (ReadEnvelope, error) {
	sibRoots := config.SiblingRelRoots(store.RootPath(), cfg)
	pl, err := markdown.ParseLink(rawTarget, markdown.ParseLinkOptions{
		RelativeBase:           false,
		AllowRootSlash:         true,
		AllowBrainRootUnprefix: true,
		SiblingRoots:           sibRoots,
	})
	if err != nil {
		if opts.View != nil && strings.Contains(err.Error(), "escapes") {
			return ReadEnvelope{}, model.NewUsageError("cross-brain reads are blocked under --view")
		}
		return ReadEnvelope{}, err
	}
	switch pl.Kind {
	case "brain":
		if opts.View != nil {
			return ReadEnvelope{}, model.NewUsageError("cross-brain reads are blocked under --view")
		}
		sibStore, sibCfg, err := config.ResolveSibling(store, cfg, pl.Host)
		if err != nil {
			return ReadEnvelope{}, err
		}
		defer func() { _ = sibStore.Close() }()
		sibTarget := pl.To
		if pl.Anchor != "" {
			sibTarget += "#" + pl.Anchor
		}
		return readNoteOrFile(sibStore, sibCfg, opts, sibTarget, pl.Host)
	case "url":
		return ReadEnvelope{}, model.NewUsageError("offline bf read cannot fetch URLs: " + pl.To)
	case "record":
		return readRecordTarget(ctx, store, cfg, rdr, opts, pl.To)
	default:
		if strings.HasPrefix(strings.ToLower(pl.To), "logs/") || strings.HasPrefix(strings.ToLower(pl.To), "memories/") {
			return ReadEnvelope{}, model.NewUsageError("bf read cannot read private path " + pl.To)
		}
		target := pl.To
		if pl.Anchor != "" {
			target += "#" + pl.Anchor
		}
		return readNoteOrFile(store, cfg, opts, target, "")
	}
}

func resolveAliasTarget(ctx context.Context, store *fsx.Store, cfg *config.Config, rdr *index.Reader, view *config.ViewSpec, alias string) (string, error) {
	variants := markdown.AliasVariants(alias)
	if view == nil && rdr.Available() {
		if fresh, ferr := rdr.IsFresh(cfg.SearchExcl, nil); ferr == nil && fresh {
			if ref, _, ok, err := rdr.FindByAlias(ctx, variants); err == nil && ok {
				return ref, nil
			}
		}
	}
	buckets, err := index.DiscoverBuckets(store, cfg.SearchExcl)
	if err != nil {
		return "", err
	}
	bestRef := ""
	bestIsNote := false
	for _, b := range buckets {
		if view != nil && b.Source != "_notes" && !view.AllowsSource(b.Source) {
			continue
		}
		matchAliasInBucket(store, b, view, alias, &bestRef, &bestIsNote)
	}
	if bestRef == "" {
		return "", model.NewRuntimeError("not_found", "target not found: "+alias, nil)
	}
	return bestRef, nil
}

func matchAliasInBucket(store *fsx.Store, b index.SourceStat, view *config.ViewSpec, alias string, bestRef *string, bestIsNote *bool) {
	f, _, err := fsx.OpenRegularNoFollow(store.Root(), b.Rel, true)
	if err != nil {
		return
	}
	defer func() { _ = f.Close() }()
	_ = fsx.ScanJSONLLines(f, model.MaxFile, func(_ int64, line []byte) error {
		if !bytes.Contains(line, []byte(alias)) {
			return nil
		}
		var rec model.Record
		if err := json.Unmarshal(bytes.TrimSpace(line), &rec); err != nil {
			return nil //nolint:nilerr // tolerate corrupt lines during alias scan
		}
		if view != nil && !view.AllowsRecord(rec) {
			return nil
		}
		if slices.Contains(rec.CombinedAliases(), alias) {
			isNote := rec.Kind == "note"
			if *bestRef == "" || (isNote && !*bestIsNote) || (isNote == *bestIsNote && rec.Ref < *bestRef) {
				*bestRef, *bestIsNote = rec.Ref, isNote
			}
		}
		return nil
	})
}

func readRecordTarget(ctx context.Context, store *fsx.Store, cfg *config.Config, rdr *index.Reader, opts ReadOptions, ref string) (ReadEnvelope, error) {
	src, _, ok := markdown.ParseRecordRef(ref)
	if !ok {
		return ReadEnvelope{}, model.NewUsageError("invalid record ref: " + ref)
	}
	if opts.View != nil && !opts.View.AllowsSource(src) {
		if target, err := resolveAliasTarget(ctx, store, cfg, rdr, opts.View, ref); err == nil && target != ref {
			return readByParsed(ctx, store, cfg, rdr, opts, target)
		}
		return ReadEnvelope{}, model.NewUsageError(fmt.Sprintf("source %q is outside active view %q", src, opts.View.Name))
	}
	var rec model.Record
	var fileBytes int64
	found := false
	if rdr.Available() {
		if fresh, ferr := rdr.IsFresh(cfg.SearchExcl, []string{src}); ferr == nil && fresh {
			if r, sz, ok, err := rdr.LookupRef(ctx, ref); err == nil && ok && r.Source == src {
				rec, fileBytes, found = r, sz, true
			}
		}
	}
	if !found {
		rec, fileBytes, found = scanRecordInBucket(store, src, ref)
	}
	if !found {
		if target, err := resolveAliasTarget(ctx, store, cfg, rdr, opts.View, ref); err == nil && target != ref {
			return readByParsed(ctx, store, cfg, rdr, opts, target)
		}
		return ReadEnvelope{}, model.NewRuntimeError("not_found", "record not found: "+ref, nil)
	}
	return buildMemoryEnvelope(rec, int(fileBytes), opts)
}

func buildMemoryEnvelope(rec model.Record, sizeBytes int, opts ReadOptions) (ReadEnvelope, error) {
	if opts.Shallow || opts.Projection == ProjLinks {
		return ReadEnvelope{}, model.NewUsageError("--shallow and --links are not supported on memory records")
	}
	switch opts.Projection {
	case ProjMeta:
		return ReadEnvelope{
			OK:         true,
			Kind:       "meta",
			TargetKind: "memory",
			Ref:        rec.Ref,
			Source:     rec.Source,
			Title:      rec.Title,
			Status:     rec.Status,
			Updated:    rec.Updated,
			Created:    rec.Created,
			Bytes:      sizeBytes,
			Meta:       recordExtrasMap(rec, true),
		}, nil
	case ProjOutline:
		sections := markdown.ParseMarkdownSections(rec.Text)
		outH := make([]OutlineHeading, len(sections))
		for i, s := range sections {
			outH[i] = OutlineHeading{ID: s.ID, Title: s.Title, Level: s.Level, Lines: s.Lines, Bytes: s.Bytes}
		}
		return ReadEnvelope{
			OK:         true,
			Kind:       "outline",
			TargetKind: "memory",
			Ref:        rec.Ref,
			Source:     rec.Source,
			Title:      rec.Title,
			Bytes:      sizeBytes,
			Headings:   outH,
		}, nil
	default:
		filtered, matchCount, linksCount := applyTextFilters(rec.Text, rec.Text, opts)
		env := ReadEnvelope{
			OK:         true,
			Kind:       "memory",
			Ref:        rec.Ref,
			Source:     rec.Source,
			Title:      rec.Title,
			Status:     rec.Status,
			Updated:    rec.Updated,
			Created:    rec.Created,
			Bytes:      sizeBytes,
			Text:       filtered,
			LinksCount: linksCount,
			Match:      opts.Match,
			MatchCount: matchCount,
			Meta:       recordExtrasMap(rec, false),
		}
		if opts.Projection == ProjFull {
			cp := rec
			env.Record = &cp
		}
		return env, nil
	}
}

func readNoteOrFile(store *fsx.Store, cfg *config.Config, opts ReadOptions, target, siblingPrefix string) (ReadEnvelope, error) {
	base, anchor, _ := strings.Cut(target, "#")
	if (opts.Projection == ProjMeta || opts.Projection == ProjOutline) && anchor != "" {
		return ReadEnvelope{}, model.NewUsageError("--meta and --outline cannot be used with #anchor fragments")
	}
	var resolved string
	for _, cand := range []string{base, base + ".md", base + "/index.md"} {
		cand = path.Clean(cand)
		if !markdown.IsAllowedNotePath(cand) {
			continue
		}
		// Check view allowlist before stat so --view never acts as a filesystem existence oracle.
		if opts.View != nil && !opts.View.AllowsNote(cand) {
			continue
		}
		if ok, err := fsx.ExistsRegular(store.Root(), cand); err == nil && ok {
			resolved = cand
			break
		}
	}
	if resolved == "" {
		if opts.View != nil && !opts.View.AllowsNote(path.Clean(base)) {
			return ReadEnvelope{}, model.NewUsageError(fmt.Sprintf("note %q is outside active view %q", base, opts.View.Name))
		}
		return ReadEnvelope{}, model.NewRuntimeError("not_found", "note not found: "+base, nil)
	}
	raw, err := fsx.ReadRegular(store.Root(), resolved, model.MaxNote, false)
	if err != nil {
		return ReadEnvelope{}, err
	}
	if markdown.NoteRole(resolved) == "" {
		return ReadEnvelope{
			OK:    true,
			Kind:  "file",
			Ref:   resolved,
			Path:  store.Abs(resolved),
			Bytes: len(raw),
			Text:  string(raw),
		}, nil
	}
	sibRoots := config.SiblingRelRoots(store.RootPath(), cfg)
	if opts.Projection == ProjMeta {
		metaRec, err := markdown.CompileNoteMeta(resolved, raw, sibRoots)
		if err != nil {
			return ReadEnvelope{}, err
		}
		return ReadEnvelope{
			OK:           true,
			Kind:         "meta",
			TargetKind:   "note",
			Ref:          resolved,
			Path:         store.Abs(resolved),
			Source:       metaRec.Source,
			Title:        metaRec.Title,
			Status:       metaRec.Status,
			SupersededBy: metaRec.SupersededBy,
			Updated:      metaRec.Updated,
			Created:      metaRec.Created,
			Bytes:        len(raw),
			Meta:         recordExtrasMap(metaRec, true),
		}, nil
	}
	compiled, err := markdown.CompileNote(resolved, raw, sibRoots, false)
	if err != nil {
		return ReadEnvelope{}, err
	}
	return buildNoteEnvelope(store, compiled, anchor, len(raw), siblingPrefix, sibRoots, opts)
}

func buildNoteEnvelope(
	store *fsx.Store,
	cn *markdown.CompiledNote,
	anchor string,
	rawLen int,
	siblingPrefix string,
	sibRoots map[string]string,
	opts ReadOptions,
) (ReadEnvelope, error) {
	rec := cn.Record
	env := ReadEnvelope{
		OK:           true,
		Ref:          rec.Ref,
		Path:         store.Abs(rec.Ref),
		Source:       rec.Source,
		Title:        rec.Title,
		Status:       rec.Status,
		SupersededBy: rec.SupersededBy,
		Updated:      rec.Updated,
		Created:      rec.Created,
		Bytes:        rawLen,
	}
	switch opts.Projection {
	case ProjOutline:
		env.Kind = "outline"
		env.TargetKind = "note"
		env.Headings = make([]OutlineHeading, len(cn.Sections))
		for i, s := range cn.Sections {
			env.Headings[i] = OutlineHeading{ID: s.ID, Title: s.Title, Level: s.Level, Lines: s.Lines, Bytes: s.Bytes}
		}
		env.LinksCount = len(rec.Links)
		for _, tk := range rec.Tasks {
			if !tk.Done {
				env.OpenTasks++
			}
		}
		return env, nil
	case ProjLinks:
		resolved, missing, err := markdown.ResolveLinks(cn, anchor, opts.LinksSpec, siblingPrefix, sibRoots)
		if err != nil {
			return ReadEnvelope{}, err
		}
		env.Kind = "links"
		env.Anchor = anchor
		env.Links = resolved
		env.MissingIDs = missing
		return env, nil
	default:
		return buildNoteTextEnvelope(cn, anchor, env, opts)
	}
}

func scanRecordInBucket(store *fsx.Store, src, ref string) (model.Record, int64, bool) {
	rel := "memories/" + src + ".jsonl"
	f, _, err := fsx.OpenRegularNoFollow(store.Root(), rel, true)
	if err != nil {
		return model.Record{}, 0, false
	}
	defer func() { _ = f.Close() }()
	var foundRec model.Record
	var fileBytes int64
	found := false
	_ = fsx.ScanJSONLLines(f, model.MaxFile, func(_ int64, line []byte) error {
		if found || !bytes.Contains(line, []byte(ref)) {
			return nil
		}
		var rec model.Record
		if err := json.Unmarshal(bytes.TrimSpace(line), &rec); err == nil && rec.Ref == ref && rec.Source == src {
			foundRec, fileBytes, found = rec, int64(len(line)), true
		}
		return nil
	})
	return foundRec, fileBytes, found
}

func buildNoteTextEnvelope(cn *markdown.CompiledNote, anchor string, env ReadEnvelope, opts ReadOptions) (ReadEnvelope, error) {
	secText, subs, err := markdown.ExtractSection(cn, anchor, opts.Shallow)
	if err != nil {
		return ReadEnvelope{}, err
	}
	if anchor != "" {
		env.Kind = "section"
		env.Anchor = anchor
		for _, s := range cn.Sections {
			if s.ID == anchor {
				env.Heading = s.Title
				break
			}
		}
	} else {
		env.Kind = "note"
	}
	env.Shallow = opts.Shallow
	env.Subheadings = subs
	filtered, matchCount, linksCount := applyTextFilters(cn.RawBody, secText, opts)
	env.Text = filtered
	env.Match = opts.Match
	env.MatchCount = matchCount
	env.LinksCount = linksCount
	if anchor == "" {
		env.Meta = recordExtrasMap(cn.Record, false)
		if opts.Projection == ProjFull {
			cp := cn.Record
			env.Record = &cp
		}
	}
	return env, nil
}

func recordExtrasMap(rec model.Record, includeCore bool) map[string]any { //allow:dynamic-map returns extensible record meta and extra fields
	out := make(map[string]any, len(rec.Extra)+8) //allow:dynamic-map returns extensible record meta and extra fields
	maps.Copy(out, rec.Extra)
	if rec.Description != "" {
		out["description"] = rec.Description
	}
	if rec.Type != "" {
		out["type"] = rec.Type
	}
	if len(rec.Tags) > 0 {
		out["tags"] = rec.Tags
	}
	if rec.Entity != "" {
		out["entity"] = rec.Entity
	}
	if len(rec.Aliases) > 0 {
		out["aliases"] = rec.Aliases
	}
	if rec.URL != "" {
		out["url"] = rec.URL
	}
	if rec.StaleAfter != "" {
		out["stale_after"] = rec.StaleAfter
	}
	if len(rec.Attributes) > 0 {
		out["attributes"] = rec.Attributes
	}
	if includeCore {
		addCoreExtras(out, rec)
	}
	if len(out) == 0 {
		return nil
	}
	return out
}

func addCoreExtras(out map[string]any, rec model.Record) { //allow:dynamic-map returns extensible record meta and extra fields
	if rec.Title != "" {
		out["title"] = rec.Title
	}
	if rec.Status != "" {
		out["status"] = rec.Status
	}
	if rec.Created != "" {
		out["created"] = rec.Created
	}
	if rec.Updated != "" {
		out["updated"] = rec.Updated
	}
	if rec.SupersededBy != "" {
		out["superseded_by"] = rec.SupersededBy
	}
}

func applyTextFilters(fullBody, text string, opts ReadOptions) (out string, matchCount, linksCount int) {
	out = text
	if opts.NoURLs {
		out = markdown.StripURLs(out)
	} else if opts.LinkIDs {
		fullMap := markdown.ExtractLinkMap(fullBody)
		linksCount = len(fullMap)
		out = markdown.ReplaceWithLinkIDs(out, fullMap)
	}
	if opts.Match != "" {
		out, matchCount = markdown.FilterMatchingBlocks(out, opts.Match, opts.Context)
	}
	return out, matchCount, linksCount
}

func applyMaxBytes(env *ReadEnvelope, format string, maxBytes int) error {
	if format == "raw" || format == "text" {
		if len(env.Text) <= maxBytes {
			return nil
		}
		env.Truncated = true
		env.Text = string(model.TrimIncompleteUTF8([]byte(env.Text[:maxBytes])))
		return nil
	}
	return capEnvelopeJSON(env, maxBytes)
}

func capEnvelopeJSON(env *ReadEnvelope, maxBytes int) error {
	raw, err := model.EncodeJSON(env)
	if err != nil {
		return err
	}
	if len(raw) <= maxBytes {
		return nil
	}
	env.Truncated = true
	if env.Text != "" {
		orig := []rune(env.Text)
		lo, hi := 0, len(orig)
		best := ""
		for lo <= hi {
			mid := (lo + hi) / 2
			env.Text = string(orig[:mid])
			enc, err := model.EncodeJSON(env)
			if err == nil && len(enc) <= maxBytes {
				best = env.Text
				lo = mid + 1
			} else {
				hi = mid - 1
			}
		}
		env.Text = best
	}
	if enc, err := model.EncodeJSON(env); err == nil && len(enc) <= maxBytes {
		return nil
	}
	env.Record = nil
	env.Meta = nil
	if enc, err := model.EncodeJSON(env); err == nil && len(enc) <= maxBytes {
		return nil
	}
	return model.NewUsageError(fmt.Sprintf("--max-bytes %d is too small for the minimal read envelope", maxBytes))
}

func dedupeKeepOrder(in []string) []string {
	seen := make(map[string]bool, len(in))
	out := make([]string, 0, len(in))
	for _, s := range in {
		if !seen[s] {
			seen[s] = true
			out = append(out, s)
		}
	}
	return out
}
