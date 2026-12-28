// Package retrieve implements strictly read-only retrieval, review, verification,
// status, and logs inspection.
package retrieve

import (
	"bytes"
	"context"
	"encoding/json/v2"
	"fmt"
	"math"
	"slices"
	"strings"

	"github.com/fmind/brain-framework/v44/internal/config"
	"github.com/fmind/brain-framework/v44/internal/fsx"
	"github.com/fmind/brain-framework/v44/internal/index"
	"github.com/fmind/brain-framework/v44/internal/markdown"
	"github.com/fmind/brain-framework/v44/internal/model"
	"github.com/fmind/brain-framework/v44/internal/records"
)

const defaultQueryLimit = 20

// QueryOptions configures bf query.
type QueryOptions struct {
	Query       string
	Kind        string // "", "note", "memory"
	Scopes      []string
	Type        string
	Status      string
	Tag         string
	Since       string
	Until       string
	LinksTo     string
	LinksFrom   string
	Exclude     []string
	AllSources  bool
	AllStatuses bool
	View        *config.ViewSpec
	Limit       int // 0 with All=true means unlimited
	All         bool
}

// QueryItem represents one search hit returned by bf query.
type QueryItem struct {
	Ref          string   `json:"ref"`
	Source       string   `json:"source"`
	Kind         string   `json:"kind"`
	Title        string   `json:"title"`
	Description  string   `json:"description,omitempty"`
	Type         string   `json:"type,omitempty"`
	Status       string   `json:"status,omitempty"`
	Updated      string   `json:"updated,omitempty"`
	Created      string   `json:"created,omitempty"`
	Tags         []string `json:"tags,omitempty"`
	Score        float64  `json:"score,omitzero"`
	Snippet      string   `json:"snippet,omitempty"`
	Anchor       string   `json:"anchor,omitempty"`
	SectionBytes int      `json:"section_bytes,omitzero"`
	Anchors      []string `json:"anchors,omitempty"`
	Bytes        int64    `json:"bytes"`
	SupersededBy string   `json:"superseded_by,omitempty"`
}

// QueryResult is the top-level bf query JSON envelope.
type QueryResult struct {
	OK            bool        `json:"ok"`
	Brain         string      `json:"brain"`
	Root          string      `json:"root"`
	Engine        string      `json:"engine"` // "fts5" or "scan"
	Count         int         `json:"count"`
	Total         int         `json:"total"`
	Truncated     bool        `json:"truncated,omitzero"`
	ExcludedCount int         `json:"excluded_count,omitzero"`
	UnbuiltNotes  []string    `json:"unbuilt_notes,omitempty"`
	IndexStale    bool        `json:"index_stale,omitzero"`
	IndexWarning  string      `json:"index_warning,omitempty"`
	Items         []QueryItem `json:"items"`
}

func rejectLiveExcludeAttrs(view *config.ViewSpec) error {
	if view != nil && view.RequiresExport() {
		return model.NewUsageError(fmt.Sprintf("view %q declares exclude_attrs or source_filters and cannot be queried live; run bf view export", view.Name))
	}
	return nil
}

type sharedQueryMeta struct {
	allFresh        bool
	unbuiltNotes    []string
	knownMemSources map[string]bool
}

type sharedQueryContext struct {
	rdr  *index.Reader
	meta *sharedQueryMeta
}

func newSharedQueryMeta(store *fsx.Store, cfg *config.Config, rdr *index.Reader) *sharedQueryMeta {
	fresh, _ := rdr.IsFresh(cfg.SearchExcl, nil)
	unbuilt, _ := records.UnbuiltNoteRefs(store)
	return &sharedQueryMeta{
		allFresh:        fresh,
		unbuiltNotes:    unbuilt,
		knownMemSources: knownMemorySources(store, cfg, nil),
	}
}

func splitSharedQuery(shared *sharedQueryContext) (rdr *index.Reader, meta *sharedQueryMeta, cachedMem map[string]bool) {
	if shared == nil {
		return nil, nil, nil
	}
	if shared.meta != nil {
		return shared.rdr, shared.meta, shared.meta.knownMemSources
	}
	return shared.rdr, nil, nil
}

// Query runs ranked BM25 FTS5 search, structured filters, --links-to, and --links-from
// strictly read-only, falling back cleanly to streaming JSONL scans when stale or when
// querying search: exclude sources with free text.
func Query(ctx context.Context, store *fsx.Store, cfg *config.Config, opts QueryOptions) (QueryResult, error) {
	return queryWithShared(ctx, store, cfg, opts, nil)
}

func queryWithShared(ctx context.Context, store *fsx.Store, cfg *config.Config, opts QueryOptions, shared *sharedQueryContext) (QueryResult, error) {
	if err := rejectLiveExcludeAttrs(opts.View); err != nil {
		return QueryResult{}, err
	}
	if err := validateQueryOpts(&opts); err != nil {
		return QueryResult{}, err
	}
	clauses, err := index.ParseQueryClauses(opts.Query)
	if err != nil {
		return QueryResult{}, err
	}
	zeroTokenQuery := strings.TrimSpace(opts.Query) != "" && !hasFoldedQueryToken(clauses)
	sinceKey, untilKey, err := parseDateBounds(opts.Since, opts.Until)
	if err != nil {
		return QueryResult{}, err
	}
	rdr, meta, cachedMem := splitSharedQuery(shared)
	plan, err := resolveScopePlanWithMem(store, cfg, opts, cachedMem)
	if err != nil {
		return QueryResult{}, err
	}

	if rdr == nil {
		rdr = index.OpenReader(ctx, store)
		defer func() { _ = rdr.Close() }()
	}

	res := QueryResult{
		OK:           true,
		Brain:        cfg.Name,
		Root:         store.RootPath(),
		IndexWarning: rdr.Warning(),
		Items:        []QueryItem{},
	}
	if meta != nil {
		res.UnbuiltNotes = filterUnbuiltForPlan(meta.unbuiltNotes, plan, opts.View)
	} else {
		res.UnbuiltNotes = queryUnbuiltNotes(store, plan, opts.View)
	}
	var fresh bool
	if meta != nil && meta.allFresh {
		fresh = true
	} else {
		fresh, _ = rdr.IsFresh(cfg.SearchExcl, plan.freshBuckets)
	}
	res.IndexStale = !rdr.Available() || !fresh
	needsFTSScan := len(clauses) > 0 && needsScanForExcludedFTS(rdr, cfg, plan, opts)
	canFTS := rdr.Available() && fresh && !needsFTSScan
	if plan.emptyView || zeroTokenQuery {
		finalizeEmptyQuery(&res, canFTS, cfg, opts, plan)
		return res, nil
	}

	linksTo, linksFrom, emptyLinks := resolveQueryLinks(ctx, store, cfg, rdr, opts, fresh)
	if emptyLinks {
		finalizeEmptyQuery(&res, canFTS, cfg, opts, plan)
		return res, nil
	}

	filter := buildSearchFilter(opts, clauses, plan, sinceKey, untilKey, linksTo, linksFrom)
	if canFTS && tryExecuteFTS(ctx, store, rdr, filter, clauses, opts.View, &res) {
		res.ExcludedCount = countExcluded(cfg, opts, plan)
		return res, nil
	}

	items, total, err := scanFallback(store, cfg, filter, opts.View)
	if err != nil {
		return QueryResult{}, err
	}
	res.Engine = "scan"
	res.Total = total
	res.Items = items
	res.Count = len(items)
	res.Truncated = res.Count < total
	res.ExcludedCount = countExcluded(cfg, opts, plan)
	return res, nil
}

func filterUnbuiltForPlan(unbuilt []string, plan scopePlan, view *config.ViewSpec) []string {
	memoryOnly := plan.kind == "memory" || (plan.explicitScope && len(plan.notePrefixes) == 0 && !slices.ContainsFunc(plan.sources, model.IsNoteDir))
	if memoryOnly || len(unbuilt) == 0 {
		return nil
	}
	if view != nil {
		return filterUnbuiltForView(unbuilt, view)
	}
	return unbuilt
}

func queryUnbuiltNotes(store *fsx.Store, plan scopePlan, view *config.ViewSpec) []string {
	memoryOnly := plan.kind == "memory" || (plan.explicitScope && len(plan.notePrefixes) == 0 && !slices.ContainsFunc(plan.sources, model.IsNoteDir))
	if memoryOnly {
		return nil
	}
	unbuilt, _ := records.UnbuiltNoteRefs(store)
	if view != nil {
		return filterUnbuiltForView(unbuilt, view)
	}
	return unbuilt
}

func finalizeEmptyQuery(res *QueryResult, canFTS bool, cfg *config.Config, opts QueryOptions, plan scopePlan) {
	if canFTS {
		res.Engine = "fts5"
	} else {
		res.Engine = "scan"
	}
	res.ExcludedCount = countExcluded(cfg, opts, plan)
}

func resolveQueryLinks(ctx context.Context, store *fsx.Store, cfg *config.Config, rdr *index.Reader, opts QueryOptions, fresh bool) (linksTo, linksFrom []string, empty bool) {
	linksTo = expandLinkTargets(ctx, store, cfg, rdr, opts.View, fresh, opts.LinksTo)
	linksFrom = expandLinkTargets(ctx, store, cfg, rdr, opts.View, fresh, opts.LinksFrom)
	if opts.LinksFrom != "" && opts.View != nil {
		linksFrom = filterRefsForView(linksFrom, opts.View)
		if len(linksFrom) == 0 {
			return nil, nil, true
		}
	}
	return linksTo, linksFrom, false
}

func buildSearchFilter(opts QueryOptions, clauses []index.QueryClause, plan scopePlan, sinceKey, untilKey string, linksTo, linksFrom []string) index.SearchFilter {
	var viewScope *index.ViewScope
	if opts.View != nil {
		viewScope = &index.ViewScope{Sources: opts.View.Sources, NotePrefixes: opts.View.Notes}
	}
	return index.SearchFilter{
		Query:                opts.Query,
		Clauses:              clauses,
		Kind:                 plan.kind,
		Sources:              plan.sources,
		NotePrefixes:         plan.notePrefixes,
		ExcludeSources:       plan.excludeSources,
		ViewFilter:           viewScope,
		Type:                 opts.Type,
		Status:               opts.Status,
		ExcludeClosedActions: plan.excludeClosedActions,
		Tag:                  opts.Tag,
		SinceKey:             sinceKey,
		UntilKey:             untilKey,
		LinksTo:              linksTo,
		LinksFrom:            linksFrom,
		Limit:                opts.Limit,
	}
}

func tryExecuteFTS(ctx context.Context, store *fsx.Store, rdr *index.Reader, filter index.SearchFilter, clauses []index.QueryClause, view *config.ViewSpec, res *QueryResult) bool {
	hits, total, err := rdr.Search(ctx, filter)
	if err != nil {
		res.IndexStale = true
		res.IndexWarning = err.Error()
		return false
	}
	res.Engine = "fts5"
	res.Total = total
	res.Items = buildFTSQueryItems(store, hits, clauses)
	if view != nil {
		filtered := filterItemsForView(res.Items, view)
		res.Total -= len(res.Items) - len(filtered)
		res.Items = filtered
	}
	res.Count = len(res.Items)
	res.Truncated = res.Count < res.Total
	return true
}

func hasFoldedQueryToken(clauses []index.QueryClause) bool {
	for _, c := range clauses {
		if len(tokenizeFolded(c.Text)) > 0 {
			return true
		}
	}
	return false
}

func validateQueryOpts(opts *QueryOptions) error {
	if opts.Query == "" && opts.Kind == "" && len(opts.Scopes) == 0 && opts.Type == "" &&
		opts.Status == "" && opts.Tag == "" && opts.Since == "" && opts.Until == "" &&
		opts.LinksTo == "" && opts.LinksFrom == "" {
		return model.NewUsageError("bf query requires a query string or at least one filter")
	}
	if opts.Kind != "" && opts.Kind != "note" && opts.Kind != "memory" {
		return model.NewUsageError(fmt.Sprintf("invalid --kind %q (expected note or memory)", opts.Kind))
	}
	if len(opts.Scopes) > model.MaxQueryScopes {
		return model.NewUsageError(fmt.Sprintf("too many --scope values (max %d)", model.MaxQueryScopes))
	}
	if opts.All {
		opts.Limit = 0
	} else {
		if opts.Limit == 0 {
			opts.Limit = defaultQueryLimit
		}
		if opts.Limit < 1 || opts.Limit > model.MaxQueryLimit {
			return model.NewUsageError(fmt.Sprintf("--limit must be 1..%d", model.MaxQueryLimit))
		}
	}
	return nil
}

func parseDateBounds(since, until string) (sinceKey, untilKey string, err error) {
	if since != "" {
		norm, err := model.NormalizeISODateOrTime(since, "--since")
		if err != nil {
			return "", "", model.NewUsageError(err.Error())
		}
		sinceKey = model.TSKey(norm, true)
	}
	if until != "" {
		norm, err := model.NormalizeISODateOrTime(until, "--until")
		if err != nil {
			return "", "", model.NewUsageError(err.Error())
		}
		untilKey = model.TSKey(norm, false)
	}
	if sinceKey != "" && untilKey != "" && sinceKey > untilKey {
		return "", "", model.NewUsageError("--since cannot be after --until")
	}
	return sinceKey, untilKey, nil
}

type scopePlan struct {
	kind                 string
	sources              []string
	notePrefixes         []string
	excludeSources       []string
	freshBuckets         []string
	excludeClosedActions bool
	explicitScope        bool
	explicitActions      bool
	emptyView            bool
}

func knownMemorySources(store *fsx.Store, cfg *config.Config, view *config.ViewSpec) map[string]bool {
	out := map[string]bool{}
	if view != nil {
		for _, s := range view.Sources {
			out[s] = true
		}
		return out
	}
	for s := range cfg.Sources {
		out[s] = true
	}
	for name, lp := range cfg.Loops {
		if lp.Ingest != nil {
			out[name] = true
		}
	}
	if buckets, err := index.DiscoverBuckets(store, cfg.SearchExcl); err == nil {
		for _, b := range buckets {
			if b.Source != "_notes" {
				out[b.Source] = true
			}
		}
	}
	return out
}

func resolveScopePlanWithMem(store *fsx.Store, cfg *config.Config, opts QueryOptions, cachedMem map[string]bool) (scopePlan, error) {
	plan := scopePlan{
		kind:           opts.Kind,
		excludeSources: slices.Clone(opts.Exclude),
		explicitScope:  len(opts.Scopes) > 0,
	}
	var memSet map[string]bool
	if opts.View == nil && cachedMem != nil {
		memSet = cachedMem
	} else {
		memSet = knownMemorySources(store, cfg, opts.View)
	}
	for _, raw := range opts.Scopes {
		if err := addOneScope(&plan, opts.Kind, raw, memSet, opts.View); err != nil {
			return plan, err
		}
	}
	if opts.View != nil {
		restrictPlanToView(&plan, opts.View)
	}
	if !opts.AllSources && !plan.explicitScope && opts.View == nil {
		for src, excl := range cfg.SearchExcl {
			if excl && !slices.Contains(plan.excludeSources, src) {
				plan.excludeSources = append(plan.excludeSources, src)
			}
		}
	}
	plan.excludeClosedActions = !opts.AllStatuses && opts.Status == "" && !plan.explicitActions && plan.kind != "memory"
	plan.freshBuckets = collectFreshBuckets(plan)
	return plan, nil
}

func addOneScope(plan *scopePlan, kind, raw string, memSet map[string]bool, view *config.ViewSpec) error {
	s := strings.TrimPrefix(strings.TrimSpace(raw), "/")
	s = strings.TrimSuffix(s, "/")
	if s == "" {
		return model.NewUsageError("empty --scope value")
	}
	if s == "memories" {
		if kind == "note" {
			return model.NewUsageError("--scope memories conflicts with --kind note")
		}
		plan.kind = "memory"
		return nil
	}
	if after, ok := strings.CutPrefix(s, "memories/"); ok {
		if strings.Contains(after, "/") {
			return model.NewUsageError(fmt.Sprintf("invalid --scope %q", raw))
		}
		s = strings.TrimSuffix(after, ".jsonl")
		if s == "_notes" {
			if kind == "memory" {
				return model.NewUsageError("--scope memories/_notes conflicts with --kind memory")
			}
			plan.sources = append(plan.sources, model.DefaultNoteDirs...)
			return nil
		}
		return addMemoryScope(plan, kind, s, raw, memSet, view)
	}
	head, _, _ := strings.Cut(s, "/")
	if model.IsNoteDir(head) {
		return addNoteScope(plan, kind, s, head, raw, view)
	}
	if strings.Contains(s, "/") {
		return model.NewUsageError(fmt.Sprintf("unknown --scope %q; expected a note folder/path or declared memory source", raw))
	}
	return addMemoryScope(plan, kind, s, raw, memSet, view)
}

func addNoteScope(plan *scopePlan, kind, s, head, raw string, view *config.ViewSpec) error {
	if kind == "memory" {
		return model.NewUsageError(fmt.Sprintf("--scope %s conflicts with --kind memory", raw))
	}
	if view != nil && !noteScopeInView(s, view) {
		return model.NewUsageError(fmt.Sprintf("note scope %q is outside active view %q", raw, view.Name))
	}
	if head == "actions" {
		plan.explicitActions = true
	}
	if s == head {
		plan.sources = append(plan.sources, head)
	} else {
		plan.notePrefixes = append(plan.notePrefixes, s)
	}
	return nil
}

func addMemoryScope(plan *scopePlan, kind, src, raw string, memSet map[string]bool, view *config.ViewSpec) error {
	if kind == "note" {
		return model.NewUsageError(fmt.Sprintf("--scope %s conflicts with --kind note", raw))
	}
	if !model.NameRe.MatchString(src) {
		return model.NewUsageError(fmt.Sprintf("invalid --scope %q", raw))
	}
	if !memSet[src] {
		if view != nil {
			return model.NewUsageError(fmt.Sprintf("memory source %q is outside active view %q", src, view.Name))
		}
		return model.NewUsageError(fmt.Sprintf("unknown memory source %q in --scope", src))
	}
	plan.sources = append(plan.sources, src)
	return nil
}

func noteScopeInView(scope string, view *config.ViewSpec) bool {
	if view.AllowsNote(scope) {
		return true
	}
	for _, vn := range view.Notes {
		if vn == scope || strings.HasPrefix(vn, scope+"/") || strings.HasPrefix(scope, vn+"/") {
			return true
		}
	}
	return false
}

func restrictPlanToView(plan *scopePlan, view *config.ViewSpec) {
	if len(plan.sources) == 0 && len(plan.notePrefixes) == 0 {
		if plan.kind != "memory" {
			plan.notePrefixes = append(plan.notePrefixes, view.Notes...)
		}
		if plan.kind != "note" {
			plan.sources = append(plan.sources, view.Sources...)
		}
		plan.emptyView = len(plan.sources) == 0 && len(plan.notePrefixes) == 0
		return
	}
	allowedSrc, allowedNP := intersectSourcesWithView(plan.sources, view)
	for _, np := range plan.notePrefixes {
		allowedNP = append(allowedNP, intersectNotePrefix(np, view)...)
	}
	plan.sources = allowedSrc
	plan.notePrefixes = allowedNP
	plan.emptyView = len(plan.sources) == 0 && len(plan.notePrefixes) == 0
}

func intersectSourcesWithView(sources []string, view *config.ViewSpec) (allowedSrc, allowedNP []string) {
	for _, s := range sources {
		if !model.IsNoteDir(s) {
			if view.AllowsSource(s) {
				allowedSrc = append(allowedSrc, s)
			}
			continue
		}
		for _, np := range view.Notes {
			if np == s || strings.HasPrefix(np, s+"/") {
				allowedNP = append(allowedNP, np)
			}
		}
	}
	return allowedSrc, allowedNP
}

func intersectNotePrefix(np string, view *config.ViewSpec) []string {
	if view.AllowsNote(np) {
		return []string{np}
	}
	// Retain intersecting descendant view entries when user scopes to a parent directory.
	var out []string
	for _, vn := range view.Notes {
		if vn == np || strings.HasPrefix(vn, np+"/") {
			out = append(out, vn)
		} else if strings.HasPrefix(np, vn+"/") {
			out = append(out, np)
		}
	}
	return out
}

func collectFreshBuckets(plan scopePlan) []string {
	if len(plan.sources) == 0 && len(plan.notePrefixes) == 0 {
		return nil
	}
	seen := map[string]bool{}
	var out []string
	add := func(b string) {
		if !seen[b] {
			seen[b] = true
			out = append(out, b)
		}
	}
	for _, s := range plan.sources {
		if model.IsNoteDir(s) {
			add("_notes")
		} else {
			add(s)
		}
	}
	if len(plan.notePrefixes) > 0 {
		add("_notes")
	}
	return out
}

func needsScanForExcludedFTS(rdr *index.Reader, cfg *config.Config, plan scopePlan, opts QueryOptions) bool {
	if len(plan.sources) > 0 || len(plan.notePrefixes) > 0 {
		return rdr.HasNonFTSSource(plan.sources)
	}
	if opts.View != nil {
		return false
	}
	return opts.Kind != "note" && opts.AllSources && len(cfg.SearchExcl) > 0
}

func countExcluded(cfg *config.Config, opts QueryOptions, plan scopePlan) int {
	if opts.AllSources || plan.explicitScope || opts.View != nil || opts.Kind == "note" {
		return 0
	}
	return len(cfg.SearchExcl)
}

func expandLinkTargets(ctx context.Context, store *fsx.Store, cfg *config.Config, rdr *index.Reader, view *config.ViewSpec, fresh bool, raw string) []string {
	if raw == "" {
		return nil
	}
	seen := map[string]bool{}
	var out []string
	add := func(v string) {
		if v != "" && !seen[v] {
			seen[v] = true
			out = append(out, v)
		}
	}
	for _, v := range markdown.AliasVariants(raw) {
		add(v)
	}
	sibRoots := config.SiblingRelRoots(store.RootPath(), cfg)
	if pl, err := markdown.ParseLink(raw, markdown.ParseLinkOptions{
		RelativeBase: false, AllowRootSlash: true, AllowBrainRootUnprefix: true, SiblingRoots: sibRoots,
	}); err == nil {
		if pl.Kind == "brain" && pl.Host != "" {
			add(pl.Host + "/" + pl.To)
		} else {
			add(pl.To)
		}
	}
	for _, cand := range noteCandidates(raw) {
		if view != nil && !view.AllowsNote(cand) {
			continue
		}
		if ok, _ := fsx.ExistsRegular(store.Root(), cand); ok {
			add(cand)
		}
	}
	if rdr.Available() && fresh {
		expandAliasesFromIndex(ctx, rdr, view, out, add)
	} else {
		expandAliasesFromScan(store, cfg, view, out, add)
	}
	return out
}

func expandAliasesFromScan(store *fsx.Store, cfg *config.Config, view *config.ViewSpec, out []string, add func(string)) {
	seed := make(map[string]bool, len(out))
	for _, s := range out {
		seed[s] = true
	}
	matchAndAdd := func(rec model.Record) {
		if !recordMatchesAliasSeed(rec, seed) {
			return
		}
		add(rec.Ref)
		for _, a := range rec.CombinedAliases() {
			add(a)
		}
	}
	scanNoteAliases(store, view, matchAndAdd)
	scanMemoryAliases(store, cfg, view, matchAndAdd)
}

func recordMatchesAliasSeed(rec model.Record, seed map[string]bool) bool {
	if seed[rec.Ref] {
		return true
	}
	return slices.ContainsFunc(rec.CombinedAliases(), func(a string) bool { return seed[a] })
}

func scanNoteAliases(store *fsx.Store, view *config.ViewSpec, onMatch func(model.Record)) {
	notes, err := markdown.AuthoredNotes(store)
	if err != nil {
		return
	}
	for _, ref := range notes {
		if view != nil && !view.AllowsNote(ref) {
			continue
		}
		raw, rerr := fsx.ReadRegular(store.Root(), ref, model.MaxNote, false)
		if rerr != nil {
			continue
		}
		if rec, cerr := markdown.CompileNoteMeta(ref, raw, nil); cerr == nil {
			onMatch(rec)
		}
	}
}

func scanMemoryAliases(store *fsx.Store, cfg *config.Config, view *config.ViewSpec, onMatch func(model.Record)) {
	buckets, err := index.DiscoverBuckets(store, cfg.SearchExcl)
	if err != nil {
		return
	}
	for _, b := range buckets {
		if b.Source == "_notes" || (view != nil && !view.AllowsSource(b.Source)) {
			continue
		}
		f, _, oerr := fsx.OpenRegularNoFollow(store.Root(), b.Rel, true)
		if oerr != nil {
			continue
		}
		_ = fsx.ScanJSONLLines(f, model.MaxFile, func(_ int64, line []byte) error {
			trimmed := bytes.TrimSpace(line)
			if len(trimmed) == 0 {
				return nil
			}
			var rec model.Record
			if err := json.Unmarshal(trimmed, &rec); err == nil {
				onMatch(rec)
			}
			return nil
		})
		_ = f.Close()
	}
}

func expandAliasesFromIndex(ctx context.Context, rdr *index.Reader, view *config.ViewSpec, out []string, add func(string)) {
	aliasAllowed := func(ref string) bool {
		if view == nil {
			return true
		}
		if model.IsNoteDir(strings.SplitN(ref, "/", 2)[0]) {
			return view.AllowsNote(ref)
		}
		src, _, ok := strings.Cut(ref, ":")
		return ok && view.AllowsSource(src)
	}
	if ref, _, ok, err := rdr.FindByAlias(ctx, out); err == nil && ok && aliasAllowed(ref) {
		add(ref)
		if aliases, aerr := rdr.AliasesByRef(ctx, ref); aerr == nil {
			for _, a := range aliases {
				add(a)
			}
		}
	}
	for _, cand := range slices.Clone(out) {
		if view != nil && !aliasAllowed(cand) {
			continue
		}
		if aliases, err := rdr.AliasesByRef(ctx, cand); err == nil {
			for _, a := range aliases {
				add(a)
			}
		}
	}
}

func filterRefsForView(refs []string, view *config.ViewSpec) []string {
	var out []string
	for _, ref := range refs {
		head, _, _ := strings.Cut(ref, "/")
		if model.IsNoteDir(head) {
			if view.AllowsNote(ref) {
				out = append(out, ref)
			}
			continue
		}
		if src, _, ok := strings.Cut(ref, ":"); ok && view.AllowsSource(src) {
			out = append(out, ref)
		}
	}
	return out
}

func noteCandidates(raw string) []string {
	cleaned := strings.TrimPrefix(strings.TrimSuffix(raw, "/"), "/")
	if cleaned == "" || strings.Contains(cleaned, ":") {
		return nil
	}
	head, _, _ := strings.Cut(cleaned, "/")
	if !model.IsNoteDir(head) {
		return nil
	}
	return []string{cleaned, cleaned + ".md", cleaned + "/index.md"}
}

func buildFTSQueryItems(store *fsx.Store, hits []index.SearchHit, clauses []index.QueryClause) []QueryItem {
	items := make([]QueryItem, 0, len(hits))
	for _, h := range hits {
		item := recordToQueryItem(h.Record, math.Round(h.Score*10000)/10000, h.Anchor, h.SectionBytes, h.ExtraAnchors)
		if len(clauses) > 0 {
			item.Snippet = buildFTSSnippet(store, h, clauses, 240)
		}
		items = append(items, item)
	}
	return items
}

func filterUnbuiltForView(unbuilt []string, view *config.ViewSpec) []string {
	var out []string
	for _, ref := range unbuilt {
		if view.AllowsNote(ref) {
			out = append(out, ref)
		}
	}
	return out
}

func filterItemsForView(items []QueryItem, view *config.ViewSpec) []QueryItem {
	out := make([]QueryItem, 0, len(items))
	for _, it := range items {
		if (it.Kind == "note" && view.AllowsNote(it.Ref)) || (it.Kind == "memory" && view.AllowsSource(it.Source)) {
			out = append(out, it)
		}
	}
	return out
}
