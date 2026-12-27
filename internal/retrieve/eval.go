package retrieve

import (
	"context"
	"encoding/json/v2"
	"fmt"
	"io"
	"math"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"

	"github.com/fmind/brain-framework/v42/internal/config"
	"github.com/fmind/brain-framework/v42/internal/fsx"
	"github.com/fmind/brain-framework/v42/internal/index"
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
	BaselinePath         string
	UpdateBaseline       bool
}

// EvalRankDrop reports a passing scored case whose expected ref ranked worse than baseline.
type EvalRankDrop struct {
	Name     string `json:"name"`
	Ref      string `json:"ref"`
	Previous int    `json:"previous"`
	Current  int    `json:"current"`
}

// EvalBaselineDiff summarizes comparison against an optional --baseline JSON file.
type EvalBaselineDiff struct {
	Path        string         `json:"path"`
	Exists      bool           `json:"exists"`
	Updated     bool           `json:"updated,omitzero"`
	PreviousMRR float64        `json:"previous_mrr,omitzero"`
	MRRDelta    float64        `json:"mrr_delta,omitzero"`
	CommonCases int            `json:"common_cases,omitzero"`
	Regressions []string       `json:"regressions,omitempty"`
	NewFailures []string       `json:"new_failures,omitempty"`
	RankDrops   []EvalRankDrop `json:"rank_drops,omitempty"`
	MRRDropped  bool           `json:"mrr_dropped,omitzero"`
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
	OK       bool              `json:"ok"`
	Brain    string            `json:"brain"`
	Root     string            `json:"root"`
	File     string            `json:"file"`
	Passed   int               `json:"passed"`
	Failed   int               `json:"failed"`
	Skipped  int               `json:"skipped"`
	Total    int               `json:"total"`
	MRR      float64           `json:"mrr"`
	Cases    []EvalCaseResult  `json:"cases"`
	Baseline *EvalBaselineDiff `json:"baseline,omitempty"`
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
	if opts.UpdateBaseline && strings.TrimSpace(opts.BaselinePath) == "" {
		return EvalResult{}, model.NewUsageError("--update-baseline requires --baseline PATH")
	}
	relFile := opts.File
	if relFile == "" {
		relFile = DefaultEvalFile
	}
	cases, err := LoadEvalCases(store, relFile)
	if err != nil {
		return EvalResult{}, err
	}
	var baselineTarget evalBaselineTarget
	var prevBaseline *EvalResult
	if strings.TrimSpace(opts.BaselinePath) != "" {
		baselineTarget, err = resolveEvalBaselinePath(store, opts.BaselinePath)
		if err != nil {
			return EvalResult{}, err
		}
		prevBaseline, err = loadEvalBaseline(baselineTarget)
		if err != nil {
			return EvalResult{}, err
		}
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

	primaryFirstRdr := index.OpenReader(ctx, store)
	defer func() { _ = primaryFirstRdr.Close() }()
	primaryMeta := newSharedQueryMeta(store, cfg, primaryFirstRdr)

	results := runEvalWorkers(ctx, store, cfg, cases, workers, primaryFirstRdr, primaryMeta, exports, opts.AllowMissingMemories)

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
	out := EvalResult{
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
	}
	if strings.TrimSpace(opts.BaselinePath) != "" {
		diff := compareEvalBaseline(out, prevBaseline, baselineTarget.display)
		if opts.UpdateBaseline && out.OK && len(diff.RankDrops) == 0 && !diff.MRRDropped {
			if err := saveEvalBaseline(baselineTarget, out); err != nil {
				return EvalResult{}, err
			}
			diff.Updated = true
		}
		out.Baseline = diff
	}
	return out, nil
}

type evalBaselineTarget struct {
	root    *os.Root
	rel     string
	display string
	abs     string
}

func resolveEvalBaselinePath(store *fsx.Store, raw string) (evalBaselineTarget, error) {
	cleaned := strings.TrimSpace(raw)
	if cleaned == "" {
		return evalBaselineTarget{}, model.NewUsageError("--baseline PATH must be non-empty")
	}
	if !strings.HasPrefix(cleaned, "/") && !strings.HasPrefix(cleaned, "~") {
		rel := filepath.ToSlash(cleaned)
		if err := fsx.ValidateRel(rel); err != nil {
			return evalBaselineTarget{}, model.NewUsageError(fmt.Sprintf("invalid --baseline path %q: %v", raw, err))
		}
		return evalBaselineTarget{
			root:    store.Root(),
			rel:     rel,
			display: rel,
			abs:     store.Abs(rel),
		}, nil
	}
	exp, err := config.ExpandHome(cleaned)
	if err != nil {
		return evalBaselineTarget{}, err
	}
	for seg := range strings.SplitSeq(filepath.ToSlash(exp), "/") {
		if seg == ".." {
			return evalBaselineTarget{}, model.NewUsageError("--baseline PATH must not contain '..' segments")
		}
	}
	abs, err := filepath.Abs(exp)
	if err != nil {
		return evalBaselineTarget{}, err
	}
	abs = fsx.CanonicalizeOSPrefix(abs)
	if err := fsx.RejectSymlinkAncestors(abs); err != nil {
		return evalBaselineTarget{}, model.NewUsageError(abs + ": " + err.Error())
	}
	return evalBaselineTarget{
		display: abs,
		abs:     abs,
	}, nil
}

func loadEvalBaseline(tgt evalBaselineTarget) (*EvalResult, error) {
	var raw []byte
	var err error
	if tgt.root != nil {
		raw, err = fsx.ReadRegular(tgt.root, tgt.rel, model.MaxSchema, false)
	} else {
		f, _, oerr := fsx.OpenRegularAbsNoFollow(tgt.abs, false)
		if oerr != nil {
			err = oerr
		} else {
			defer func() { _ = f.Close() }()
			raw, err = readBoundedFile(f, model.MaxSchema)
		}
	}
	if err != nil {
		if fsx.IsNotExist(err) {
			return nil, nil //nolint:nilnil // absent baseline returns nil pointer
		}
		return nil, model.NewUsageError(fmt.Sprintf("cannot read baseline %s: %v", tgt.display, err))
	}
	var prev EvalResult
	if err := json.Unmarshal(raw, &prev); err != nil {
		return nil, model.NewUsageError(fmt.Sprintf("invalid baseline JSON %s: %v", tgt.display, err))
	}
	return &prev, nil
}

func readBoundedFile(f *os.File, limit int64) ([]byte, error) {
	data, err := io.ReadAll(io.LimitReader(f, limit+1))
	if err != nil {
		return nil, err
	}
	if int64(len(data)) > limit {
		return nil, fmt.Errorf("file exceeds %d bytes", limit)
	}
	return data, nil
}

func saveEvalBaseline(tgt evalBaselineTarget, res EvalResult) error {
	toSave := res
	toSave.Baseline = nil
	encoded, err := model.EncodeJSONPretty(toSave)
	if err != nil {
		return err
	}
	encoded = append(encoded, '\n')
	if tgt.root != nil {
		_, err = fsx.WriteAtomic(tgt.root, tgt.rel, encoded, fsx.FileModePrivate, true)
		return err
	}
	parent := filepath.Dir(tgt.abs)
	if err := fsx.OpenOrCreatePrivateDir(parent); err != nil {
		return err
	}
	parentRoot, err := os.OpenRoot(parent)
	if err != nil {
		return err
	}
	defer func() { _ = parentRoot.Close() }()
	_, err = fsx.WriteAtomic(parentRoot, filepath.Base(tgt.abs), encoded, fsx.FileModePrivate, true)
	return err
}

func compareEvalBaseline(cur EvalResult, prev *EvalResult, displayPath string) *EvalBaselineDiff {
	diff := &EvalBaselineDiff{
		Path:   displayPath,
		Exists: prev != nil,
	}
	if prev == nil {
		for _, cc := range cur.Cases {
			if !cc.Skipped && !cc.OK {
				diff.NewFailures = append(diff.NewFailures, cc.Name)
			}
		}
		return diff
	}
	prevByName := make(map[string]EvalCaseResult, len(prev.Cases))
	for _, pc := range prev.Cases {
		prevByName[pc.Name] = pc
	}
	curByName := make(map[string]EvalCaseResult, len(cur.Cases))
	for _, cc := range cur.Cases {
		curByName[cc.Name] = cc
		if cc.Skipped {
			continue
		}
		pc, hadPrev := prevByName[cc.Name]
		if !cc.OK {
			if hadPrev && pc.OK && !pc.Skipped {
				diff.Regressions = append(diff.Regressions, cc.Name)
			} else {
				diff.NewFailures = append(diff.NewFailures, cc.Name)
			}
			continue
		}
		if hadPrev && pc.OK && !pc.Skipped && cc.Scored {
			diff.RankDrops = append(diff.RankDrops, caseRankDrops(cc, pc)...)
		}
	}
	prevMRR, curMRR, common, ok := compareBaselineMRR(cur, *prev, curByName, prevByName)
	if ok {
		diff.PreviousMRR = prevMRR
		diff.MRRDelta = math.Round((curMRR-prevMRR)*10000) / 10000
		diff.CommonCases = common
		diff.MRRDropped = curMRR < prevMRR
	}
	return diff
}

func caseRankDrops(cur, prev EvalCaseResult) []EvalRankDrop {
	refs := make([]string, 0, len(prev.Rank))
	for ref := range prev.Rank {
		refs = append(refs, ref)
	}
	slices.Sort(refs)
	var drops []EvalRankDrop
	for _, ref := range refs {
		prevRank := prev.Rank[ref]
		curRank, ok := cur.Rank[ref]
		if ok && curRank > prevRank {
			drops = append(drops, EvalRankDrop{
				Name:     cur.Name,
				Ref:      ref,
				Previous: prevRank,
				Current:  curRank,
			})
		}
	}
	return drops
}

func compareBaselineMRR(cur, prev EvalResult, curByName, prevByName map[string]EvalCaseResult) (prevMRR, curMRR float64, common int, ok bool) {
	curScored := scoredCaseSet(cur.Cases)
	prevScored := scoredCaseSet(prev.Cases)
	if len(prevScored) == 0 {
		return 0, 0, 0, false
	}
	if sameStringSet(curScored, prevScored) {
		return prev.MRR, cur.MRR, len(curScored), true
	}
	var commonNames []string
	for name := range curScored {
		if prevScored[name] {
			commonNames = append(commonNames, name)
		}
	}
	if len(commonNames) == 0 {
		return 0, 0, 0, false
	}
	var sumPrev, sumCur float64
	for _, name := range commonNames {
		sumPrev += evalReciprocalRank(prevByName[name])
		sumCur += evalReciprocalRank(curByName[name])
	}
	n := float64(len(commonNames))
	return math.Round((sumPrev/n)*10000) / 10000, math.Round((sumCur/n)*10000) / 10000, len(commonNames), true
}

func scoredCaseSet(cases []EvalCaseResult) map[string]bool {
	out := make(map[string]bool)
	for _, c := range cases {
		if c.Scored && !c.Skipped {
			out[c.Name] = true
		}
	}
	return out
}

func sameStringSet(a, b map[string]bool) bool {
	if len(a) != len(b) {
		return false
	}
	for k := range a {
		if !b[k] {
			return false
		}
	}
	return true
}

func evalReciprocalRank(r EvalCaseResult) float64 {
	if !r.OK || len(r.Rank) == 0 {
		return 0
	}
	maxPos := 0
	for _, pos := range r.Rank {
		if pos > maxPos {
			maxPos = pos
		}
	}
	if maxPos <= 0 {
		return 0
	}
	return 1.0 / float64(maxPos)
}

type exportedEvalBrain struct {
	store    *fsx.Store
	cfg      *config.Config
	meta     *sharedQueryMeta
	firstRdr *index.Reader
}

func runEvalWorkers(
	ctx context.Context,
	store *fsx.Store,
	cfg *config.Config,
	cases []EvalCase,
	workers int,
	primaryFirstRdr *index.Reader,
	primaryMeta *sharedQueryMeta,
	exports map[string]*exportedEvalBrain,
	allowMissing bool,
) []EvalCaseResult {
	results := make([]EvalCaseResult, len(cases))
	workerCount := min(workers, len(cases))
	jobs := make(chan int, len(cases))
	for i := range cases {
		jobs <- i
	}
	close(jobs)
	var wg sync.WaitGroup
	for workerID := range workerCount {
		wg.Go(func() {
			workerRdrs := evalWorkerReaders{
				primaryStore:    store,
				primaryFirstRdr: primaryFirstRdr,
				exports:         exports,
				reuseFirst:      workerID == 0,
			}
			defer workerRdrs.close()
			for idx := range jobs {
				results[idx] = dispatchEvalCase(ctx, store, cfg, cases[idx], primaryMeta, exports, &workerRdrs, allowMissing)
			}
		})
	}
	wg.Wait()
	return results
}

func dispatchEvalCase(
	ctx context.Context,
	store *fsx.Store,
	cfg *config.Config,
	tc EvalCase,
	primaryMeta *sharedQueryMeta,
	exports map[string]*exportedEvalBrain,
	workerRdrs *evalWorkerReaders,
	allowMissing bool,
) EvalCaseResult {
	if tc.ExportView != "" {
		eb := exports[tc.ExportView]
		return runOneEvalCase(ctx, eb.store, eb.cfg, tc, &sharedQueryContext{
			rdr:  workerRdrs.forView(ctx, tc.ExportView, eb),
			meta: eb.meta,
		}, allowMissing)
	}
	return runOneEvalCase(ctx, store, cfg, tc, &sharedQueryContext{
		rdr:  workerRdrs.forPrimary(ctx),
		meta: primaryMeta,
	}, allowMissing)
}

type evalWorkerReaders struct {
	primaryStore    *fsx.Store
	primaryFirstRdr *index.Reader
	exports         map[string]*exportedEvalBrain
	reuseFirst      bool
	primary         *index.Reader
	byView          map[string]*index.Reader
	owned           []*index.Reader
}

func (w *evalWorkerReaders) forPrimary(ctx context.Context) *index.Reader {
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

func (w *evalWorkerReaders) forView(ctx context.Context, name string, eb *exportedEvalBrain) *index.Reader {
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

func (w *evalWorkerReaders) close() {
	for _, rdr := range w.owned {
		_ = rdr.Close()
	}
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
		exports[name] = &exportedEvalBrain{
			store:    es,
			cfg:      ecfg,
			meta:     newSharedQueryMeta(es, ecfg, erdr),
			firstRdr: erdr,
		}
	}
	return exports, cleanup, nil
}

func runOneEvalCase(
	ctx context.Context,
	store *fsx.Store,
	cfg *config.Config,
	tc EvalCase,
	shared *sharedQueryContext,
	allowMissing bool,
) EvalCaseResult {
	if allowMissing {
		if reason := evalMissingMemoryReason(store, cfg, tc); reason != "" {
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
		return evalReadCase(ctx, store, cfg, tc, shared.rdr)
	}
	return evalQueryCase(ctx, store, cfg, tc, shared)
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

func evalReadCase(ctx context.Context, store *fsx.Store, cfg *config.Config, tc EvalCase, rdr *index.Reader) EvalCaseResult {
	var view *config.ViewSpec
	if tc.View != "" {
		resolved, err := config.ResolveView(cfg, tc.View, "")
		if err != nil {
			return evalErrorResult(tc, false, err)
		}
		view = resolved
	}
	env, err := readOneWithReader(ctx, store, cfg, ReadOptions{
		Targets: []string{tc.Query},
		Format:  "json",
		View:    view,
	}, tc.Query, rdr)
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

func evalQueryCase(ctx context.Context, store *fsx.Store, cfg *config.Config, tc EvalCase, shared *sharedQueryContext) EvalCaseResult {
	scored := tc.Query != "" && len(tc.ExpectRefs) > 0 && tc.ExpectError == ""
	var view *config.ViewSpec
	if tc.View != "" {
		resolved, err := config.ResolveView(cfg, tc.View, "")
		if err != nil {
			return evalErrorResult(tc, scored, err)
		}
		view = resolved
	}
	res, err := queryWithShared(ctx, store, cfg, QueryOptions{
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
	}, shared)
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
