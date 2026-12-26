package retrieve

import (
	"context"
	"encoding/json/v2"
	"fmt"
	"math"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"

	"github.com/fmind/brain-framework/v42/internal/config"
	"github.com/fmind/brain-framework/v42/internal/fsx"
	"github.com/fmind/brain-framework/v42/internal/model"
	"github.com/fmind/brain-framework/v42/internal/records"
)

const (
	// DefaultEvalFile is the default brain-relative path for retrieval evaluation cases.
	DefaultEvalFile = "evals/cases.yaml"
	// DefaultEvalWorkers bounds concurrent in-process evaluation workers.
	DefaultEvalWorkers = 8
	// DefaultEvalQueryLimit caps results inspected per eval query case when limit is omitted.
	DefaultEvalQueryLimit = 100
	// DefaultEvalMaxRank caps acceptable rank for lexical query cases asserting expect_refs.
	DefaultEvalMaxRank = 10
)

var allowedEvalCaseKeys = map[string]bool{
	"name":           true,
	"engine":         true,
	"query":          true,
	"kind":           true,
	"scope":          true,
	"scopes":         true,
	"type":           true,
	"status":         true,
	"tag":            true,
	"since":          true,
	"until":          true,
	"links_to":       true,
	"links_from":     true,
	"exclude":        true,
	"all_sources":    true,
	"all_statuses":   true,
	"limit":          true,
	"view":           true,
	"export_view":    true,
	"expect_refs":    true,
	"expect_text":    true,
	"expect_sources": true,
	"forbid_sources": true,
	"expect_engine":  true,
	"expect_kind":    true,
	"expect_anchor":  true,
	"expect_error":   true,
	"min_count":      true,
	"max_count":      true,
	"max_rank":       true,
}

// EvalOptions configures in-process bf eval execution.
type EvalOptions struct {
	File                 string
	AllowMissingMemories bool
	Workers              int
	Version              string
}

// EvalCase describes one deterministic retrieval assertion from evals/cases.yaml.
type EvalCase struct {
	Name          string
	Engine        string // "query" or "read"
	Query         string
	Kind          string
	Scopes        []string
	Type          string
	Status        string
	Tag           string
	Since         string
	Until         string
	LinksTo       string
	LinksFrom     string
	Exclude       []string
	AllSources    bool
	AllStatuses   bool
	Limit         int
	View          string
	ExportView    string
	ExpectRefs    []string
	ExpectText    []string
	ExpectSources []string
	ForbidSources []string
	ExpectEngine  string
	ExpectKind    string
	ExpectAnchor  string
	ExpectError   string
	MinCount      *int
	MaxCount      *int
	MaxRank       *int
}

// EvalCaseResult captures the scored outcome of a single EvalCase.
type EvalCaseResult struct {
	Name       string         `json:"name"`
	Engine     string         `json:"engine"`
	OK         bool           `json:"ok"`
	Scored     bool           `json:"scored,omitzero"`
	Skipped    bool           `json:"skipped,omitzero"`
	SkipReason string         `json:"skip_reason,omitempty"`
	Count      int            `json:"count,omitzero"`
	Rank       map[string]int `json:"rank,omitempty"`
	Reason     string         `json:"reason,omitempty"`
}

// EvalResult is the top-level bf eval JSON envelope.
type EvalResult struct {
	OK      bool             `json:"ok"`
	Brain   string           `json:"brain"`
	Root    string           `json:"root"`
	File    string           `json:"file"`
	Passed  int              `json:"passed"`
	Failed  int              `json:"failed"`
	Skipped int              `json:"skipped"`
	Total   int              `json:"total"`
	MRR     float64          `json:"mrr"`
	Cases   []EvalCaseResult `json:"cases"`
}

// LoadEvalCases reads and strictly validates evaluation cases from a confined brain-relative YAML 1.2 file.
func LoadEvalCases(store *fsx.Store, relFile string) ([]EvalCase, error) {
	if relFile == "" {
		relFile = DefaultEvalFile
	}
	relFile = filepath.ToSlash(relFile)
	if err := fsx.ValidateRel(relFile); err != nil {
		return nil, model.NewUsageError(fmt.Sprintf("invalid eval file path %q: %v", relFile, err))
	}
	raw, err := fsx.ReadRegular(store.Root(), relFile, model.MaxSchema, false)
	if err != nil {
		return nil, model.NewUsageError(fmt.Sprintf("cannot read %s: %v", relFile, err))
	}
	top, err := config.ParseYAML12ObjectStrict(raw, relFile)
	if err != nil {
		return nil, model.NewUsageError(err.Error())
	}
	if len(top) != 1 {
		return nil, model.NewUsageError(relFile + " must contain only a top-level cases list")
	}
	rawCases, ok := top["cases"].([]any)
	if !ok || len(rawCases) == 0 {
		return nil, model.NewUsageError(relFile + " must contain a non-empty cases list")
	}
	out := make([]EvalCase, 0, len(rawCases))
	seen := make(map[string]bool, len(rawCases))
	for i, item := range rawCases {
		entry, ok := item.(map[string]any)
		if !ok {
			return nil, model.NewUsageError(fmt.Sprintf("%s: cases[%d] must be a mapping", relFile, i))
		}
		ec, err := parseEvalCase(entry, relFile, i, seen)
		if err != nil {
			return nil, err
		}
		out = append(out, ec)
	}
	return out, nil
}

func parseEvalCase(entry map[string]any, label string, idx int, seen map[string]bool) (EvalCase, error) {
	if err := rejectUnknownEvalKeys(entry, label, idx); err != nil {
		return EvalCase{}, err
	}
	name, err := evalReqString(entry, "name", label, idx)
	if err != nil {
		return EvalCase{}, err
	}
	if seen[name] {
		return EvalCase{}, model.NewUsageError(fmt.Sprintf("%s: duplicate case name %q", label, name))
	}
	seen[name] = true

	engine, err := evalReqString(entry, "engine", label, idx)
	if err != nil || (engine != "query" && engine != "read") {
		return EvalCase{}, model.NewUsageError(fmt.Sprintf("%s: case %q engine must be query or read", label, name))
	}
	query, err := evalOptString(entry, "query", label, name)
	if err != nil {
		return EvalCase{}, err
	}
	if engine == "read" && strings.TrimSpace(query) == "" {
		return EvalCase{}, model.NewUsageError(fmt.Sprintf("%s: case %q (read) requires non-empty query", label, name))
	}

	ec := EvalCase{Name: name, Engine: engine, Query: query, Limit: DefaultEvalQueryLimit}
	if err := fillEvalFilters(&ec, entry, label, name); err != nil {
		return EvalCase{}, err
	}
	if err := fillEvalExpectations(&ec, entry, label, name); err != nil {
		return EvalCase{}, err
	}
	return ec, nil
}

func rejectUnknownEvalKeys(entry map[string]any, label string, idx int) error {
	var unknown []string
	for k := range entry {
		if !allowedEvalCaseKeys[k] {
			unknown = append(unknown, k)
		}
	}
	if len(unknown) > 0 {
		slices.Sort(unknown)
		return model.NewUsageError(fmt.Sprintf("%s: cases[%d] unknown keys: %v", label, idx, unknown))
	}
	return nil
}

func fillEvalFilters(ec *EvalCase, entry map[string]any, label, name string) error {
	var err error
	for _, pair := range []struct {
		key string
		dst *string
	}{
		{"kind", &ec.Kind},
		{"type", &ec.Type},
		{"status", &ec.Status},
		{"tag", &ec.Tag},
		{"since", &ec.Since},
		{"until", &ec.Until},
		{"links_to", &ec.LinksTo},
		{"links_from", &ec.LinksFrom},
		{"view", &ec.View},
		{"export_view", &ec.ExportView},
	} {
		*pair.dst, err = evalOptString(entry, pair.key, label, name)
		if err != nil {
			return err
		}
	}
	singleScope, err := evalOptString(entry, "scope", label, name)
	if err != nil {
		return err
	}
	multiScopes, err := evalOptStrings(entry, "scopes", label, name)
	if err != nil {
		return err
	}
	if singleScope != "" {
		ec.Scopes = append(ec.Scopes, singleScope)
	}
	ec.Scopes = append(ec.Scopes, multiScopes...)
	if ec.Exclude, err = evalOptStrings(entry, "exclude", label, name); err != nil {
		return err
	}
	if ec.AllSources, err = evalOptBool(entry, "all_sources", label, name); err != nil {
		return err
	}
	if ec.AllStatuses, err = evalOptBool(entry, "all_statuses", label, name); err != nil {
		return err
	}
	lim, err := evalOptInt(entry, "limit", 1, label, name)
	if err != nil {
		return err
	}
	if lim != nil {
		ec.Limit = *lim
	}
	if ec.View != "" && ec.ExportView != "" {
		return model.NewUsageError(fmt.Sprintf("%s: case %q cannot set both view and export_view", label, name))
	}
	return nil
}

func fillEvalExpectations(ec *EvalCase, entry map[string]any, label, name string) error {
	var err error
	if ec.ExpectRefs, err = evalOptStrings(entry, "expect_refs", label, name); err != nil {
		return err
	}
	if ec.ExpectText, err = evalOptStrings(entry, "expect_text", label, name); err != nil {
		return err
	}
	if ec.ExpectSources, err = evalOptStrings(entry, "expect_sources", label, name); err != nil {
		return err
	}
	if ec.ForbidSources, err = evalOptStrings(entry, "forbid_sources", label, name); err != nil {
		return err
	}
	if ec.ExpectEngine, err = evalOptString(entry, "expect_engine", label, name); err != nil {
		return err
	}
	if ec.ExpectKind, err = evalOptString(entry, "expect_kind", label, name); err != nil {
		return err
	}
	if ec.ExpectAnchor, err = evalOptString(entry, "expect_anchor", label, name); err != nil {
		return err
	}
	if ec.ExpectError, err = evalOptString(entry, "expect_error", label, name); err != nil {
		return err
	}
	if ec.MinCount, err = evalOptInt(entry, "min_count", 0, label, name); err != nil {
		return err
	}
	if ec.MaxCount, err = evalOptInt(entry, "max_count", 0, label, name); err != nil {
		return err
	}
	if ec.MaxRank, err = evalOptInt(entry, "max_rank", 1, label, name); err != nil {
		return err
	}
	if ec.Engine == "query" && ec.ExpectEngine == "" && ec.ExpectError == "" {
		ec.ExpectEngine = "fts5"
	}
	return nil
}

// Eval runs deterministic retrieval evaluation cases strictly in-process (zero subprocess forks).
func Eval(ctx context.Context, store *fsx.Store, cfg *config.Config, opts EvalOptions) (EvalResult, error) {
	relFile := opts.File
	if relFile == "" {
		relFile = DefaultEvalFile
	}
	cases, err := LoadEvalCases(store, relFile)
	if err != nil {
		return EvalResult{}, err
	}
	workers := opts.Workers
	if workers <= 0 {
		workers = DefaultEvalWorkers
	}

	exports, cleanup, err := prepareEvalViewExports(ctx, store, cfg, opts.Version, cases)
	if err != nil {
		return EvalResult{}, err
	}
	defer cleanup()

	results := make([]EvalCaseResult, len(cases))
	sem := make(chan struct{}, workers)
	var wg sync.WaitGroup
	for i, tc := range cases {
		wg.Go(func() {
			sem <- struct{}{}
			defer func() { <-sem }()
			results[i] = runOneEvalCase(ctx, store, cfg, tc, exports, opts.AllowMissingMemories)
		})
	}
	wg.Wait()

	passed, failed, skipped := 0, 0, 0
	for _, r := range results {
		switch {
		case r.Skipped:
			skipped++
		case r.OK:
			passed++
		default:
			failed++
		}
	}
	return EvalResult{
		OK:      failed == 0,
		Brain:   cfg.Name,
		Root:    store.RootPath(),
		File:    filepath.ToSlash(relFile),
		Passed:  passed,
		Failed:  failed,
		Skipped: skipped,
		Total:   len(results),
		MRR:     computeEvalMRR(results),
		Cases:   results,
	}, nil
}

type exportedEvalBrain struct {
	store *fsx.Store
	cfg   *config.Config
}

func prepareEvalViewExports(ctx context.Context, store *fsx.Store, cfg *config.Config, version string, cases []EvalCase) (map[string]*exportedEvalBrain, func(), error) {
	var names []string
	seen := map[string]bool{}
	for _, tc := range cases {
		if tc.ExportView != "" && !seen[tc.ExportView] {
			seen[tc.ExportView] = true
			names = append(names, tc.ExportView)
		}
	}
	if len(names) == 0 {
		return nil, func() {}, nil
	}
	slices.Sort(names)
	tmpRoot, err := os.MkdirTemp("", "bf-eval-view-*")
	if err != nil {
		return nil, func() {}, err
	}
	exports := make(map[string]*exportedEvalBrain, len(names))
	cleanup := func() {
		for _, eb := range exports {
			if eb.store != nil {
				_ = eb.store.Close()
			}
		}
		_ = os.RemoveAll(tmpRoot)
	}
	for _, name := range names {
		dest := filepath.Join(tmpRoot, name)
		if _, err := records.ExportView(ctx, store, cfg, version, records.ExportViewOptions{
			ViewName: name,
			Dest:     dest,
		}); err != nil {
			cleanup()
			return nil, func() {}, err
		}
		es, err := fsx.OpenStore(dest)
		if err != nil {
			cleanup()
			return nil, func() {}, err
		}
		ecfg, err := config.Load(es)
		if err != nil {
			_ = es.Close()
			cleanup()
			return nil, func() {}, err
		}
		exports[name] = &exportedEvalBrain{store: es, cfg: ecfg}
	}
	return exports, cleanup, nil
}

func runOneEvalCase(
	ctx context.Context,
	store *fsx.Store,
	cfg *config.Config,
	tc EvalCase,
	exports map[string]*exportedEvalBrain,
	allowMissing bool,
) EvalCaseResult {
	targetStore, targetCfg := store, cfg
	if tc.ExportView != "" {
		eb := exports[tc.ExportView]
		targetStore, targetCfg = eb.store, eb.cfg
	}
	if allowMissing {
		if reason := evalMissingMemoryReason(targetStore, targetCfg, tc); reason != "" {
			return EvalCaseResult{
				Name:       tc.Name,
				Engine:     tc.Engine,
				OK:         true,
				Skipped:    true,
				SkipReason: reason,
			}
		}
	}
	if tc.Engine == "read" {
		return evalReadCase(ctx, targetStore, targetCfg, tc)
	}
	return evalQueryCase(ctx, targetStore, targetCfg, tc)
}

func evalMissingMemoryReason(store *fsx.Store, cfg *config.Config, tc EvalCase) string {
	if tc.ExportView != "" || tc.ExpectError != "" || tc.LinksTo != "" || tc.LinksFrom != "" {
		return ""
	}
	if tc.Engine == "query" {
		var missing []string
		for _, sc := range tc.Scopes {
			if model.IsNoteDir(sc) || strings.Contains(sc, "/") {
				return ""
			}
			ok, _ := fsx.ExistsRegular(store.Root(), "memories/"+sc+".jsonl")
			if ok {
				return ""
			}
			missing = append(missing, sc)
		}
		if len(missing) > 0 {
			return "missing memories/" + strings.Join(missing, "|") + ".jsonl"
		}
		return ""
	}
	src, _, hasColon := strings.Cut(strings.TrimPrefix(tc.Query, "/"), ":")
	if !hasColon || src == "" || strings.Contains(src, "/") || model.IsNoteDir(src) {
		return ""
	}
	if !isDeclaredMemorySource(cfg, src) {
		return ""
	}
	if ok, _ := fsx.ExistsRegular(store.Root(), "memories/"+src+".jsonl"); ok {
		return ""
	}
	return "missing memories/" + src + ".jsonl"
}

func isDeclaredMemorySource(cfg *config.Config, name string) bool {
	if _, ok := cfg.Sources[name]; ok {
		return true
	}
	if lp, ok := cfg.Loops[name]; ok && lp.Ingest != nil {
		return true
	}
	return false
}

func evalReadCase(ctx context.Context, store *fsx.Store, cfg *config.Config, tc EvalCase) EvalCaseResult {
	var view *config.ViewSpec
	if tc.View != "" {
		resolved, err := config.ResolveView(cfg, tc.View, "")
		if err != nil {
			return evalErrorResult(tc, false, err)
		}
		view = resolved
	}
	env, err := ReadOne(ctx, store, cfg, ReadOptions{
		Targets: []string{tc.Query},
		Format:  "json",
		View:    view,
	}, tc.Query)
	if err != nil {
		return evalErrorResult(tc, false, err)
	}
	if tc.ExpectError != "" {
		return EvalCaseResult{
			Name:   tc.Name,
			Engine: tc.Engine,
			OK:     false,
			Reason: fmt.Sprintf("expected error containing %q, but read succeeded", tc.ExpectError),
		}
	}
	var reasons []string
	if tc.ExpectKind != "" && env.Kind != tc.ExpectKind {
		reasons = append(reasons, fmt.Sprintf("expected kind=%q, got %q", tc.ExpectKind, env.Kind))
	}
	if tc.ExpectAnchor != "" && env.Anchor != tc.ExpectAnchor {
		reasons = append(reasons, fmt.Sprintf("expected anchor=%q, got %q", tc.ExpectAnchor, env.Anchor))
	}
	var refs []string
	if env.Ref != "" {
		refs = []string{env.Ref}
	}
	sources := map[string]bool{}
	if env.Source != "" {
		sources[env.Source] = true
	}
	blob := env.Text
	if raw, merr := json.Marshal(env); merr == nil {
		blob = env.Text + "\n" + string(raw)
	}
	return scoreEvalCase(tc, false, refs, sources, blob, len(refs), reasons)
}

func evalQueryCase(ctx context.Context, store *fsx.Store, cfg *config.Config, tc EvalCase) EvalCaseResult {
	scored := tc.Query != "" && len(tc.ExpectRefs) > 0 && tc.ExpectError == ""
	var view *config.ViewSpec
	if tc.View != "" {
		resolved, err := config.ResolveView(cfg, tc.View, "")
		if err != nil {
			return evalErrorResult(tc, scored, err)
		}
		view = resolved
	}
	res, err := Query(ctx, store, cfg, QueryOptions{
		Query:       tc.Query,
		Kind:        tc.Kind,
		Scopes:      tc.Scopes,
		Type:        tc.Type,
		Status:      tc.Status,
		Tag:         tc.Tag,
		Since:       tc.Since,
		Until:       tc.Until,
		LinksTo:     tc.LinksTo,
		LinksFrom:   tc.LinksFrom,
		Exclude:     tc.Exclude,
		AllSources:  tc.AllSources,
		AllStatuses: tc.AllStatuses,
		View:        view,
		Limit:       tc.Limit,
	})
	if err != nil {
		return evalErrorResult(tc, scored, err)
	}
	if tc.ExpectError != "" {
		return EvalCaseResult{
			Name:   tc.Name,
			Engine: tc.Engine,
			OK:     false,
			Scored: scored,
			Reason: fmt.Sprintf("expected error containing %q, but query succeeded (count=%d)", tc.ExpectError, res.Count),
		}
	}
	var reasons []string
	if tc.ExpectEngine != "" && res.Engine != tc.ExpectEngine {
		reasons = append(reasons, fmt.Sprintf("expected engine=%q, got %q", tc.ExpectEngine, res.Engine))
	}
	if res.IndexStale {
		reasons = append(reasons, "SQLite cache reported index_stale=true")
	}
	refs := make([]string, 0, len(res.Items))
	sources := make(map[string]bool, len(res.Items))
	for _, it := range res.Items {
		refs = append(refs, it.Ref)
		if it.Source != "" {
			sources[it.Source] = true
		}
	}
	haystack := evalItemsHaystack(res.Items, tc.ExpectRefs)
	return scoreEvalCase(tc, scored, refs, sources, haystack, res.Count, reasons)
}

func evalItemsHaystack(items []QueryItem, expectRefs []string) string {
	var wanted map[string]bool
	if len(expectRefs) > 0 {
		wanted = make(map[string]bool, len(expectRefs))
		for _, r := range expectRefs {
			wanted[r] = true
		}
	}
	var b strings.Builder
	for _, it := range items {
		if wanted != nil && !wanted[it.Ref] {
			continue
		}
		for _, field := range []string{it.Title, it.Description, it.Snippet} {
			if field != "" {
				b.WriteString(field)
				b.WriteByte('\n')
			}
		}
	}
	return b.String()
}

func scoreEvalCase(
	tc EvalCase,
	scored bool,
	refs []string,
	sources map[string]bool,
	haystack string,
	count int,
	reasons []string,
) EvalCaseResult {
	ranks := matchEvalRanks(tc, refs, &reasons)
	checkEvalBounds(tc, count, &reasons)
	checkEvalContent(tc, sources, haystack, &reasons)
	out := EvalCaseResult{
		Name:   tc.Name,
		Engine: tc.Engine,
		OK:     len(reasons) == 0,
		Scored: scored,
		Count:  count,
		Reason: strings.Join(reasons, "; "),
	}
	if scored && len(ranks) > 0 {
		out.Rank = ranks
	}
	return out
}

func matchEvalRanks(tc EvalCase, refs []string, reasons *[]string) map[string]int {
	ranks := map[string]int{}
	for _, want := range tc.ExpectRefs {
		if idx := slices.Index(refs, want); idx >= 0 {
			ranks[want] = idx + 1
		} else {
			*reasons = append(*reasons, "missing ref "+want)
		}
	}
	if tc.Engine != "query" || len(tc.ExpectRefs) == 0 {
		return ranks
	}
	limitRank := DefaultEvalMaxRank
	if tc.MaxRank != nil {
		limitRank = *tc.MaxRank
	}
	for _, want := range tc.ExpectRefs {
		if pos, found := ranks[want]; found && pos > limitRank {
			*reasons = append(*reasons, fmt.Sprintf("%s ranked %d > max_rank %d", want, pos, limitRank))
		}
	}
	return ranks
}

func checkEvalBounds(tc EvalCase, count int, reasons *[]string) {
	if tc.MinCount != nil && count < *tc.MinCount {
		*reasons = append(*reasons, fmt.Sprintf("count %d < min_count %d", count, *tc.MinCount))
	}
	if tc.MaxCount != nil && count > *tc.MaxCount {
		*reasons = append(*reasons, fmt.Sprintf("count %d > max_count %d", count, *tc.MaxCount))
	}
}

func checkEvalContent(tc EvalCase, sources map[string]bool, haystack string, reasons *[]string) {
	for _, needle := range tc.ExpectText {
		if !strings.Contains(haystack, needle) {
			*reasons = append(*reasons, fmt.Sprintf("missing text %q", needle))
		}
	}
	for _, src := range tc.ExpectSources {
		if !sources[src] {
			*reasons = append(*reasons, "missing source "+src)
		}
	}
	for _, src := range tc.ForbidSources {
		if sources[src] {
			*reasons = append(*reasons, fmt.Sprintf("forbidden source %s returned", src))
		}
	}
}

func evalErrorResult(tc EvalCase, scored bool, err error) EvalCaseResult {
	if tc.ExpectError != "" && strings.Contains(err.Error(), tc.ExpectError) {
		return EvalCaseResult{Name: tc.Name, Engine: tc.Engine, OK: true}
	}
	return EvalCaseResult{
		Name:   tc.Name,
		Engine: tc.Engine,
		OK:     false,
		Scored: scored,
		Reason: err.Error(),
	}
}

func computeEvalMRR(results []EvalCaseResult) float64 {
	var sum float64
	count := 0
	for _, r := range results {
		if r.Skipped || !r.Scored {
			continue
		}
		count++
		if !r.OK || len(r.Rank) == 0 {
			continue
		}
		maxPos := 0
		for _, pos := range r.Rank {
			if pos > maxPos {
				maxPos = pos
			}
		}
		if maxPos > 0 {
			sum += 1.0 / float64(maxPos)
		}
	}
	if count == 0 {
		return 0
	}
	return math.Round((sum/float64(count))*10000) / 10000
}

func evalReqString(entry map[string]any, key, label string, idx int) (string, error) {
	v, ok := entry[key].(string)
	if !ok || strings.TrimSpace(v) == "" {
		return "", model.NewUsageError(fmt.Sprintf("%s: cases[%d].%s must be a non-empty string", label, idx, key))
	}
	return v, nil
}

func evalOptString(entry map[string]any, key, label, name string) (string, error) {
	raw, ok := entry[key]
	if !ok || raw == nil {
		return "", nil
	}
	s, ok := raw.(string)
	if !ok {
		return "", model.NewUsageError(fmt.Sprintf("%s: case %q.%s must be a string", label, name, key))
	}
	return s, nil
}

func evalOptStrings(entry map[string]any, key, label, name string) ([]string, error) {
	raw, ok := entry[key]
	if !ok || raw == nil {
		return nil, nil
	}
	arr, ok := raw.([]any)
	if !ok {
		return nil, model.NewUsageError(fmt.Sprintf("%s: case %q.%s must be a list of strings", label, name, key))
	}
	out := make([]string, len(arr))
	for i, item := range arr {
		s, ok := item.(string)
		if !ok {
			return nil, model.NewUsageError(fmt.Sprintf("%s: case %q.%s[%d] must be a string", label, name, key, i))
		}
		out[i] = s
	}
	return out, nil
}

func evalOptBool(entry map[string]any, key, label, name string) (bool, error) {
	raw, ok := entry[key]
	if !ok || raw == nil {
		return false, nil
	}
	b, ok := raw.(bool)
	if !ok {
		return false, model.NewUsageError(fmt.Sprintf("%s: case %q.%s must be a boolean", label, name, key))
	}
	return b, nil
}

func evalOptInt(entry map[string]any, key string, minimum int, label, name string) (*int, error) {
	raw, ok := entry[key]
	if !ok || raw == nil {
		return nil, nil //nolint:nilnil // absent optional integer returns nil pointer
	}
	var val int
	switch n := raw.(type) {
	case int:
		val = n
	case int64:
		val = int(n)
	default:
		return nil, model.NewUsageError(fmt.Sprintf("%s: case %q.%s must be an integer >= %d", label, name, key, minimum))
	}
	if val < minimum {
		return nil, model.NewUsageError(fmt.Sprintf("%s: case %q.%s must be >= %d", label, name, key, minimum))
	}
	return &val, nil
}
