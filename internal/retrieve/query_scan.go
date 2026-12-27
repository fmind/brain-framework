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

	"github.com/fmind/brain-framework/v43/internal/config"
	"github.com/fmind/brain-framework/v43/internal/fsx"
	"github.com/fmind/brain-framework/v43/internal/index"
	"github.com/fmind/brain-framework/v43/internal/model"
)

type scoredHit struct {
	item   QueryItem
	sortTS string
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
	out := make([]scanClause, 0, len(clauses))
	for _, c := range clauses {
		toks := tokenizeFolded(c.Text)
		if len(toks) == 0 {
			continue
		}
		needle := ""
		if c.Phrase || len(toks) > 1 {
			needle = " " + strings.Join(toks, " ") + " "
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
	var scanned atomic.Int64
	var matches []scoredHit
	if len(eligible) == 1 {
		if err := scanOneBucket(store, eligible[0], f, compiled, view, allowedFromTargets, &matches, &scanned); err != nil {
			return nil, 0, err
		}
	} else {
		matches, err = scanBucketsParallel(store, eligible, f, compiled, view, allowedFromTargets, &scanned)
		if err != nil {
			return nil, 0, err
		}
	}
	slices.SortFunc(matches, func(a, b scoredHit) int {
		switch {
		case lessScoredHit(a, b, len(f.Clauses) > 0):
			return -1
		case lessScoredHit(b, a, len(f.Clauses) > 0):
			return 1
		default:
			return 0
		}
	})
	total := len(matches)
	limit := total
	if f.Limit > 0 && f.Limit < limit {
		limit = f.Limit
	}
	items := make([]QueryItem, limit)
	for i := range limit {
		items[i] = matches[i].item
	}
	return items, total, nil
}

func scanBucketsParallel(
	store *fsx.Store,
	eligible []index.SourceStat,
	f index.SearchFilter,
	compiled []scanClause,
	view *config.ViewSpec,
	allowedFromTargets map[string]bool,
	scanned *atomic.Int64,
) ([]scoredHit, error) {
	bucketMatches := make([][]scoredHit, len(eligible))
	bucketErrs := make([]error, len(eligible))
	jobs := make(chan int, len(eligible))
	for i := range eligible {
		jobs <- i
	}
	close(jobs)
	workers := min(max(1, runtime.GOMAXPROCS(0)), 8, len(eligible))
	var wg sync.WaitGroup
	for range workers {
		wg.Go(func() {
			for idx := range jobs {
				var local []scoredHit
				bucketErrs[idx] = scanOneBucket(store, eligible[idx], f, compiled, view, allowedFromTargets, &local, scanned)
				bucketMatches[idx] = local
			}
		})
	}
	wg.Wait()
	totalHits := 0
	for i, err := range bucketErrs {
		if err != nil {
			return nil, err
		}
		totalHits += len(bucketMatches[i])
	}
	matches := make([]scoredHit, 0, totalHits)
	for _, local := range bucketMatches {
		matches = append(matches, local...)
	}
	return matches, nil
}

func scanOneBucket(store *fsx.Store, b index.SourceStat, f index.SearchFilter, compiled []scanClause, view *config.ViewSpec, allowedFromTargets map[string]bool, matches *[]scoredHit, scanned *atomic.Int64) error {
	file, _, err := fsx.OpenRegularNoFollow(store.Root(), b.Rel, true)
	if err != nil {
		if fsx.IsNotExist(err) {
			return nil
		}
		return err
	}
	defer func() { _ = file.Close() }()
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
		score, ok := matchRecordScan(rec, f, compiled, view, allowedFromTargets)
		if !ok {
			return nil
		}
		var anchor string
		var secBytes int
		var extra []string
		if len(f.Clauses) > 0 && rec.Kind == "note" {
			anchor, secBytes, extra = scanNoteSections(rec, f.Clauses)
		}
		item := recordToQueryItem(rec, score, anchor, secBytes, extra)
		if len(f.Clauses) > 0 {
			item.Snippet = buildScanSnippet(rec, f.Clauses, 240)
		}
		*matches = append(*matches, scoredHit{item: item, sortTS: model.TSKey(rec.EffectiveTS(), false)})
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

func matchRecordScan(rec model.Record, f index.SearchFilter, compiled []scanClause, view *config.ViewSpec, allowedFromTargets map[string]bool) (float64, bool) {
	if view != nil && !view.AllowsRecord(rec) {
		return 0, false
	}
	if f.Kind != "" && rec.Kind != f.Kind {
		return 0, false
	}
	if slices.Contains(f.ExcludeSources, rec.Source) {
		return 0, false
	}
	if !matchesScopeScan(rec.Ref, rec.Source, rec.Kind, f) {
		return 0, false
	}
	if f.Type != "" && rec.Type != f.Type {
		return 0, false
	}
	if f.Status != "" {
		if rec.Status != f.Status {
			return 0, false
		}
	} else if f.ExcludeClosedActions && rec.Kind == "note" && rec.Source == "actions" && (rec.Status == "done" || rec.Status == "cancelled") {
		return 0, false
	}
	if f.Tag != "" && !slices.Contains(rec.Tags, f.Tag) {
		return 0, false
	}
	sortTS := model.TSKey(rec.EffectiveTS(), false)
	if (f.SinceKey != "" && (sortTS == "" || sortTS < f.SinceKey)) || (f.UntilKey != "" && (sortTS == "" || sortTS > f.UntilKey)) {
		return 0, false
	}
	if !matchesLinksScan(rec, f.LinksTo, allowedFromTargets) {
		return 0, false
	}
	if len(f.Clauses) == 0 {
		return 0, true
	}
	return scoreRecordScan(rec, compiled)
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

func scoreRecordScan(rec model.Record, clauses []scanClause) (float64, bool) {
	if len(clauses) == 0 {
		return 0, true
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
		if !matched {
			return 0, false
		}
		total += clauseScore
	}
	if rec.Kind == "note" {
		total *= index.NoteBoost
	}
	return math.Round(total*10000) / 10000, true
}
