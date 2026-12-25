package retrieve

import (
	"bytes"
	"encoding/json/v2"
	"math"
	"slices"
	"sort"
	"strings"
	"unicode"

	"github.com/fmind/brain-framework/v41/internal/config"
	"github.com/fmind/brain-framework/v41/internal/fsx"
	"github.com/fmind/brain-framework/v41/internal/index"
	"github.com/fmind/brain-framework/v41/internal/model"
)

type scoredHit struct {
	item   QueryItem
	sortTS string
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
	var matches []scoredHit
	scanned := 0
	for _, b := range buckets {
		if !bucketEligible(b, f) {
			continue
		}
		if err := scanOneBucket(store, b, f, view, allowedFromTargets, &matches, &scanned); err != nil {
			return nil, 0, err
		}
	}
	sort.Slice(matches, func(i, j int) bool {
		return lessScoredHit(matches[i], matches[j], len(f.Clauses) > 0)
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

func scanOneBucket(store *fsx.Store, b index.SourceStat, f index.SearchFilter, view *config.ViewSpec, allowedFromTargets map[string]bool, matches *[]scoredHit, scanned *int) error {
	file, _, err := fsx.OpenRegularNoFollow(store.Root(), b.Rel, true)
	if err != nil {
		if fsx.IsNotExist(err) {
			return nil
		}
		return err
	}
	defer func() { _ = file.Close() }()
	return fsx.ScanJSONLLines(file, model.MaxFile, func(_ int64, line []byte) error {
		*scanned++
		if *scanned > model.MaxTotalFiles {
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
		score, ok := matchRecordScan(rec, f, view, allowedFromTargets)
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

func matchRecordScan(rec model.Record, f index.SearchFilter, view *config.ViewSpec, allowedFromTargets map[string]bool) (float64, bool) {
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
	return scoreRecordScan(rec, f.Clauses)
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
	words := tokenizeFolded(raw)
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

func scoreRecordScan(rec model.Record, clauses []index.QueryClause) (float64, bool) {
	fields := []tokenizedField{
		makeTokenizedField(rec.Title, 10.0),
		makeTokenizedField(rec.Description, 5.0),
		makeTokenizedField(strings.Join(rec.Tags, " "), 3.0),
		makeTokenizedField(strings.Join(rec.CombinedAliases(), " "), 4.0),
		makeTokenizedField(rec.Ref, 2.0),
		makeTokenizedField(rec.Text, 1.0),
	}
	total := 0.0
	for _, c := range clauses {
		toks := tokenizeFolded(c.Text)
		if len(toks) == 0 {
			continue
		}
		matched := false
		for _, fl := range fields {
			if fl.matches(c, toks) {
				total += fl.weight
				matched = true
			}
		}
		if !matched {
			return 0, false
		}
	}
	if rec.Kind == "note" {
		total *= index.NoteBoost
	}
	return math.Round(total*10000) / 10000, true
}
