package retrieve

import (
	"bytes"
	"cmp"
	"context"
	"encoding/json/v2"
	"fmt"
	"os"
	"slices"
	"strings"
	"time"

	"github.com/fmind/brain-framework/v44/internal/config"
	"github.com/fmind/brain-framework/v44/internal/fsx"
	"github.com/fmind/brain-framework/v44/internal/index"
	"github.com/fmind/brain-framework/v44/internal/markdown"
	"github.com/fmind/brain-framework/v44/internal/model"
)

const defaultReviewLimit = 20

// ReviewOptions configures bf review.
type ReviewOptions struct {
	Refs      []string
	DueWindow string // "", "30d", custom duration, or "all"
	View      *config.ViewSpec
	Limit     int
	All       bool
	Now       time.Time
}

// StaleItem describes one stale note detected by bf review.
type StaleItem struct {
	Ref            string   `json:"ref"`
	Title          string   `json:"title"`
	Status         string   `json:"status"`
	Updated        string   `json:"updated,omitempty"`
	Reasons        []string `json:"reasons"`
	Newer          []string `json:"newer,omitempty"`
	NewerCount     int      `json:"newer_count,omitzero"`
	NewerTruncated bool     `json:"newer_truncated,omitzero"`
	OpenTasks      int      `json:"open_tasks,omitzero"`
}

// DueTask describes one open task carrying {: due=YYYY-MM-DD}.
type DueTask struct {
	Ref     string `json:"ref"`
	Section string `json:"section,omitempty"`
	Text    string `json:"text"`
	Due     string `json:"due"`
	Overdue bool   `json:"overdue,omitzero"`
}

// ReviewResult is the top-level bf review JSON envelope.
type ReviewResult struct {
	OK             bool        `json:"ok"`
	Brain          string      `json:"brain"`
	Root           string      `json:"root"`
	StaleCount     int         `json:"stale_count"`
	TotalTasksOpen int         `json:"total_tasks_open"`
	Truncated      bool        `json:"truncated,omitzero"`
	Stale          []StaleItem `json:"stale"`
	DueTasks       []DueTask   `json:"due_tasks,omitempty"`
	DueWindow      string      `json:"due_window,omitempty"`
	Problems       []string    `json:"problems,omitempty"`
}

type noteReviewRow struct {
	ref           string
	title         string
	status        string
	updated       string
	staleAfter    string
	effTS         string
	reviewAliases bool
	aliases       []string
	links         []edgeRef
	tasks         []taskRow
}

type edgeRef struct {
	to      string
	kind    string
	rel     string
	section string
}

type taskRow struct {
	text    string
	done    bool
	section string
	due     string
}

// Review evaluates note staleness (future_updated, due, newer_evidence) and open/due tasks read-only,
// querying SQLite v8 directly when fresh and falling back to typed JSONL scans when stale.
func Review(ctx context.Context, store *fsx.Store, cfg *config.Config, opts ReviewOptions) (ReviewResult, error) {
	if err := rejectLiveExcludeAttrs(opts.View); err != nil {
		return ReviewResult{}, err
	}
	if !opts.All {
		if opts.Limit == 0 {
			opts.Limit = defaultReviewLimit
		}
		if opts.Limit < 1 || opts.Limit > model.MaxQueryLimit {
			return ReviewResult{}, model.NewUsageError(fmt.Sprintf("--limit must be 1..%d", model.MaxQueryLimit))
		}
	}
	now := opts.Now
	if now.IsZero() {
		now = time.Now().UTC()
	} else {
		now = now.UTC()
	}
	todayISO := now.Format("2006-01-02")
	nowKey := model.TSKey(now.Format(time.RFC3339), false)
	limit := opts.Limit
	if opts.All {
		limit = 0
	}
	notes, recTimes, incomingByTo, problems, err := loadReviewData(ctx, store, cfg, opts, nowKey)
	if err != nil {
		return ReviewResult{}, err
	}
	noteTimes := make(map[string]string, len(notes))
	for _, n := range notes {
		if n.effTS != "" {
			noteTimes[n.ref] = n.effTS
		}
	}
	dueCutoff, err := computeDueCutoff(opts.DueWindow, now)
	if err != nil {
		return ReviewResult{}, err
	}
	stale, dueTasks, totalOpen := evaluateReviewNotes(notes, noteTimes, recTimes, incomingByTo, opts, now, todayISO, nowKey, dueCutoff)
	sortReviewResults(stale, dueTasks)

	totalStale := len(stale)
	truncated := false
	if limit > 0 && len(stale) > limit {
		stale = stale[:limit]
		truncated = true
	}
	if stale == nil {
		stale = []StaleItem{}
	}
	return ReviewResult{
		OK:             len(problems) == 0,
		Brain:          cfg.Name,
		Root:           store.RootPath(),
		StaleCount:     totalStale,
		TotalTasksOpen: totalOpen,
		Truncated:      truncated,
		Stale:          stale,
		DueTasks:       dueTasks,
		DueWindow:      opts.DueWindow,
		Problems:       problems,
	}, nil
}

func computeDueCutoff(dueWindow string, now time.Time) (string, error) {
	if dueWindow == "" || dueWindow == "all" {
		return "", nil
	}
	d, err := model.ParseDuration(dueWindow, "--due", false)
	if err != nil {
		return "", err
	}
	return now.Add(d).Format("2006-01-02"), nil
}

func evaluateReviewNotes(
	notes []noteReviewRow,
	noteTimes, recTimes map[string]string,
	incomingByTo map[string][]edgeRef,
	opts ReviewOptions,
	now time.Time,
	todayISO, nowKey, dueCutoff string,
) (stale []StaleItem, dueTasks []DueTask, totalOpen int) {
	for _, n := range notes {
		if (opts.View != nil && !opts.View.AllowsNote(n.ref)) || model.IsTerminalStatus(n.status) {
			continue
		}
		openCount, due := collectOpenTasks(n, opts.DueWindow, dueCutoff, todayISO)
		dueTasks = append(dueTasks, due...)
		totalOpen += openCount
		if item, isStale := evaluateNoteStaleness(n, noteTimes, recTimes, incomingByTo, opts.View, now, todayISO, nowKey); isStale {
			item.OpenTasks = openCount
			stale = append(stale, item)
		}
	}
	return stale, dueTasks, totalOpen
}

func collectOpenTasks(n noteReviewRow, dueWindow, dueCutoff, todayISO string) (int, []DueTask) {
	openCount := 0
	var due []DueTask
	for _, t := range n.tasks {
		if t.done {
			continue
		}
		openCount++
		if dueWindow != "" && t.due != "" && (dueCutoff == "" || t.due <= dueCutoff) {
			due = append(due, DueTask{
				Ref:     n.ref,
				Section: t.section,
				Text:    t.text,
				Due:     t.due,
				Overdue: t.due < todayISO,
			})
		}
	}
	return openCount, due
}

func sortReviewResults(stale []StaleItem, dueTasks []DueTask) {
	slices.SortFunc(stale, func(a, b StaleItem) int {
		return cmp.Or(cmp.Compare(len(b.Reasons), len(a.Reasons)), cmp.Compare(b.NewerCount, a.NewerCount), cmp.Compare(a.Ref, b.Ref))
	})
	slices.SortFunc(dueTasks, func(a, b DueTask) int {
		return cmp.Or(cmp.Compare(a.Due, b.Due), cmp.Compare(a.Ref, b.Ref), cmp.Compare(a.Text, b.Text))
	})
}

func loadReviewData(
	ctx context.Context,
	store *fsx.Store,
	cfg *config.Config,
	opts ReviewOptions,
	nowKey string,
) (notes []noteReviewRow, recTimes map[string]string, incomingByTo map[string][]edgeRef, problems []string, err error) {
	rdr := index.OpenReader(ctx, store)
	defer func() { _ = rdr.Close() }()
	if data, filterRefs, ok := tryLoadReviewSQLite(ctx, rdr, cfg, opts); ok {
		notes, recTimes, incomingByTo, problems = buildReviewFromSQLite(data, filterRefs, nowKey)
		return notes, recTimes, incomingByTo, problems, nil
	}
	return loadReviewJSONL(store, cfg, opts, nowKey)
}

func tryLoadReviewSQLite(ctx context.Context, rdr *index.Reader, cfg *config.Config, opts ReviewOptions) (index.ReviewNotesData, []string, bool) {
	if !rdr.Available() {
		return index.ReviewNotesData{}, nil, false
	}
	if fresh, err := rdr.IsFresh(cfg.SearchExcl, nil); err != nil || !fresh {
		return index.ReviewNotesData{}, nil, false
	}
	var viewScope *index.ViewScope
	if opts.View != nil {
		viewScope = &index.ViewScope{Sources: opts.View.Sources, NotePrefixes: opts.View.Notes}
	}
	filterRefs := make([]string, 0, len(opts.Refs))
	for _, r := range opts.Refs {
		filterRefs = append(filterRefs, strings.TrimPrefix(r, "/"))
	}
	data, err := rdr.LoadReviewForNotes(ctx, filterRefs, viewScope, cfg.SearchExcl)
	if err != nil {
		return index.ReviewNotesData{}, nil, false
	}
	return data, filterRefs, true
}

func buildReviewFromSQLite(data index.ReviewNotesData, filterRefs []string, nowKey string) (notes []noteReviewRow, recTimes map[string]string, incomingByTo map[string][]edgeRef, problems []string) {
	recTimes = make(map[string]string, len(data.Notes)+len(data.TargetTimes))
	incomingByTo = make(map[string][]edgeRef, len(data.IncomingByTo))
	foundRefs := make(map[string]bool, len(data.Notes))
	notes = make([]noteReviewRow, 0, len(data.Notes))
	for _, nd := range data.Notes {
		row := noteReviewRowFromNode(nd)
		if row.effTS != "" {
			recTimes[row.ref] = row.effTS
		}
		foundRefs[row.ref] = true
		notes = append(notes, row)
	}
	populateReviewIncoming(data.IncomingByTo, incomingByTo, recTimes, nowKey)
	populateReviewTargetTimes(data.TargetTimes, recTimes, nowKey)
	for _, ref := range filterRefs {
		if !foundRefs[ref] {
			problems = append(problems, "note not found in compiled index: "+ref)
		}
	}
	return notes, recTimes, incomingByTo, problems
}

func populateReviewIncoming(src map[string][]index.ReviewIncomingEdge, dst map[string][]edgeRef, recTimes map[string]string, nowKey string) {
	for toRef, edges := range src {
		for _, e := range edges {
			dst[toRef] = append(dst[toRef], edgeRef{to: e.SrcRef, kind: e.Kind, rel: e.Rel})
			recordNodeTS(recTimes, e.SrcRef, e.Kind, e.EffTS, e.IngestedAt, nowKey)
		}
	}
}

func populateReviewTargetTimes(targets map[string]index.ReviewRecordTime, recTimes map[string]string, nowKey string) {
	for ref, rt := range targets {
		recordNodeTS(recTimes, ref, rt.Kind, rt.EffTS, rt.IngestedAt, nowKey)
	}
}

func recordNodeTS(recTimes map[string]string, ref, kind, effTS, ingestedAt, nowKey string) {
	if _, exists := recTimes[ref]; exists {
		return
	}
	ts := effTS
	if kind == "memory" {
		ts = effectiveNodeTime(effTS, ingestedAt, nowKey)
	}
	if ts != "" {
		recTimes[ref] = ts
	}
}

func noteReviewRowFromNode(nd *index.ReviewNode) noteReviewRow {
	status := nd.Status
	if status == "" {
		status = "stable"
	}
	links := make([]edgeRef, len(nd.Links))
	for i, lk := range nd.Links {
		links[i] = edgeRef{to: lk.To, kind: lk.Kind, rel: lk.Rel, section: lk.Section}
	}
	tasks := make([]taskRow, len(nd.Tasks))
	for i, tk := range nd.Tasks {
		tasks[i] = taskRow{text: tk.Text, done: tk.Done, section: tk.Section, due: tk.Due()}
	}
	return noteReviewRow{
		ref:           nd.Ref,
		title:         nd.Title,
		status:        status,
		updated:       nd.Updated,
		staleAfter:    nd.StaleAfter,
		effTS:         nd.EffTS,
		reviewAliases: nd.ReviewAliases,
		aliases:       nd.Aliases,
		links:         links,
		tasks:         tasks,
	}
}

func loadReviewJSONL(
	store *fsx.Store,
	cfg *config.Config,
	opts ReviewOptions,
	nowKey string,
) (notes []noteReviewRow, recTimes map[string]string, incomingByTo map[string][]edgeRef, problems []string, err error) {
	recTimes = map[string]string{}
	incomingByTo = map[string][]edgeRef{}

	notesFile, _, err := fsx.OpenRegularNoFollow(store.Root(), model.NotesFile, true)
	if err != nil {
		if fsx.IsNotExist(err) {
			if len(opts.Refs) > 0 {
				return nil, nil, nil, nil, model.NewRuntimeError("not_found", "memories/_notes.jsonl not built; run bf build", err)
			}
			return nil, recTimes, incomingByTo, nil, nil
		}
		return nil, nil, nil, nil, err
	}
	wanted := map[string]bool{}
	for _, r := range opts.Refs {
		wanted[strings.TrimPrefix(r, "/")] = true
	}
	notes, foundRefs := loadCompiledNoteRows(notesFile, wanted, opts.View, recTimes, incomingByTo)
	_ = notesFile.Close()
	for ref := range wanted {
		if !foundRefs[ref] {
			problems = append(problems, "note not found in compiled index: "+ref)
		}
	}

	buckets, err := index.DiscoverBuckets(store, cfg.SearchExcl)
	if err != nil {
		return nil, nil, nil, nil, err
	}
	for _, b := range buckets {
		if b.Source == "_notes" || (opts.View != nil && !opts.View.AllowsSource(b.Source)) {
			continue
		}
		loadMemoryReviewBucket(store, b, cfg, opts.View, nowKey, recTimes, incomingByTo)
	}
	return notes, recTimes, incomingByTo, problems, nil
}

func loadCompiledNoteRows(notesFile *os.File, wanted map[string]bool, view *config.ViewSpec, recTimes map[string]string, incomingByTo map[string][]edgeRef) ([]noteReviewRow, map[string]bool) {
	var notes []noteReviewRow
	foundRefs := map[string]bool{}
	_ = fsx.ScanJSONLLines(notesFile, model.MaxFile, func(_ int64, line []byte) error {
		trimmed := bytes.TrimSpace(line)
		if len(trimmed) == 0 {
			return nil
		}
		var rec model.Record
		if err := json.Unmarshal(trimmed, &rec); err != nil {
			return nil //nolint:nilerr // tolerate corrupt row in review
		}
		row := toNoteReviewRow(rec)
		if view != nil && !view.AllowsNote(row.ref) {
			return nil
		}
		if row.effTS != "" {
			recTimes[row.ref] = row.effTS
		}
		for _, lk := range row.links {
			incomingByTo[lk.to] = append(incomingByTo[lk.to], edgeRef{to: row.ref, kind: "note", rel: lk.rel, section: lk.section})
		}
		if len(wanted) == 0 || wanted[row.ref] {
			if wanted[row.ref] {
				foundRefs[row.ref] = true
			}
			notes = append(notes, row)
		}
		return nil
	})
	return notes, foundRefs
}

func loadMemoryReviewBucket(
	store *fsx.Store,
	b index.SourceStat,
	cfg *config.Config,
	view *config.ViewSpec,
	nowKey string,
	recTimes map[string]string,
	incomingByTo map[string][]edgeRef,
) {
	f, _, err := fsx.OpenRegularNoFollow(store.Root(), b.Rel, true)
	if err != nil {
		return
	}
	defer func() { _ = f.Close() }()
	excluded := view == nil && cfg.SearchExcl[b.Source]
	_ = fsx.ScanJSONLLines(f, model.MaxFile, func(_ int64, line []byte) error {
		trimmed := bytes.TrimSpace(line)
		if len(trimmed) == 0 {
			return nil
		}
		var rec model.Record
		if err := json.Unmarshal(trimmed, &rec); err != nil {
			return nil //nolint:nilerr // tolerate corrupt row during review scan
		}
		if (rec.Source != "" && rec.Source != b.Source) || !strings.HasPrefix(rec.Ref, b.Source+":") {
			return nil
		}
		ts := effectiveNodeTime(rec.EffectiveTS(), rec.IngestedAt, nowKey)
		if ts != "" {
			recTimes[rec.Ref] = ts
		}
		if excluded {
			return nil
		}
		for _, lk := range rec.Links {
			incomingByTo[lk.To] = append(incomingByTo[lk.To], edgeRef{to: rec.Ref, kind: "memory", rel: lk.Rel()})
		}
		return nil
	})
}

func effectiveNodeTime(eff, ingestedAt, nowKey string) string {
	if eff != "" && model.TSKey(eff, false) <= nowKey {
		return eff
	}
	if ingestedAt != "" && model.TSKey(ingestedAt, false) <= nowKey {
		return ingestedAt
	}
	return eff
}

func toNoteReviewRow(rec model.Record) noteReviewRow {
	status := rec.Status
	if status == "" {
		status = "stable"
	}
	links := make([]edgeRef, len(rec.Links))
	for i, lk := range rec.Links {
		links[i] = edgeRef{to: lk.To, kind: lk.Kind, rel: lk.Rel(), section: lk.Section}
	}
	tasks := make([]taskRow, len(rec.Tasks))
	for i, tk := range rec.Tasks {
		tasks[i] = taskRow{text: tk.Text, done: tk.Done, section: tk.Section, due: tk.Due()}
	}
	return noteReviewRow{
		ref:           rec.Ref,
		title:         rec.Title,
		status:        status,
		updated:       rec.Updated,
		staleAfter:    rec.StaleAfter,
		effTS:         rec.EffectiveTS(),
		reviewAliases: rec.ReviewAliases,
		aliases:       rec.CombinedAliases(),
		links:         links,
		tasks:         tasks,
	}
}

func evaluateNoteStaleness(
	n noteReviewRow,
	noteTimes map[string]string,
	recTimes map[string]string,
	incomingByTo map[string][]edgeRef,
	view *config.ViewSpec,
	now time.Time,
	todayISO, nowKey string,
) (StaleItem, bool) {
	var reasons []string
	if n.effTS != "" && isFutureTS(n.effTS, todayISO, nowKey) {
		reasons = append(reasons, "future_updated")
	}
	if n.staleAfter != "" && isNoteDue(n.staleAfter, n.effTS, now) {
		reasons = append(reasons, "due")
	}
	newer := findNewerEvidence(n, noteTimes, recTimes, incomingByTo, view, nowKey)
	if len(newer) > 0 {
		reasons = append(reasons, "newer_evidence")
	}
	if len(reasons) == 0 {
		return StaleItem{}, false
	}
	item := StaleItem{
		Ref:        n.ref,
		Title:      n.title,
		Status:     n.status,
		Updated:    n.updated,
		Reasons:    reasons,
		NewerCount: len(newer),
	}
	if len(newer) > 5 {
		item.Newer = newer[:5]
		item.NewerTruncated = true
	} else {
		item.Newer = newer
	}
	return item, true
}

func isFutureTS(raw, todayISO, nowKey string) bool {
	if len(raw) == 10 {
		return raw > todayISO
	}
	return model.TSKey(raw, false) > nowKey
}

func isNoteDue(staleAfter, effTS string, now time.Time) bool {
	if model.DurationRe.MatchString(staleAfter) {
		if effTS == "" {
			return true
		}
		d, err := model.ParseDuration(staleAfter, "stale_after", false)
		if err != nil {
			return false
		}
		base, ok := parseUnifiedDateOrTime(effTS)
		if !ok {
			return false
		}
		return !now.Before(base.Add(d))
	}
	target, ok := parseUnifiedDateOrTime(staleAfter)
	if !ok {
		return false
	}
	return !now.Before(target)
}

func parseUnifiedDateOrTime(raw string) (time.Time, bool) {
	if len(raw) == 10 {
		t, err := time.Parse("2006-01-02", raw)
		return t.UTC(), err == nil
	}
	return model.ParseISOUTC(raw)
}

func findNewerEvidence(
	n noteReviewRow,
	noteTimes map[string]string,
	recTimes map[string]string,
	incomingByTo map[string][]edgeRef,
	view *config.ViewSpec,
	nowKey string,
) []string {
	if n.effTS == "" {
		return nil
	}
	noteKey := model.TSKey(n.effTS, false)
	seen := map[string]bool{}
	var out []string
	addIfNewer := func(target, ts string) {
		if target == "" || target == n.ref || ts == "" || seen[target] {
			return
		}
		tk := model.TSKey(ts, false)
		if tk > nowKey || tk <= noteKey {
			return
		}
		seen[target] = true
		out = append(out, target)
	}
	lookupTS := func(ref string) string {
		if ts := recTimes[ref]; ts != "" {
			return ts
		}
		return noteTimes[ref]
	}
	for _, lk := range n.links {
		if lk.rel == "related-to" || (lk.kind != "record" && lk.rel == "" && lk.section != "") || !reviewEdgeAllowed(view, lk.kind, lk.to) {
			continue
		}
		addIfNewer(lk.to, lookupTS(lk.to))
	}
	for _, tgt := range reviewIncomingTargets(n) {
		for _, inc := range incomingByTo[tgt] {
			if inc.rel == "related-to" || model.IsStructuralRel(inc.rel) || !reviewEdgeAllowed(view, inc.kind, inc.to) {
				continue
			}
			addIfNewer(inc.to, lookupTS(inc.to))
		}
	}
	slices.Sort(out)
	return out
}

func reviewEdgeAllowed(view *config.ViewSpec, kind, to string) bool {
	if view == nil {
		return true
	}
	if kind == "note" {
		return view.AllowsNote(to)
	}
	if kind == "record" || kind == "memory" {
		// Defense-in-depth against forged ref prefixes; assumes ref prefix matches source name rather than an entity alias.
		src, _, ok := strings.Cut(to, ":")
		return ok && view.AllowsSource(src)
	}
	return true
}

func reviewIncomingTargets(n noteReviewRow) []string {
	targets := []string{n.ref}
	if !n.reviewAliases {
		return targets
	}
	for _, a := range n.aliases {
		targets = append(targets, markdown.AliasVariants(a)...)
	}
	return targets
}
