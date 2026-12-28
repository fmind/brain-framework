package retrieve

import (
	"bytes"
	"encoding/json/v2"
	"math"
	"runtime"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"unicode"

	"github.com/fmind/brain-framework/v44/internal/config"
	"github.com/fmind/brain-framework/v44/internal/fsx"
	"github.com/fmind/brain-framework/v44/internal/index"
	"github.com/fmind/brain-framework/v44/internal/model"
)

type scoredHit struct {
	item           QueryItem
	sortTS         string
	matchedClauses int
	rec            *model.Record
}

type bucketWorkerResult struct {
	exact        []scoredHit
	partial      []scoredHit
	exactCount   int
	partialCount int
	err          error
}

type scanClause struct {
	clause       index.QueryClause
	toks         []string
	phraseNeedle string
}

func compileScanClauses(clauses []index.QueryClause) []scanClause {
	if len(clauses) == 0 {
		return nil
	}
	seen := make(map[string]bool, len(clauses))
	out := make([]scanClause, 0, len(clauses))
	for _, c := range clauses {
		toks := tokenizeFolded(c.Text)
		if len(toks) == 0 {
			continue
		}
		joined := strings.Join(toks, " ")
		key := joined
		if c.Phrase || len(toks) > 1 {
			key = "P:" + key
		} else if c.Prefix {
			key = "X:" + key
		}
		if seen[key] {
			continue
		}
		seen[key] = true
		needle := ""
		if c.Phrase || len(toks) > 1 {
			needle = " " + joined + " "
		}
		out = append(out, scanClause{
			clause:       c,
			toks:         toks,
			phraseNeedle: needle,
		})
	}
	return out
}

// scanFallback streams JSONL buckets directly without SQLite when cache is stale or excluded.
func scanFallback(store *fsx.Store, cfg *config.Config, f index.SearchFilter, view *config.ViewSpec) ([]QueryItem, int, error) {
	buckets, err := index.DiscoverBuckets(store, cfg.SearchExcl)
	if err != nil {
		return nil, 0, err
	}
	var allowedFromTargets map[string]bool
	if len(f.LinksFrom) > 0 {
		allowedFromTargets = loadOutgoingTargetsScan(store, buckets, f.LinksFrom, view)
		if len(allowedFromTargets) == 0 {
			return []QueryItem{}, 0, nil
		}
	}
	eligible := make([]index.SourceStat, 0, len(buckets))
	for _, b := range buckets {
		if bucketEligible(b, f) {
			eligible = append(eligible, b)
		}
	}
	if len(eligible) == 0 {
		return []QueryItem{}, 0, nil
	}
	compiled := compileScanClauses(f.Clauses)
	spec := buildSnippetSpec(f.Clauses)
	var scanned atomic.Int64
	var hasExact atomic.Bool
	var res bucketWorkerResult
	if len(eligible) == 1 {
		if err := scanOneBucket(store, eligible[0], f, compiled, spec, view, allowedFromTargets, &res, &hasExact, &scanned); err != nil {
			return nil, 0, err
		}
	} else {
		res, err = scanBucketsParallel(store, eligible, f, compiled, spec, view, allowedFromTargets, &hasExact, &scanned)
		if err != nil {
			return nil, 0, err
		}
	}
	matches := res.exact
	total := res.exactCount
	relaxOR := false
	if total == 0 && res.partialCount > 0 {
		matches = res.partial
		total = res.partialCount
		relaxOR = true
	}
	sortScoredHits(matches, relaxOR, len(f.Clauses) > 0)
	limit := len(matches)
	if f.Limit > 0 && f.Limit < limit {
		limit = f.Limit
	}
	items := make([]QueryItem, limit)
	for i := range limit {
		if matches[i].rec != nil {
			finalizeHitItem(&matches[i].item, *matches[i].rec, f.Clauses, spec)
			matches[i].rec = nil
		}
		items[i] = matches[i].item
	}
	return items, total, nil
}

func sortScoredHits(matches []scoredHit, relaxOR, hasClauses bool) {
	slices.SortFunc(matches, func(a, b scoredHit) int {
		if relaxOR && a.matchedClauses != b.matchedClauses {
			if a.matchedClauses > b.matchedClauses {
				return -1
			}
			return 1
		}
		switch {
		case lessScoredHit(a, b, hasClauses):
			return -1
		case lessScoredHit(b, a, hasClauses):
			return 1
		default:
			return 0
		}
	})
}

func pruneScoredHits(hits *[]scoredHit, limit int, relaxOR, hasClauses bool) {
	if limit <= 0 || limit > math.MaxInt/2 || len(*hits) < max(2*limit, 64) {
		return
	}
	sortScoredHits(*hits, relaxOR, hasClauses)
	clear((*hits)[limit:])
	*hits = (*hits)[:limit]
}

func minimalSnippetRecord(rec model.Record) *model.Record {
	return &model.Record{
		Kind:        rec.Kind,
		Ref:         rec.Ref,
		Title:       rec.Title,
		Description: rec.Description,
		Text:        rec.Text,
		Headings:    rec.Headings,
		Tasks:       rec.Tasks,
	}
}

func finalizeHitItem(item *QueryItem, rec model.Record, clauses []index.QueryClause, spec snippetSpec) {
	if len(clauses) == 0 {
		return
	}
	if rec.Kind == "note" {
		anchor, secBytes, extra := scanNoteSections(rec, clauses)
		item.Anchor = anchor
		item.SectionBytes = secBytes
		if anchor != "" && len(extra) > 0 {
			item.Anchors = append([]string{anchor}, extra...)
		} else {
			item.Anchors = nil
		}
		if anchor == "" {
			item.SectionBytes = 0
		}
	}
	item.Snippet = buildScanSnippetWithSpec(rec, spec, 240)
}

func scanBucketsParallel(
	store *fsx.Store,
	eligible []index.SourceStat,
	f index.SearchFilter,
	compiled []scanClause,
	spec snippetSpec,
	view *config.ViewSpec,
	allowedFromTargets map[string]bool,
	hasExact *atomic.Bool,
	scanned *atomic.Int64,
) (bucketWorkerResult, error) {
	jobs := make(chan int, len(eligible))
	for i := range eligible {
		jobs <- i
	}
	close(jobs)
	workers := min(max(1, runtime.GOMAXPROCS(0)), 8, len(eligible))
	results := make([]bucketWorkerResult, workers)
	var wg sync.WaitGroup
	for w := range workers {
		wg.Go(func() {
			var res bucketWorkerResult
			for idx := range jobs {
				if err := scanOneBucket(store, eligible[idx], f, compiled, spec, view, allowedFromTargets, &res, hasExact, scanned); err != nil {
					res.err = err
					break
				}
				if hasExact.Load() && len(res.partial) > 0 {
					clear(res.partial)
					res.partial = nil
				}
			}
			results[w] = res
		})
	}
	wg.Wait()
	var merged bucketWorkerResult
	exactLen := 0
	partialLen := 0
	for _, r := range results {
		if r.err != nil {
			return bucketWorkerResult{}, r.err
		}
		merged.exactCount += r.exactCount
		merged.partialCount += r.partialCount
		exactLen += len(r.exact)
		partialLen += len(r.partial)
	}
	if merged.exactCount > 0 {
		merged.exact = make([]scoredHit, 0, exactLen)
		for _, r := range results {
			merged.exact = append(merged.exact, r.exact...)
		}
		merged.partialCount = 0
		return merged, nil
	}
	merged.partial = make([]scoredHit, 0, partialLen)
	for _, r := range results {
		merged.partial = append(merged.partial, r.partial...)
	}
	return merged, nil
}

func scanOneBucket(
	store *fsx.Store,
	b index.SourceStat,
	f index.SearchFilter,
	compiled []scanClause,
	spec snippetSpec,
	view *config.ViewSpec,
	allowedFromTargets map[string]bool,
	res *bucketWorkerResult,
	hasExact *atomic.Bool,
	scanned *atomic.Int64,
) error {
	file, _, err := fsx.OpenRegularNoFollow(store.Root(), b.Rel, true)
	if err != nil {
		if fsx.IsNotExist(err) {
			return nil
		}
		return err
	}
	defer func() { _ = file.Close() }()
	multiClause := len(compiled) > 1
	hasClauses := len(f.Clauses) > 0
	deferFinalize := f.Limit > 0
	return fsx.ScanJSONLLines(file, model.MaxFile, func(_ int64, line []byte) error {
		if scanned.Add(1) > model.MaxTotalFiles {
			return model.NewRuntimeError("too_many_records", "scan exceeded 1,000,000 records", nil)
		}
		trimmed := bytes.TrimSpace(line)
		if len(trimmed) == 0 {
			return nil
		}
		var rec model.Record
		if err := json.Unmarshal(trimmed, &rec); err != nil {
			return nil //nolint:nilerr // tolerate isolated bad lines during fallback scan
		}
		matchedClauses, score, ok := matchRecordScan(rec, f, compiled, view, allowedFromTargets)
		if !ok {
			return nil
		}
		isPartial := multiClause && matchedClauses < len(compiled)
		if isPartial && hasExact.Load() {
			return nil
		}
		item := recordToQueryItem(rec, score, "", 0, nil)
		var deferred *model.Record
		if deferFinalize && hasClauses {
			deferred = minimalSnippetRecord(rec)
		} else if hasClauses {
			finalizeHitItem(&item, rec, f.Clauses, spec)
		}
		hit := scoredHit{item: item, sortTS: model.TSKey(rec.EffectiveTS(), false), matchedClauses: matchedClauses, rec: deferred}
		if isPartial {
			res.partialCount++
			res.partial = append(res.partial, hit)
			pruneScoredHits(&res.partial, f.Limit, true, hasClauses)
			return nil
		}
		if multiClause {
			hasExact.Store(true)
		}
		res.exactCount++
		res.exact = append(res.exact, hit)
		pruneScoredHits(&res.exact, f.Limit, false, hasClauses)
		return nil
	})
}

func lessScoredHit(a, b scoredHit, hasClauses bool) bool {
	if hasClauses && a.item.Score != b.item.Score {
		return a.item.Score > b.item.Score
	}
	if !hasClauses && a.item.Kind != b.item.Kind {
		return a.item.Kind == "note"
	}
	if a.sortTS != b.sortTS {
		return a.sortTS > b.sortTS
	}
	return a.item.Ref < b.item.Ref
}

func bucketEligible(b index.SourceStat, f index.SearchFilter) bool {
	if f.Kind == "note" && b.Source != "_notes" {
		return false
	}
	if f.Kind == "memory" && b.Source == "_notes" {
		return false
	}
	if slices.Contains(f.ExcludeSources, b.Source) {
		return false
	}
	if len(f.Sources) == 0 && len(f.NotePrefixes) == 0 {
		return true
	}
	if b.Source == "_notes" {
		return len(f.NotePrefixes) > 0 || slices.ContainsFunc(f.Sources, model.IsNoteDir)
	}
	return slices.Contains(f.Sources, b.Source)
}

func matchRecordScan(rec model.Record, f index.SearchFilter, compiled []scanClause, view *config.ViewSpec, allowedFromTargets map[string]bool) (matchedClauses int, score float64, ok bool) {
	if !matchesRecordFilters(rec, f, view, allowedFromTargets) {
		return 0, 0, false
	}
	if len(compiled) == 0 {
		return 0, 0, true
	}
	matchedClauses, score = scoreRecordScan(rec, compiled)
	if matchedClauses == 0 {
		return 0, 0, false
	}
	return matchedClauses, score, true
}

func matchesRecordFilters(rec model.Record, f index.SearchFilter, view *config.ViewSpec, allowedFromTargets map[string]bool) bool {
	if view != nil && !view.AllowsRecord(rec) {
		return false
	}
	if f.Kind != "" && rec.Kind != f.Kind {
		return false
	}
	if slices.Contains(f.ExcludeSources, rec.Source) {
		return false
	}
	if !matchesScopeScan(rec.Ref, rec.Source, rec.Kind, f) {
		return false
	}
	if f.Type != "" && rec.Type != f.Type {
		return false
	}
	if f.Status != "" {
		if rec.Status != f.Status {
			return false
		}
	} else if f.ExcludeClosedActions && rec.Kind == "note" && rec.Source == "actions" && (rec.Status == "done" || rec.Status == "cancelled") {
		return false
	}
	if f.Tag != "" && !slices.Contains(rec.Tags, f.Tag) {
		return false
	}
	sortTS := model.TSKey(rec.EffectiveTS(), false)
	if (f.SinceKey != "" && (sortTS == "" || sortTS < f.SinceKey)) || (f.UntilKey != "" && (sortTS == "" || sortTS > f.UntilKey)) {
		return false
	}
	return matchesLinksScan(rec, f.LinksTo, allowedFromTargets)
}

func loadOutgoingTargetsScan(store *fsx.Store, buckets []index.SourceStat, linksFrom []string, view *config.ViewSpec) map[string]bool {
	fromSet := make(map[string]bool, len(linksFrom))
	for _, srcRef := range linksFrom {
		fromSet[srcRef] = true
	}
	targets := map[string]bool{}
	for _, b := range buckets {
		collectOutgoingFromBucket(store, b, fromSet, view, targets)
	}
	return targets
}

func collectOutgoingFromBucket(store *fsx.Store, b index.SourceStat, fromSet map[string]bool, view *config.ViewSpec, targets map[string]bool) {
	file, _, err := fsx.OpenRegularNoFollow(store.Root(), b.Rel, true)
	if err != nil {
		return
	}
	defer func() { _ = file.Close() }()
	_ = fsx.ScanJSONLLines(file, model.MaxFile, func(_ int64, line []byte) error {
		trimmed := bytes.TrimSpace(line)
		if len(trimmed) == 0 {
			return nil
		}
		var rec model.Record
		if err := json.Unmarshal(trimmed, &rec); err != nil {
			return nil //nolint:nilerr // tolerate isolated bad lines during fallback scan
		}
		if (view != nil && !view.AllowsRecord(rec)) || !fromSet[rec.Ref] {
			return nil
		}
		for _, lk := range rec.Links {
			if lk.To != "" {
				targets[lk.To] = true
			}
		}
		return nil
	})
}

func matchesScopeScan(ref, src, kind string, f index.SearchFilter) bool {
	if len(f.Sources) == 0 && len(f.NotePrefixes) == 0 {
		return true
	}
	if slices.Contains(f.Sources, src) {
		return true
	}
	if kind == "note" {
		for _, pfx := range f.NotePrefixes {
			if ref == pfx || ref == pfx+".md" || strings.HasPrefix(ref, pfx+"/") {
				return true
			}
		}
	}
	return false
}

func matchesLinksScan(rec model.Record, linksTo []string, allowedFromTargets map[string]bool) bool {
	if len(linksTo) > 0 {
		found := false
		for _, lk := range rec.Links {
			if slices.Contains(linksTo, lk.To) {
				found = true
				break
			}
		}
		if !found {
			return false
		}
	}
	if allowedFromTargets != nil {
		return allowedFromTargets[rec.Ref]
	}
	return true
}

type tokenizedField struct {
	weight float64
	words  []string
	set    map[string]bool
	joined string
}

func tokenizeFolded(s string) []string {
	folded := model.FoldASCII(s)
	return strings.FieldsFunc(folded, func(r rune) bool {
		return !unicode.IsLetter(r) && !unicode.IsNumber(r)
	})
}

func makeTokenizedField(raw string, weight float64) tokenizedField {
	return makeTokenizedFieldFromFolded(model.FoldASCII(raw), weight)
}

func makeTokenizedFieldFromFolded(folded string, weight float64) tokenizedField {
	words := strings.FieldsFunc(folded, func(r rune) bool {
		return !unicode.IsLetter(r) && !unicode.IsNumber(r)
	})
	set := make(map[string]bool, len(words))
	for _, w := range words {
		set[w] = true
	}
	return tokenizedField{
		weight: weight,
		words:  words,
		set:    set,
		joined: " " + strings.Join(words, " ") + " ",
	}
}

func (tf tokenizedField) matches(c index.QueryClause, toks []string) bool {
	if len(toks) == 0 {
		return false
	}
	if c.Phrase || len(toks) > 1 {
		return strings.Contains(tf.joined, " "+strings.Join(toks, " ")+" ")
	}
	tok := toks[0]
	if c.Prefix {
		return slices.ContainsFunc(tf.words, func(w string) bool { return strings.HasPrefix(w, tok) })
	}
	return tf.set[tok]
}

func (tf tokenizedField) matchesParsed(sc scanClause) bool {
	if len(sc.toks) == 0 {
		return false
	}
	if sc.phraseNeedle != "" {
		return strings.Contains(tf.joined, sc.phraseNeedle)
	}
	tok := sc.toks[0]
	if sc.clause.Prefix {
		return slices.ContainsFunc(tf.words, func(w string) bool { return strings.HasPrefix(w, tok) })
	}
	return tf.set[tok]
}

func containsAllSubstrings(haystack string, toks []string) bool {
	for _, tok := range toks {
		if !strings.Contains(haystack, tok) {
			return false
		}
	}
	return true
}

func buildScanFields(rec model.Record) [6]string {
	var raw [6]string
	raw[0] = rec.Title
	raw[1] = rec.Description
	if len(rec.Tags) > 0 {
		raw[2] = strings.Join(rec.Tags, " ")
	}
	if aliases := rec.CombinedAliases(); len(aliases) > 0 {
		raw[3] = strings.Join(aliases, " ")
	}
	raw[4] = rec.Ref
	raw[5] = rec.Text
	return raw
}

func scoreRecordScan(rec model.Record, clauses []scanClause) (matchedClauses int, score float64) {
	if len(clauses) == 0 {
		return 0, 0
	}
	raw := buildScanFields(rec)
	weights := [6]float64{10.0, 5.0, 3.0, 4.0, 2.0, 1.0}
	var folded [6]string
	var foldedDone [6]bool
	var tokFields [6]tokenizedField
	var tokDone [6]bool
	total := 0.0
	for _, sc := range clauses {
		clauseScore := 0.0
		matched := false
		for i := range raw {
			if raw[i] == "" {
				continue
			}
			if !foldedDone[i] {
				folded[i] = model.FoldASCII(raw[i])
				foldedDone[i] = true
			}
			if !containsAllSubstrings(folded[i], sc.toks) {
				continue
			}
			if !tokDone[i] {
				tokFields[i] = makeTokenizedFieldFromFolded(folded[i], weights[i])
				tokDone[i] = true
			}
			if tokFields[i].matchesParsed(sc) {
				clauseScore += weights[i]
				matched = true
			}
		}
		if matched {
			matchedClauses++
			total += clauseScore
		}
	}
	if matchedClauses == 0 {
		return 0, 0
	}
	if rec.Kind == "note" {
		total *= index.NoteBoost
	}
	return matchedClauses, math.Round(total*10000) / 10000
}
