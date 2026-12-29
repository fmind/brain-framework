// Package eval runs deterministic, in-process retrieval evaluation suites
// (evals/cases.yaml) with optional view exports and baseline regression tracking.
package eval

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

	"github.com/fmind/brain-framework/v45/internal/config"
	"github.com/fmind/brain-framework/v45/internal/fsx"
	"github.com/fmind/brain-framework/v45/internal/index"
	"github.com/fmind/brain-framework/v45/internal/model"
	"github.com/fmind/brain-framework/v45/internal/records"
	"github.com/fmind/brain-framework/v45/internal/retrieve"
)

// Run executes deterministic retrieval evaluation cases strictly in-process (zero subprocess forks).
func Run(ctx context.Context, store *fsx.Store, cfg *config.Config, opts Options) (Result, error) {
	if opts.UpdateBaseline && strings.TrimSpace(opts.BaselinePath) == "" {
		return Result{}, model.NewUsageError("--update-baseline requires --baseline PATH")
	}
	relFile := opts.File
	if relFile == "" {
		relFile = DefaultFile
	}
	cases, err := LoadCases(store, relFile)
	if err != nil {
		return Result{}, err
	}
	var baselineTarget baselineTarget
	var prevBaseline *Result
	if strings.TrimSpace(opts.BaselinePath) != "" {
		baselineTarget, err = resolveBaselinePath(store, opts.BaselinePath)
		if err != nil {
			return Result{}, err
		}
		prevBaseline, err = loadBaseline(baselineTarget)
		if err != nil {
			return Result{}, err
		}
	}
	workers := opts.Workers
	if workers <= 0 {
		workers = DefaultWorkers
	}

	exports, cleanup, err := prepareViewExports(ctx, store, cfg, opts.Version, cases)
	if err != nil {
		return Result{}, err
	}
	defer cleanup()

	primaryFirstRdr := index.OpenReader(ctx, store)
	defer func() { _ = primaryFirstRdr.Close() }()
	primarySess := retrieve.NewSession(store, cfg, primaryFirstRdr)

	results := runWorkers(ctx, store, cfg, cases, workers, primaryFirstRdr, primarySess, exports, opts.AllowMissingMemories)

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
	out := Result{
		OK:      failed == 0,
		Brain:   cfg.Name,
		Root:    store.RootPath(),
		File:    filepath.ToSlash(relFile),
		Passed:  passed,
		Failed:  failed,
		Skipped: skipped,
		Total:   len(results),
		MRR:     computeMRR(results),
		Cases:   results,
	}
	if strings.TrimSpace(opts.BaselinePath) != "" {
		diff := compareBaseline(out, prevBaseline, baselineTarget.display)
		if opts.UpdateBaseline && out.OK && len(diff.RankDrops) == 0 && !diff.MRRDropped {
			if err := saveBaseline(baselineTarget, out); err != nil {
				return Result{}, err
			}
			diff.Updated = true
		}
		out.Baseline = diff
	}
	return out, nil
}

type exportedBrain struct {
	store    *fsx.Store
	cfg      *config.Config
	sess     *retrieve.Session
	firstRdr *index.Reader
}

func runWorkers(
	ctx context.Context,
	store *fsx.Store,
	cfg *config.Config,
	cases []Case,
	workers int,
	primaryFirstRdr *index.Reader,
	primarySess *retrieve.Session,
	exports map[string]*exportedBrain,
	allowMissing bool,
) []CaseResult {
	results := make([]CaseResult, len(cases))
	workerCount := min(workers, len(cases))
	jobs := make(chan int, len(cases))
	for i := range cases {
		jobs <- i
	}
	close(jobs)
	var wg sync.WaitGroup
	for workerID := range workerCount {
		wg.Go(func() {
			workerRdrs := workerReaders{
				primaryStore:    store,
				primaryFirstRdr: primaryFirstRdr,
				exports:         exports,
				reuseFirst:      workerID == 0,
			}
			defer workerRdrs.close()
			for idx := range jobs {
				results[idx] = dispatchCase(ctx, store, cfg, cases[idx], primarySess, exports, &workerRdrs, allowMissing)
			}
		})
	}
	wg.Wait()
	return results
}

func dispatchCase(
	ctx context.Context,
	store *fsx.Store,
	cfg *config.Config,
	tc Case,
	primarySess *retrieve.Session,
	exports map[string]*exportedBrain,
	workerRdrs *workerReaders,
	allowMissing bool,
) CaseResult {
	if tc.ExportView != "" {
		eb := exports[tc.ExportView]
		return runOneCase(ctx, eb.store, eb.cfg, tc, eb.sess, workerRdrs.forView(ctx, tc.ExportView, eb), allowMissing)
	}
	return runOneCase(ctx, store, cfg, tc, primarySess, workerRdrs.forPrimary(ctx), allowMissing)
}

type workerReaders struct {
	primaryStore    *fsx.Store
	primaryFirstRdr *index.Reader
	exports         map[string]*exportedBrain
	reuseFirst      bool
	primary         *index.Reader
	byView          map[string]*index.Reader
	owned           []*index.Reader
}

func (w *workerReaders) forPrimary(ctx context.Context) *index.Reader {
	if w.primary != nil {
		return w.primary
	}
	if w.reuseFirst && w.primaryFirstRdr != nil {
		w.primary = w.primaryFirstRdr
		return w.primary
	}
	rdr := index.OpenReader(ctx, w.primaryStore)
	w.primary = rdr
	w.owned = append(w.owned, rdr)
	return rdr
}

func (w *workerReaders) forView(ctx context.Context, name string, eb *exportedBrain) *index.Reader {
	if rdr, ok := w.byView[name]; ok {
		return rdr
	}
	if w.byView == nil {
		w.byView = make(map[string]*index.Reader, len(w.exports))
	}
	if w.reuseFirst && eb.firstRdr != nil {
		w.byView[name] = eb.firstRdr
		return eb.firstRdr
	}
	rdr := index.OpenReader(ctx, eb.store)
	w.byView[name] = rdr
	w.owned = append(w.owned, rdr)
	return rdr
}

func (w *workerReaders) close() {
	for _, rdr := range w.owned {
		_ = rdr.Close()
	}
}

func prepareViewExports(ctx context.Context, store *fsx.Store, cfg *config.Config, version string, cases []Case) (map[string]*exportedBrain, func(), error) {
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
	exports := make(map[string]*exportedBrain, len(names))
	cleanup := func() {
		for _, eb := range exports {
			if eb.firstRdr != nil {
				_ = eb.firstRdr.Close()
			}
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
			SkipLock: true,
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
		erdr := index.OpenReader(ctx, es)
		exports[name] = &exportedBrain{
			store:    es,
			cfg:      ecfg,
			sess:     retrieve.NewSession(es, ecfg, erdr),
			firstRdr: erdr,
		}
	}
	return exports, cleanup, nil
}

func runOneCase(
	ctx context.Context,
	store *fsx.Store,
	cfg *config.Config,
	tc Case,
	sess *retrieve.Session,
	rdr *index.Reader,
	allowMissing bool,
) CaseResult {
	if allowMissing {
		if reason := missingMemoryReason(store, cfg, tc); reason != "" {
			return CaseResult{
				Name:       tc.Name,
				Engine:     tc.Engine,
				OK:         true,
				Skipped:    true,
				SkipReason: reason,
			}
		}
	}
	if tc.Engine == "read" {
		return evalReadCase(ctx, cfg, tc, sess, rdr)
	}
	return evalQueryCase(ctx, cfg, tc, sess, rdr)
}

func missingMemoryReason(store *fsx.Store, cfg *config.Config, tc Case) string {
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
	src, _, hasColon := strings.Cut(strings.TrimPrefix(tc.Target, "/"), ":")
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

func evalReadCase(ctx context.Context, cfg *config.Config, tc Case, sess *retrieve.Session, rdr *index.Reader) CaseResult {
	var view *config.ViewSpec
	if tc.View != "" {
		resolved, err := config.ResolveView(cfg, tc.View, "")
		if err != nil {
			return errorResult(tc, false, err)
		}
		view = resolved
	}
	env, err := sess.ReadOne(ctx, rdr, retrieve.ReadOptions{
		Targets: []string{tc.Target},
		Format:  "json",
		View:    view,
	}, tc.Target)
	if err != nil {
		return errorResult(tc, false, err)
	}
	if tc.ExpectError != "" {
		return CaseResult{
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
	return scoreCase(tc, false, refs, sources, blob, len(refs), reasons)
}

func evalQueryCase(ctx context.Context, cfg *config.Config, tc Case, sess *retrieve.Session, rdr *index.Reader) CaseResult {
	scored := tc.Query != "" && len(tc.ExpectRefs) > 0 && tc.ExpectError == ""
	var view *config.ViewSpec
	if tc.View != "" {
		resolved, err := config.ResolveView(cfg, tc.View, "")
		if err != nil {
			return errorResult(tc, scored, err)
		}
		view = resolved
	}
	res, err := sess.Query(ctx, rdr, retrieve.QueryOptions{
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
		return errorResult(tc, scored, err)
	}
	if tc.ExpectError != "" {
		return CaseResult{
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
	haystack := itemsHaystack(res.Items, tc.ExpectRefs)
	return scoreCase(tc, scored, refs, sources, haystack, res.Count, reasons)
}

func itemsHaystack(items []retrieve.QueryItem, expectRefs []string) string {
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

func scoreCase(
	tc Case,
	scored bool,
	refs []string,
	sources map[string]bool,
	haystack string,
	count int,
	reasons []string,
) CaseResult {
	ranks := matchRanks(tc, refs, &reasons)
	checkBounds(tc, count, &reasons)
	checkContent(tc, sources, haystack, &reasons)
	out := CaseResult{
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

func matchRanks(tc Case, refs []string, reasons *[]string) map[string]int {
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
	limitRank := DefaultMaxRank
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

func checkBounds(tc Case, count int, reasons *[]string) {
	if tc.MinCount != nil && count < *tc.MinCount {
		*reasons = append(*reasons, fmt.Sprintf("count %d < min_count %d", count, *tc.MinCount))
	}
	if tc.MaxCount != nil && count > *tc.MaxCount {
		*reasons = append(*reasons, fmt.Sprintf("count %d > max_count %d", count, *tc.MaxCount))
	}
}

func checkContent(tc Case, sources map[string]bool, haystack string, reasons *[]string) {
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

func errorResult(tc Case, scored bool, err error) CaseResult {
	if tc.ExpectError != "" && strings.Contains(err.Error(), tc.ExpectError) {
		return CaseResult{Name: tc.Name, Engine: tc.Engine, OK: true}
	}
	return CaseResult{
		Name:   tc.Name,
		Engine: tc.Engine,
		OK:     false,
		Scored: scored,
		Reason: err.Error(),
	}
}

func computeMRR(results []CaseResult) float64 {
	var sum float64
	count := 0
	for _, r := range results {
		if r.Skipped || !r.Scored {
			continue
		}
		count++
		sum += reciprocalRank(r)
	}
	if count == 0 {
		return 0
	}
	return math.Round((sum/float64(count))*10000) / 10000
}
