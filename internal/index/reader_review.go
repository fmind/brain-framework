package index

import (
	"context"
	"strings"

	"github.com/fmind/brain-framework/v44/internal/markdown"
	"github.com/fmind/brain-framework/v44/internal/model"
)

const reviewQueryBatch = 400

// ReviewIncomingEdge captures one incoming link edge joined with its source record timestamps.
type ReviewIncomingEdge struct {
	SrcRef     string
	Kind       string
	Source     string
	Rel        string
	EffTS      string
	IngestedAt string
}

// ReviewRecordTime holds compact timestamp metadata for one outgoing link target.
type ReviewRecordTime struct {
	Ref        string
	Source     string
	Kind       string
	EffTS      string
	IngestedAt string
}

// ReviewNotesData holds targeted note review metadata loaded directly from SQLite v8
// without scanning unrelated memory records.
type ReviewNotesData struct {
	Notes        []*ReviewNode
	IncomingByTo map[string][]ReviewIncomingEdge
	TargetTimes  map[string]ReviewRecordTime
}

// LoadReviewForNotes loads only target note rows, their tasks, aliases, outgoing links,
// joined incoming link edges, and outgoing link target timestamps from SQLite v8.
func (r *Reader) LoadReviewForNotes(
	ctx context.Context,
	filterRefs []string,
	view *ViewScope,
	excludedSources map[string]bool,
) (ReviewNotesData, error) {
	if !r.Available() {
		return ReviewNotesData{}, ErrStale
	}
	notes, byID, byRef, err := r.loadTargetReviewNotes(ctx, filterRefs, view)
	if err != nil {
		return ReviewNotesData{}, err
	}
	if len(notes) == 0 {
		return ReviewNotesData{
			IncomingByTo: map[string][]ReviewIncomingEdge{},
			TargetTimes:  map[string]ReviewRecordTime{},
		}, nil
	}
	noteIDs := make([]int64, 0, len(byID))
	var aliasNoteIDs []int64
	for id, n := range byID {
		noteIDs = append(noteIDs, id)
		if n.ReviewAliases {
			aliasNoteIDs = append(aliasNoteIDs, id)
		}
	}
	if err := r.loadReviewTasksForIDs(ctx, noteIDs, byID); err != nil {
		return ReviewNotesData{}, err
	}
	if err := r.loadReviewAliasesForIDs(ctx, aliasNoteIDs, byID); err != nil {
		return ReviewNotesData{}, err
	}
	if err := r.loadReviewOutgoingLinks(ctx, noteIDs, byID); err != nil {
		return ReviewNotesData{}, err
	}
	incomingByTo, err := r.loadReviewIncoming(ctx, notes, view, excludedSources)
	if err != nil {
		return ReviewNotesData{}, err
	}
	targetTimes, err := r.loadReviewTargetTimes(ctx, notes, byRef, view)
	if err != nil {
		return ReviewNotesData{}, err
	}
	return ReviewNotesData{
		Notes:        notes,
		IncomingByTo: incomingByTo,
		TargetTimes:  targetTimes,
	}, nil
}

func (r *Reader) loadTargetReviewNotes(ctx context.Context, filterRefs []string, view *ViewScope) ([]*ReviewNode, map[int64]*ReviewNode, map[string]*ReviewNode, error) {
	var notes []*ReviewNode
	byID := make(map[int64]*ReviewNode)
	byRef := make(map[string]*ReviewNode)
	scan := func(q string, args []any) error {
		rows, err := r.db.QueryContext(ctx, q, args...)
		if err != nil {
			return err
		}
		defer func() { _ = rows.Close() }()
		for rows.Next() {
			var recID int64
			var n ReviewNode
			var rev int
			if err := rows.Scan(&recID, &n.Ref, &n.Source, &n.Kind, &n.Type, &n.Status, &n.Title, &n.Updated, &n.EffTS, &n.SortTS, &n.IngestedAt, &n.StaleAfter, &rev); err != nil {
				return err
			}
			if view != nil && !viewAllowsNotePrefix(view.NotePrefixes, n.Ref) {
				continue
			}
			n.ReviewAliases = rev != 0
			ptr := &n
			notes = append(notes, ptr)
			byID[recID] = ptr
			byRef[n.Ref] = ptr
		}
		return rows.Err()
	}
	const cols = "SELECT rowid, ref, source, kind, type, status, title, updated, eff_ts, sort_ts, ingested_at, stale_after, review_aliases FROM records WHERE kind = 'note'"
	if len(filterRefs) == 0 {
		if err := scan(cols, nil); err != nil {
			return nil, nil, nil, err
		}
		return notes, byID, byRef, nil
	}
	if err := forEachReviewBatch(filterRefs, func(ph string, args []any) error {
		return scan(cols+" AND ref IN ("+ph+")", args)
	}); err != nil {
		return nil, nil, nil, err
	}
	return notes, byID, byRef, nil
}

func (r *Reader) loadReviewTasksForIDs(ctx context.Context, ids []int64, byID map[int64]*ReviewNode) error {
	return forEachReviewIntBatch(ids, func(ph string, args []any) error {
		return r.scanReviewTasksChunk(ctx, ph, args, byID)
	})
}

func (r *Reader) scanReviewTasksChunk(ctx context.Context, ph string, args []any, byID map[int64]*ReviewNode) error {
	rows, err := r.db.QueryContext(ctx, "SELECT rec_id, section, text, done, due FROM note_tasks WHERE rec_id IN ("+ph+")", args...) //nolint:gosec // parameterized placeholders only
	if err != nil {
		return err
	}
	defer func() { _ = rows.Close() }()
	for rows.Next() {
		var recID int64
		var due string
		var tk model.Task
		var done int
		if err := rows.Scan(&recID, &tk.Section, &tk.Text, &done, &due); err != nil {
			return err
		}
		tk.Done = done != 0
		if due != "" {
			tk.Meta = map[string]string{"due": due}
		}
		if n, ok := byID[recID]; ok {
			n.Tasks = append(n.Tasks, tk)
		}
	}
	return rows.Err()
}

func (r *Reader) loadReviewAliasesForIDs(ctx context.Context, ids []int64, byID map[int64]*ReviewNode) error {
	return forEachReviewIntBatch(ids, func(ph string, args []any) error {
		return r.scanReviewAliasesChunk(ctx, ph, args, byID)
	})
}

func (r *Reader) scanReviewAliasesChunk(ctx context.Context, ph string, args []any, byID map[int64]*ReviewNode) error {
	rows, err := r.db.QueryContext(ctx, "SELECT rec_id, alias FROM aliases WHERE rec_id IN ("+ph+")", args...) //nolint:gosec // parameterized placeholders only
	if err != nil {
		return err
	}
	defer func() { _ = rows.Close() }()
	for rows.Next() {
		var recID int64
		var alias string
		if err := rows.Scan(&recID, &alias); err != nil {
			return err
		}
		if n, ok := byID[recID]; ok {
			n.Aliases = append(n.Aliases, alias)
		}
	}
	return rows.Err()
}

func (r *Reader) loadReviewOutgoingLinks(ctx context.Context, ids []int64, byID map[int64]*ReviewNode) error {
	return forEachReviewIntBatch(ids, func(ph string, args []any) error {
		return r.scanReviewOutgoingChunk(ctx, ph, args, byID)
	})
}

func (r *Reader) scanReviewOutgoingChunk(ctx context.Context, ph string, args []any, byID map[int64]*ReviewNode) error {
	rows, err := r.db.QueryContext(ctx, "SELECT src_id, to_ref, kind, anchor, section, rel FROM links WHERE src_id IN ("+ph+")", args...) //nolint:gosec // parameterized placeholders only
	if err != nil {
		return err
	}
	defer func() { _ = rows.Close() }()
	for rows.Next() {
		var srcID int64
		var lk ReviewLink
		if err := rows.Scan(&srcID, &lk.To, &lk.Kind, &lk.Anchor, &lk.Section, &lk.Rel); err != nil {
			return err
		}
		if n, ok := byID[srcID]; ok {
			n.Links = append(n.Links, lk)
		}
	}
	return rows.Err()
}

func (r *Reader) loadReviewIncoming(
	ctx context.Context,
	notes []*ReviewNode,
	view *ViewScope,
	excludedSources map[string]bool,
) (map[string][]ReviewIncomingEdge, error) {
	targets := collectReviewIncomingTargets(notes)
	viewSrcs := viewSourceSet(view)
	out := make(map[string][]ReviewIncomingEdge)
	err := forEachReviewBatch(targets, func(ph string, args []any) error {
		return r.scanReviewIncomingChunk(ctx, ph, args, view, viewSrcs, excludedSources, out)
	})
	if err != nil {
		return nil, err
	}
	return out, nil
}

func (r *Reader) scanReviewIncomingChunk(
	ctx context.Context,
	ph string,
	args []any,
	view *ViewScope,
	viewSrcs, excludedSources map[string]bool,
	out map[string][]ReviewIncomingEdge,
) error {
	q := "SELECT l.to_ref, r.ref, r.kind, r.source, l.rel, r.eff_ts, r.ingested_at FROM links l JOIN records r ON r.rowid = l.src_id WHERE l.to_ref IN (" + ph + ")" //nolint:gosec // parameterized placeholders only
	rows, err := r.db.QueryContext(ctx, q, args...)
	if err != nil {
		return err
	}
	defer func() { _ = rows.Close() }()
	for rows.Next() {
		var toRef string
		var edge ReviewIncomingEdge
		if err := rows.Scan(&toRef, &edge.SrcRef, &edge.Kind, &edge.Source, &edge.Rel, &edge.EffTS, &edge.IngestedAt); err != nil {
			return err
		}
		if !reviewRecordAllowed(edge.Kind, edge.Source, edge.SrcRef, view, viewSrcs, excludedSources, true) {
			continue
		}
		out[toRef] = append(out[toRef], edge)
	}
	return rows.Err()
}

func (r *Reader) loadReviewTargetTimes(
	ctx context.Context,
	notes []*ReviewNode,
	byRef map[string]*ReviewNode,
	view *ViewScope,
) (map[string]ReviewRecordTime, error) {
	needed := collectReviewTargetRefs(notes, byRef)
	viewSrcs := viewSourceSet(view)
	out := make(map[string]ReviewRecordTime, len(needed))
	err := forEachReviewBatch(needed, func(ph string, args []any) error {
		return r.scanReviewTargetChunk(ctx, ph, args, view, viewSrcs, out)
	})
	if err != nil {
		return nil, err
	}
	return out, nil
}

func (r *Reader) scanReviewTargetChunk(
	ctx context.Context,
	ph string,
	args []any,
	view *ViewScope,
	viewSrcs map[string]bool,
	out map[string]ReviewRecordTime,
) error {
	rows, err := r.db.QueryContext(ctx, "SELECT ref, source, kind, eff_ts, ingested_at FROM records WHERE ref IN ("+ph+")", args...) //nolint:gosec // parameterized placeholders only
	if err != nil {
		return err
	}
	defer func() { _ = rows.Close() }()
	for rows.Next() {
		var rt ReviewRecordTime
		if err := rows.Scan(&rt.Ref, &rt.Source, &rt.Kind, &rt.EffTS, &rt.IngestedAt); err != nil {
			return err
		}
		if !reviewRecordAllowed(rt.Kind, rt.Source, rt.Ref, view, viewSrcs, nil, false) {
			continue
		}
		out[rt.Ref] = rt
	}
	return rows.Err()
}

func forEachReviewIntBatch(items []int64, fn func(placeholders string, args []any) error) error {
	for i := 0; i < len(items); i += reviewQueryBatch {
		chunk := items[i:min(i+reviewQueryBatch, len(items))]
		ph := strings.Repeat("?,", len(chunk)-1) + "?"
		args := make([]any, len(chunk))
		for j, v := range chunk {
			args[j] = v
		}
		if err := fn(ph, args); err != nil {
			return err
		}
	}
	return nil
}

func forEachReviewBatch(items []string, fn func(placeholders string, args []any) error) error {
	for i := 0; i < len(items); i += reviewQueryBatch {
		chunk := items[i:min(i+reviewQueryBatch, len(items))]
		ph := strings.Repeat("?,", len(chunk)-1) + "?"
		args := make([]any, len(chunk))
		for j, v := range chunk {
			args[j] = v
		}
		if err := fn(ph, args); err != nil {
			return err
		}
	}
	return nil
}

func collectReviewIncomingTargets(notes []*ReviewNode) []string {
	seen := make(map[string]bool, len(notes))
	targets := make([]string, 0, len(notes))
	add := func(t string) {
		if t != "" && !seen[t] {
			seen[t] = true
			targets = append(targets, t)
		}
	}
	for _, n := range notes {
		add(n.Ref)
		if !n.ReviewAliases {
			continue
		}
		for _, a := range n.Aliases {
			for _, v := range markdown.AliasVariants(a) {
				add(v)
			}
		}
	}
	return targets
}

func collectReviewTargetRefs(notes []*ReviewNode, byRef map[string]*ReviewNode) []string {
	seen := make(map[string]bool)
	var needed []string
	for _, n := range notes {
		for _, lk := range n.Links {
			if lk.To == "" || seen[lk.To] {
				continue
			}
			seen[lk.To] = true
			if _, loaded := byRef[lk.To]; !loaded {
				needed = append(needed, lk.To)
			}
		}
	}
	return needed
}

func viewSourceSet(view *ViewScope) map[string]bool {
	if view == nil {
		return nil
	}
	out := make(map[string]bool, len(view.Sources))
	for _, s := range view.Sources {
		out[s] = true
	}
	return out
}

func reviewRecordAllowed(kind, source, ref string, view *ViewScope, viewSrcs, excludedSources map[string]bool, skipExcluded bool) bool {
	if view != nil {
		if kind == "note" {
			return viewAllowsNotePrefix(view.NotePrefixes, ref)
		}
		if kind == "memory" {
			return viewSrcs[source]
		}
		return false
	}
	return !skipExcluded || kind != "memory" || !excludedSources[source]
}

func viewAllowsNotePrefix(prefixes []string, ref string) bool {
	if !model.IsCrossBrainNotePath(ref) {
		return false
	}
	for _, pat := range prefixes {
		if ref == pat || ref == pat+".md" || strings.HasPrefix(ref, pat+"/") {
			return true
		}
	}
	return false
}
