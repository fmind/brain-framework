package index

import (
	"context"
	"fmt"
	"maps"
	"slices"
	"strings"
	"unicode"

	"github.com/fmind/brain-framework/v45/internal/model"
)

// ParseQueryClauses tokenizes user search text into phrases, prefixes, and terms.
func ParseQueryClauses(raw string) ([]QueryClause, error) {
	raw = strings.TrimSpace(raw)
	if raw == "" {
		return nil, nil
	}
	if len(raw) > 1024 {
		return nil, model.NewUsageError("query exceeds 1024 bytes")
	}
	var out []QueryClause
	for i := 0; i < len(raw); {
		i = skipWS(raw, i)
		if i >= len(raw) {
			break
		}
		clause, next := nextQueryClause(raw, i)
		i = next
		if clause.Text != "" && hasLetterOrDigit(clause.Text) {
			out = append(out, clause)
		}
	}
	if len(out) > 64 {
		return nil, model.NewUsageError("query exceeds 64 terms")
	}
	return out, nil
}

func skipWS(s string, i int) int {
	for i < len(s) && (s[i] == ' ' || s[i] == '\t' || s[i] == '\n') {
		i++
	}
	return i
}

func nextQueryClause(raw string, i int) (QueryClause, int) {
	if raw[i] == '"' {
		if end := strings.IndexByte(raw[i+1:], '"'); end >= 0 {
			return QueryClause{Text: strings.TrimSpace(raw[i+1 : i+1+end]), Phrase: true}, i + end + 2
		}
		return QueryClause{}, i + 1
	}
	j := i
	for j < len(raw) && raw[j] != ' ' && raw[j] != '\t' && raw[j] != '\n' && raw[j] != '"' {
		j++
	}
	tok := raw[i:j]
	prefix := strings.HasSuffix(tok, "*") && len(tok) > 1
	if prefix {
		tok = strings.TrimSuffix(tok, "*")
	}
	return QueryClause{Text: sanitizeFTSToken(tok), Prefix: prefix}, j
}

func sanitizeFTSToken(tok string) string {
	return strings.Trim(strings.ReplaceAll(tok, `"`, ""), " \t")
}

func hasLetterOrDigit(s string) bool {
	for _, r := range s {
		if unicode.IsLetter(r) || unicode.IsDigit(r) {
			return true
		}
	}
	return false
}

// BuildFTSQuery builds a safe quoted FTS5 MATCH expression joined with AND.
func BuildFTSQuery(clauses []QueryClause) string {
	return buildFTSQueryOp(clauses, " AND ")
}

func buildFTSQueryOp(clauses []QueryClause, op string) string {
	if len(clauses) == 0 {
		return ""
	}
	parts := make([]string, 0, len(clauses))
	for _, c := range clauses {
		escaped := strings.ReplaceAll(c.Text, `"`, `""`)
		if c.Prefix && !c.Phrase {
			parts = append(parts, `"`+escaped+`"*`)
		} else {
			parts = append(parts, `"`+escaped+`"`)
		}
	}
	return strings.Join(parts, op)
}

func searchSQL(ftsExpr, where string, limit int) string {
	var selectSQL string
	if ftsExpr != "" {
		selectSQL = "WITH matched AS (" +
			"SELECT r.rowid AS rec_id, r.ref, r.source, r.kind, r.file_offset, r.byte_len, r.sort_ts, " +
			"(bm25(fts, 10.0, 5.0, 3.0, 4.0, 2.0, 1.0) * CASE WHEN r.kind = 'note' THEN 2.5 ELSE 1.0 END) AS score " +
			"FROM fts JOIN records r ON r.rowid = fts.rowid WHERE fts MATCH ? " + where +
			") SELECT rec_id, ref, source, kind, file_offset, byte_len, score, COUNT(*) OVER() AS total_count " +
			"FROM matched ORDER BY score ASC, sort_ts DESC, ref ASC"
	} else {
		selectSQL = "SELECT r.rowid, r.ref, r.source, r.kind, r.file_offset, r.byte_len, 0.0 AS score, " +
			"COUNT(*) OVER() AS total_count " +
			"FROM records r WHERE 1=1 " + where +
			" ORDER BY CASE WHEN r.kind = 'note' THEN 0 ELSE 1 END, r.sort_ts DESC, r.ref ASC"
	}
	if limit > 0 {
		selectSQL += fmt.Sprintf(" LIMIT %d", limit)
	}
	return selectSQL
}

func uniqueClauseExprs(clauses []QueryClause) []string {
	seen := make(map[string]bool, len(clauses))
	out := make([]string, 0, len(clauses))
	for _, c := range clauses {
		expr := buildFTSQueryOp([]QueryClause{c}, " AND ")
		key := strings.ToLower(expr)
		if expr == "" || seen[key] {
			continue
		}
		seen[key] = true
		out = append(out, expr)
	}
	return out
}

func buildORSearchQuery(clauses []QueryClause, orExpr, where string, whereArgs []any, limit int) (string, []any) {
	clauseExprs := uniqueClauseExprs(clauses)
	if len(clauseExprs) <= 1 {
		return searchSQL(orExpr, where, limit), append([]any{orExpr}, whereArgs...)
	}
	sub := make([]string, len(clauseExprs))
	args := make([]any, 0, 1+len(whereArgs)+len(clauseExprs))
	args = append(args, orExpr)
	args = append(args, whereArgs...)
	for i, expr := range clauseExprs {
		sub[i] = "SELECT rowid FROM fts WHERE fts MATCH ?"
		args = append(args, expr)
	}
	selectSQL := "WITH matched AS (" +
		"SELECT r.rowid AS rec_id, r.ref, r.source, r.kind, r.file_offset, r.byte_len, r.sort_ts, " +
		"(bm25(fts, 10.0, 5.0, 3.0, 4.0, 2.0, 1.0) * CASE WHEN r.kind = 'note' THEN 2.5 ELSE 1.0 END) AS score " +
		"FROM fts JOIN records r ON r.rowid = fts.rowid WHERE fts MATCH ? " + where +
		"), clause_hits AS (" +
		"SELECT rowid AS rec_id, COUNT(*) AS hits FROM (" + strings.Join(sub, " UNION ALL ") + ") GROUP BY rowid" +
		") SELECT m.rec_id, m.ref, m.source, m.kind, m.file_offset, m.byte_len, m.score, COUNT(*) OVER() AS total_count " +
		"FROM matched m JOIN clause_hits ch ON ch.rec_id = m.rec_id " +
		"ORDER BY ch.hits DESC, m.score ASC, m.sort_ts DESC, m.ref ASC"
	if limit > 0 {
		selectSQL += fmt.Sprintf(" LIMIT %d", limit)
	}
	return selectSQL, args
}

// Search executes a structured or FTS5 BM25 query and hydrates hits via pread.
func (r *Reader) Search(ctx context.Context, filter SearchFilter) ([]SearchHit, int, error) {
	if !r.Available() {
		return nil, 0, ErrStale
	}
	ftsExpr := BuildFTSQuery(filter.Clauses)
	where, whereArgs := buildWhereSQL(filter)
	args := whereArgs
	if ftsExpr != "" {
		args = append([]any{ftsExpr}, whereArgs...)
	}

	rawRows, err := r.queryRawRows(ctx, searchSQL(ftsExpr, where, filter.Limit), args)
	if err != nil {
		return nil, 0, err
	}
	// When a strict AND query returns zero hits across multiple clauses, fall back
	// to OR ranked by distinct matching clauses first, then BM25 score.
	if len(rawRows) == 0 && len(filter.Clauses) > 1 {
		if orExpr := buildFTSQueryOp(filter.Clauses, " OR "); orExpr != "" && orExpr != ftsExpr {
			orSQL, orArgs := buildORSearchQuery(filter.Clauses, orExpr, where, whereArgs, filter.Limit)
			rawRows, err = r.queryRawRows(ctx, orSQL, orArgs)
			if err != nil {
				return nil, 0, err
			}
		}
	}
	total := 0
	if len(rawRows) > 0 {
		total = rawRows[0].total
	}

	secByRef, err := r.loadNoteSections(ctx, rawRows, ftsExpr, filter.Clauses)
	if err != nil {
		return nil, 0, err
	}

	hits := make([]SearchHit, 0, len(rawRows))
	bucketFiles := make(map[string]*openBucket)
	defer func() {
		for _, ob := range bucketFiles {
			_ = ob.file.Close()
		}
	}()
	for _, rr := range rawRows {
		rec, err := r.hydrateCached(bucketFiles, rr.source, rr.ref, rr.off, rr.length)
		if err != nil {
			return nil, 0, err
		}
		hit := SearchHit{
			Record:    rec,
			Score:     -rr.score,
			FileBytes: rr.length,
		}
		if secHits := secByRef[rr.ref]; len(secHits) > 0 {
			hit.Anchor = secHits[0].Anchor
			hit.SectionStart = secHits[0].StartByte
			hit.SectionBytes = secHits[0].Bytes
			for _, extra := range secHits[1:min(len(secHits), 3)] {
				hit.ExtraAnchors = append(hit.ExtraAnchors, extra.Anchor)
			}
		}
		hits = append(hits, hit)
	}
	return hits, total, nil
}

func (r *Reader) loadNoteSections(ctx context.Context, rawRows []rawHitRow, ftsExpr string, clauses []QueryClause) (map[string][]SectionHit, error) {
	if ftsExpr == "" {
		return map[string][]SectionHit{}, nil
	}
	noteIDs := make([]int64, 0, len(rawRows))
	idToRef := make(map[int64]string, len(rawRows))
	for _, rr := range rawRows {
		if rr.kind == "note" {
			noteIDs = append(noteIDs, rr.recID)
			idToRef[rr.recID] = rr.ref
		}
	}
	if len(noteIDs) == 0 {
		return map[string][]SectionHit{}, nil
	}
	secByRef, err := r.matchingSectionsBatch(ctx, noteIDs, idToRef, ftsExpr)
	if err != nil {
		return nil, err
	}
	if len(clauses) <= 1 {
		return secByRef, nil
	}
	var unmatched []int64
	for _, id := range noteIDs {
		if len(secByRef[idToRef[id]]) == 0 {
			unmatched = append(unmatched, id)
		}
	}
	if len(unmatched) == 0 {
		return secByRef, nil
	}
	orByRef, err := r.matchingSectionsORRanked(ctx, unmatched, idToRef, clauses)
	if err != nil {
		return nil, err
	}
	maps.Copy(secByRef, orByRef)
	return secByRef, nil
}

type scoredSection struct {
	hit     SectionHit
	matches int
	ord     int
}

func (r *Reader) matchingSectionsORRanked(ctx context.Context, recIDs []int64, idToRef map[int64]string, clauses []QueryClause) (map[string][]SectionHit, error) {
	ftsExpr := buildFTSQueryOp(clauses, " OR ")
	byRef := make(map[string][]scoredSection, len(recIDs))
	const chunkSize = 400
	for start := 0; start < len(recIDs); start += chunkSize {
		chunk := recIDs[start:min(start+chunkSize, len(recIDs))]
		counts, err := r.collectSectionClauseCounts(ctx, chunk, clauses)
		if err != nil {
			return nil, err
		}
		if err := r.collectSectionORChunk(ctx, chunk, idToRef, ftsExpr, counts, byRef); err != nil {
			return nil, err
		}
	}
	return topRankedSections(byRef), nil
}

func (r *Reader) collectSectionClauseCounts(ctx context.Context, chunk []int64, clauses []QueryClause) (map[int64]int, error) {
	counts := map[int64]int{}
	ph := strings.Repeat("?,", len(chunk)-1) + "?"
	baseArgs := make([]any, len(chunk)+1)
	for i, id := range chunk {
		baseArgs[i] = id
	}
	q := "SELECT s.rowid FROM sections_fts JOIN sections s ON s.rowid = sections_fts.rowid WHERE s.rec_id IN (" + ph + ") AND sections_fts MATCH ?"
	seenExpr := make(map[string]bool, len(clauses))
	for _, c := range clauses {
		expr := buildFTSQueryOp([]QueryClause{c}, " AND ")
		if expr == "" || seenExpr[expr] {
			continue
		}
		seenExpr[expr] = true
		baseArgs[len(chunk)] = expr
		if err := r.tallyMatchingSectionRows(ctx, q, baseArgs, counts); err != nil {
			return nil, err
		}
	}
	return counts, nil
}

func (r *Reader) tallyMatchingSectionRows(ctx context.Context, q string, args []any, counts map[int64]int) error {
	rows, err := r.db.QueryContext(ctx, q, args...)
	if err != nil {
		return err
	}
	defer func() { _ = rows.Close() }()
	for rows.Next() {
		var rowid int64
		if err := rows.Scan(&rowid); err != nil {
			return err
		}
		counts[rowid]++
	}
	return rows.Err()
}

func (r *Reader) collectSectionORChunk(ctx context.Context, chunk []int64, idToRef map[int64]string, ftsExpr string, counts map[int64]int, byRef map[string][]scoredSection) error {
	ph := strings.Repeat("?,", len(chunk)-1) + "?"
	args := make([]any, 0, len(chunk)+1)
	for _, id := range chunk {
		args = append(args, id)
	}
	args = append(args, ftsExpr)
	rows, err := r.db.QueryContext(ctx, "SELECT s.rowid, s.rec_id, s.anchor, s.start_byte, s.byte_len, s.ord FROM sections_fts JOIN sections s ON s.rowid = sections_fts.rowid WHERE s.rec_id IN ("+ph+") AND sections_fts MATCH ? ORDER BY s.rec_id ASC, s.ord ASC", args...) //nolint:gosec // parameterized placeholders only
	if err != nil {
		return err
	}
	defer func() { _ = rows.Close() }()
	for rows.Next() {
		var rowid, recID int64
		var sh SectionHit
		var ord int
		if err := rows.Scan(&rowid, &recID, &sh.Anchor, &sh.StartByte, &sh.Bytes, &ord); err != nil {
			return err
		}
		ref := idToRef[recID]
		byRef[ref] = append(byRef[ref], scoredSection{hit: sh, matches: counts[rowid], ord: ord})
	}
	return rows.Err()
}

func topRankedSections(byRef map[string][]scoredSection) map[string][]SectionHit {
	out := make(map[string][]SectionHit, len(byRef))
	for ref, list := range byRef {
		slices.SortFunc(list, func(a, b scoredSection) int {
			if a.matches != b.matches {
				return b.matches - a.matches
			}
			return a.ord - b.ord
		})
		lim := min(3, len(list))
		hits := make([]SectionHit, lim)
		for i := range lim {
			hits[i] = list[i].hit
		}
		out[ref] = hits
	}
	return out
}

type rawHitRow struct {
	recID  int64
	ref    string
	source string
	kind   string
	off    int64
	length int64
	score  float64
	total  int
}

func (r *Reader) queryRawRows(ctx context.Context, selectSQL string, args []any) ([]rawHitRow, error) {
	rows, err := r.db.QueryContext(ctx, selectSQL, args...)
	if err != nil {
		return nil, err
	}
	defer func() { _ = rows.Close() }()
	var out []rawHitRow
	for rows.Next() {
		var rr rawHitRow
		if err := rows.Scan(&rr.recID, &rr.ref, &rr.source, &rr.kind, &rr.off, &rr.length, &rr.score, &rr.total); err != nil {
			return nil, err
		}
		out = append(out, rr)
	}
	return out, rows.Err()
}

func (r *Reader) matchingSectionsBatch(ctx context.Context, recIDs []int64, idToRef map[int64]string, ftsExpr string) (map[string][]SectionHit, error) {
	const chunkSize = 400
	out := make(map[string][]SectionHit, len(recIDs))
	for start := 0; start < len(recIDs); start += chunkSize {
		chunk := recIDs[start:min(start+chunkSize, len(recIDs))]
		if err := r.collectSectionChunk(ctx, chunk, idToRef, ftsExpr, out); err != nil {
			return nil, err
		}
	}
	return out, nil
}

func (r *Reader) collectSectionChunk(ctx context.Context, chunk []int64, idToRef map[int64]string, ftsExpr string, out map[string][]SectionHit) error {
	ph := strings.Repeat("?,", len(chunk)-1) + "?"
	args := make([]any, 0, len(chunk)+1)
	for _, id := range chunk {
		args = append(args, id)
	}
	args = append(args, ftsExpr)
	rows, err := r.db.QueryContext(ctx, "SELECT s.rec_id, s.anchor, s.start_byte, s.byte_len FROM sections_fts JOIN sections s ON s.rowid = sections_fts.rowid WHERE s.rec_id IN ("+ph+") AND sections_fts MATCH ? ORDER BY s.rec_id ASC, s.ord ASC", args...) //nolint:gosec // parameterized placeholders only
	if err != nil {
		return err
	}
	defer func() { _ = rows.Close() }()
	for rows.Next() {
		var recID int64
		var sh SectionHit
		if err := rows.Scan(&recID, &sh.Anchor, &sh.StartByte, &sh.Bytes); err != nil {
			return err
		}
		ref := idToRef[recID]
		if len(out[ref]) < 3 {
			out[ref] = append(out[ref], sh)
		}
	}
	return rows.Err()
}

func buildWhereSQL(f SearchFilter) (string, []any) {
	var b strings.Builder
	var args []any
	if f.Kind != "" {
		b.WriteString(" AND r.kind = ?")
		args = append(args, f.Kind)
	}
	if len(f.Sources) > 0 || len(f.NotePrefixes) > 0 {
		cond, cargs := scopeClause("r", f.Sources, f.NotePrefixes)
		b.WriteString(" AND " + cond)
		args = append(args, cargs...)
	}
	if len(f.ExcludeSources) > 0 {
		ph := strings.Repeat("?,", len(f.ExcludeSources)-1) + "?"
		b.WriteString(" AND r.source NOT IN (" + ph + ")")
		for _, s := range f.ExcludeSources {
			args = append(args, s)
		}
	}
	if f.Type != "" {
		b.WriteString(" AND r.type = ?")
		args = append(args, f.Type)
	}
	if f.Status != "" {
		b.WriteString(" AND r.status = ?")
		args = append(args, f.Status)
	} else if f.ExcludeClosedActions {
		b.WriteString(" AND NOT (r.kind = 'note' AND r.source = 'actions' AND r.status IN ('done', 'cancelled'))")
	}
	if f.Tag != "" {
		b.WriteString(" AND EXISTS (SELECT 1 FROM tags t WHERE t.rec_id = r.rowid AND t.tag = ?)")
		args = append(args, f.Tag)
	}
	if f.SinceKey != "" {
		b.WriteString(" AND r.sort_ts <> '' AND r.sort_ts >= ?")
		args = append(args, f.SinceKey)
	}
	if f.UntilKey != "" {
		b.WriteString(" AND r.sort_ts <> '' AND r.sort_ts <= ?")
		args = append(args, f.UntilKey)
	}
	if len(f.LinksTo) > 0 {
		ph := strings.Repeat("?,", len(f.LinksTo)-1) + "?"
		b.WriteString(" AND EXISTS (SELECT 1 FROM links l WHERE l.src_id = r.rowid AND l.to_ref IN (" + ph + "))")
		for _, t := range f.LinksTo {
			args = append(args, t)
		}
	}
	if len(f.LinksFrom) > 0 {
		ph := strings.Repeat("?,", len(f.LinksFrom)-1) + "?"
		viewGuard := ""
		var vargs []any
		if f.ViewFilter != nil {
			if len(f.ViewFilter.Sources) == 0 && len(f.ViewFilter.NotePrefixes) == 0 {
				viewGuard = " AND 1=0"
			} else {
				cond, cargs := scopeClause("sr", f.ViewFilter.Sources, f.ViewFilter.NotePrefixes)
				viewGuard = " AND " + cond
				vargs = cargs
			}
		}
		b.WriteString(" AND EXISTS (SELECT 1 FROM links l JOIN records sr ON sr.rowid = l.src_id WHERE l.to_ref = r.ref AND sr.ref IN (" + ph + ")" + viewGuard + ")")
		for _, t := range f.LinksFrom {
			args = append(args, t)
		}
		args = append(args, vargs...)
	}
	return b.String(), args
}

func scopeClause(alias string, sources, notePrefixes []string) (string, []any) {
	var parts []string
	var args []any
	if len(sources) > 0 {
		ph := strings.Repeat("?,", len(sources)-1) + "?"
		parts = append(parts, alias+".source IN ("+ph+")")
		for _, s := range sources {
			args = append(args, s)
		}
	}
	for _, pfx := range notePrefixes {
		parts = append(parts, "("+alias+".kind = 'note' AND ("+alias+".ref = ? OR "+alias+".ref = ? OR ("+alias+".ref >= ? AND "+alias+".ref < ?)))")
		args = append(args, pfx, pfx+".md", pfx+"/", pfx+"0")
	}
	return "(" + strings.Join(parts, " OR ") + ")", args
}
