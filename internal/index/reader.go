package index

import (
	"context"
	"database/sql"
	"encoding/json/v2"
	"errors"
	"fmt"
	"maps"
	"os"
	"slices"
	"strings"
	"unicode"

	"github.com/fmind/brain-framework/v41/internal/fsx"
	"github.com/fmind/brain-framework/v41/internal/model"
)

// QueryClause represents one parsed FTS search clause.
type QueryClause struct {
	Text   string
	Phrase bool
	Prefix bool
}

// ViewScope restricts SQLite queries (including --links-from) to a view's allowlist.
type ViewScope struct {
	Sources      []string
	NotePrefixes []string
}

// SearchFilter specifies structured and full-text constraints for Reader.Search.
type SearchFilter struct {
	Query                string
	Clauses              []QueryClause
	Kind                 string
	Sources              []string // empty means all eligible
	NotePrefixes         []string // optional note ref prefixes (e.g. "actions/foo")
	ExcludeSources       []string
	ViewFilter           *ViewScope
	Type                 string
	Status               string
	ExcludeClosedActions bool
	Tag                  string
	SinceKey             string
	UntilKey             string
	LinksTo              []string
	LinksFrom            []string
	Limit                int // 0 means unlimited
}

// SearchHit holds a hydrated record with scoring and section attribution.
type SearchHit struct {
	Record       model.Record
	Score        float64
	Anchor       string
	SectionStart int
	SectionBytes int
	ExtraAnchors []string
	FileBytes    int64
}

// SectionHit holds one matching note section from sections_fts.
type SectionHit struct {
	Anchor    string
	StartByte int
	Bytes     int
}

// ReviewNode holds compact metadata for one record loaded directly from SQLite v7.
type ReviewNode struct {
	Ref           string
	Source        string
	Kind          string
	Type          string
	Status        string
	Title         string
	Updated       string
	EffTS         string
	SortTS        string
	IngestedAt    string
	StaleAfter    string
	ReviewAliases bool
	Aliases       []string
	Links         []ReviewLink
	Tasks         []model.Task
}

// ReviewLink holds one directed link edge for SQLite-backed bf review.
type ReviewLink struct {
	To      string
	Kind    string
	Anchor  string
	Section string
	Rel     string
}

// ReviewGraph holds all records, aliases, links, and tasks for bf review.
type ReviewGraph struct {
	Nodes map[string]*ReviewNode
}

// Reader wraps a strictly read-only SQLite cache connection with per-bucket freshness checks.
type Reader struct {
	store    *fsx.Store
	db       *sql.DB
	indexed  map[string]SourceStat
	buildSig string
	openErr  error
}

// OpenReader opens the cache read-only and validates sources.path against canonical bucket paths.
func OpenReader(ctx context.Context, store *fsx.Store) *Reader {
	r := &Reader{store: store}
	db, err := OpenReadOnly(ctx, store)
	if err != nil {
		r.openErr = err
		return r
	}
	rows, err := db.QueryContext(ctx, "SELECT source, path, mtime_ns, size_bytes, ino, fts_indexed FROM sources")
	if err != nil {
		_ = db.Close()
		r.openErr = err
		return r
	}
	defer func() { _ = rows.Close() }()
	indexed := map[string]SourceStat{}
	for rows.Next() {
		var s SourceStat
		var ftsInt int
		if err := rows.Scan(&s.Source, &s.Rel, &s.MtimeNs, &s.SizeBytes, &s.Ino, &ftsInt); err != nil {
			_ = db.Close()
			r.openErr = err
			return r
		}
		if (s.Source != "_notes" && !model.NameRe.MatchString(s.Source)) || s.Rel != bucketRelPath(s.Source) {
			_ = db.Close()
			r.openErr = fmt.Errorf("%w: tampered sources.path %q for source %q", ErrUnsafe, s.Rel, s.Source)
			return r
		}
		s.FTSIndexed = ftsInt != 0
		indexed[s.Source] = s
	}
	if err := rows.Err(); err != nil {
		_ = db.Close()
		r.openErr = err
		return r
	}
	var sig string
	_ = db.QueryRowContext(ctx, "SELECT value FROM meta WHERE key = 'build_sig'").Scan(&sig)
	r.db = db
	r.indexed = indexed
	r.buildSig = sig
	return r
}

// BuildSig returns the build signature recorded in SQLite meta, or "".
func (r *Reader) BuildSig() string {
	if r == nil {
		return ""
	}
	return r.buildSig
}

// Close closes the underlying read-only SQLite handle.
func (r *Reader) Close() error {
	if r == nil || r.db == nil {
		return nil
	}
	err := r.db.Close()
	r.db = nil
	return err
}

// Available reports whether a verified read-only SQLite connection is open.
func (r *Reader) Available() bool {
	return r != nil && r.db != nil
}

// Warning returns the non-fatal reason the cache was bypassed (excluding normal ErrStale).
func (r *Reader) Warning() string {
	if r == nil || r.openErr == nil || errors.Is(r.openErr, ErrStale) {
		return ""
	}
	return r.openErr.Error()
}

// IsFresh verifies whether disk buckets match the indexed SQLite sources metadata.
func (r *Reader) IsFresh(searchExclude map[string]bool, scopes []string) (bool, error) {
	if !r.Available() {
		return false, nil
	}
	disk, err := DiscoverBuckets(r.store, searchExclude)
	if err != nil {
		return false, err
	}
	diskMap := make(map[string]SourceStat, len(disk))
	for _, b := range disk {
		diskMap[b.Source] = b
	}
	if len(scopes) == 0 {
		if len(diskMap) != len(r.indexed) {
			return false, nil
		}
		for src, b := range diskMap {
			if prev, ok := r.indexed[src]; !ok || prev != b {
				return false, nil
			}
		}
		return true, nil
	}
	for _, src := range scopes {
		b, onDisk := diskMap[src]
		prev, inDB := r.indexed[src]
		if onDisk != inDB || (onDisk && prev != b) {
			return false, nil
		}
	}
	return true, nil
}

// HasNonFTSSource reports whether any requested source has fts_indexed == 0.
func (r *Reader) HasNonFTSSource(sources []string) bool {
	if !r.Available() || len(sources) == 0 {
		return false
	}
	for _, src := range sources {
		if s, ok := r.indexed[src]; ok && !s.FTSIndexed {
			return true
		}
	}
	return false
}

// LookupIndexedStat returns the stored SourceStat for source if indexed.
func (r *Reader) LookupIndexedStat(source string) (SourceStat, bool) {
	if !r.Available() {
		return SourceStat{}, false
	}
	s, ok := r.indexed[source]
	return s, ok
}

// SourceCounts returns indexed record counts keyed by bucket name ("_notes" or memory source).
func (r *Reader) SourceCounts(ctx context.Context) (map[string]int, error) {
	if !r.Available() {
		return nil, ErrStale
	}
	rows, err := r.db.QueryContext(ctx, "SELECT source, record_count FROM sources ORDER BY source ASC")
	if err != nil {
		return nil, err
	}
	defer func() { _ = rows.Close() }()
	out := map[string]int{}
	for rows.Next() {
		var src string
		var cnt int
		if err := rows.Scan(&src, &cnt); err != nil {
			return nil, err
		}
		out[src] = cnt
	}
	return out, rows.Err()
}

// SourceCount returns the indexed record count for one source bucket.
func (r *Reader) SourceCount(ctx context.Context, source string) (int, bool, error) {
	if !r.Available() {
		return 0, false, ErrStale
	}
	var cnt int
	err := r.db.QueryRowContext(ctx, "SELECT record_count FROM sources WHERE source = ?", source).Scan(&cnt)
	if errors.Is(err, sql.ErrNoRows) {
		return 0, false, nil
	}
	if err != nil {
		return 0, false, err
	}
	return cnt, true, nil
}

// LoadReviewGraph loads all records, aliases, links, and note tasks directly from SQLite v7.
func (r *Reader) LoadReviewGraph(ctx context.Context) (ReviewGraph, error) {
	if !r.Available() {
		return ReviewGraph{}, ErrStale
	}
	nodes, err := r.loadReviewNodes(ctx)
	if err != nil {
		return ReviewGraph{}, err
	}
	if err := r.loadReviewAliases(ctx, nodes); err != nil {
		return ReviewGraph{}, err
	}
	if err := r.loadReviewLinks(ctx, nodes); err != nil {
		return ReviewGraph{}, err
	}
	if err := r.loadReviewTasks(ctx, nodes); err != nil {
		return ReviewGraph{}, err
	}
	return ReviewGraph{Nodes: nodes}, nil
}

// LookupRef checks whether ref exists in the index and returns its hydrated typed record.
func (r *Reader) LookupRef(ctx context.Context, ref string) (model.Record, int64, bool, error) {
	if !r.Available() {
		return model.Record{}, 0, false, ErrStale
	}
	var source string
	var off, length int64
	err := r.db.QueryRowContext(ctx, "SELECT source, file_offset, byte_len FROM records WHERE ref = ?", ref).Scan(&source, &off, &length)
	if errors.Is(err, sql.ErrNoRows) {
		return model.Record{}, 0, false, nil
	}
	if err != nil {
		return model.Record{}, 0, false, err
	}
	rec, err := r.hydrateOne(source, ref, off, length)
	if err != nil {
		return model.Record{}, 0, false, err
	}
	return rec, length, true, nil
}

// FindByAlias resolves an alias (preferring notes over memories, then alphabetical ref).
func (r *Reader) FindByAlias(ctx context.Context, variants []string) (ref, source string, found bool, err error) {
	if !r.Available() || len(variants) == 0 {
		return "", "", false, ErrStale
	}
	placeholders := strings.Repeat("?,", len(variants)-1) + "?"
	args := make([]any, len(variants))
	for i, v := range variants {
		args[i] = v
	}
	q := "SELECT r.ref, r.source FROM aliases a JOIN records r ON r.ref = a.ref WHERE a.alias IN (" + placeholders + ") ORDER BY CASE WHEN r.kind = 'note' THEN 0 ELSE 1 END, r.ref ASC LIMIT 1"
	err = r.db.QueryRowContext(ctx, q, args...).Scan(&ref, &source)
	if errors.Is(err, sql.ErrNoRows) {
		return "", "", false, nil
	}
	if err != nil {
		return "", "", false, err
	}
	return ref, source, true, nil
}

// RefsExist checks existence of a batch of refs using the SQLite records table.
func (r *Reader) RefsExist(ctx context.Context, refs []string) (map[string]bool, error) {
	out := make(map[string]bool, len(refs))
	if !r.Available() || len(refs) == 0 {
		return out, ErrStale
	}
	const batch = 500
	for i := 0; i < len(refs); i += batch {
		if err := r.collectExistingRefs(ctx, refs[i:min(i+batch, len(refs))], out); err != nil {
			return nil, err
		}
	}
	return out, nil
}

// AliasesByRef returns aliases mapped to a ref from the SQLite index.
func (r *Reader) AliasesByRef(ctx context.Context, ref string) ([]string, error) {
	if !r.Available() {
		return nil, ErrStale
	}
	rows, err := r.db.QueryContext(ctx, "SELECT alias FROM aliases WHERE ref = ?", ref)
	if err != nil {
		return nil, err
	}
	defer func() { _ = rows.Close() }()
	var out []string
	for rows.Next() {
		var a string
		if err := rows.Scan(&a); err != nil {
			return nil, err
		}
		out = append(out, a)
	}
	return out, rows.Err()
}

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

// Search executes a structured or FTS5 BM25 query and hydrates hits via pread.
func (r *Reader) Search(ctx context.Context, filter SearchFilter) ([]SearchHit, int, error) {
	if !r.Available() {
		return nil, 0, ErrStale
	}
	ftsExpr := BuildFTSQuery(filter.Clauses)
	where, args := buildWhereSQL(filter)

	var selectSQL string
	if ftsExpr != "" {
		selectSQL = "WITH matched AS (" +
			"SELECT r.ref, r.source, r.kind, r.file_offset, r.byte_len, r.sort_ts, " +
			"(bm25(fts, 10.0, 5.0, 3.0, 4.0, 2.0, 1.0) * CASE WHEN r.kind = 'note' THEN 2.5 ELSE 1.0 END) AS score " +
			"FROM fts JOIN records r ON r.rowid = fts.rowid WHERE fts MATCH ? " + where +
			") SELECT ref, source, kind, file_offset, byte_len, score, COUNT(*) OVER() AS total_count " +
			"FROM matched ORDER BY score ASC, sort_ts DESC, ref ASC"
		args = append([]any{ftsExpr}, args...)
	} else {
		selectSQL = "SELECT r.ref, r.source, r.kind, r.file_offset, r.byte_len, 0.0 AS score, " +
			"COUNT(*) OVER() AS total_count " +
			"FROM records r WHERE 1=1 " + where +
			" ORDER BY CASE WHEN r.kind = 'note' THEN 0 ELSE 1 END, r.sort_ts DESC, r.ref ASC"
	}

	if filter.Limit > 0 {
		selectSQL += fmt.Sprintf(" LIMIT %d", filter.Limit)
	}
	rawRows, err := r.queryRawRows(ctx, selectSQL, args)
	if err != nil {
		return nil, 0, err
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

func (r *Reader) loadReviewNodes(ctx context.Context) (map[string]*ReviewNode, error) {
	nodes := map[string]*ReviewNode{}
	rows, err := r.db.QueryContext(ctx, "SELECT ref, source, kind, type, status, title, updated, eff_ts, sort_ts, ingested_at, stale_after, review_aliases FROM records")
	if err != nil {
		return nil, err
	}
	defer func() { _ = rows.Close() }()
	for rows.Next() {
		var n ReviewNode
		var rev int
		if err := rows.Scan(&n.Ref, &n.Source, &n.Kind, &n.Type, &n.Status, &n.Title, &n.Updated, &n.EffTS, &n.SortTS, &n.IngestedAt, &n.StaleAfter, &rev); err != nil {
			return nil, err
		}
		n.ReviewAliases = rev != 0
		nodes[n.Ref] = &n
	}
	return nodes, rows.Err()
}

func (r *Reader) loadReviewAliases(ctx context.Context, nodes map[string]*ReviewNode) error {
	rows, err := r.db.QueryContext(ctx, "SELECT ref, alias FROM aliases")
	if err != nil {
		return err
	}
	defer func() { _ = rows.Close() }()
	for rows.Next() {
		var ref, alias string
		if err := rows.Scan(&ref, &alias); err != nil {
			return err
		}
		if n, ok := nodes[ref]; ok {
			n.Aliases = append(n.Aliases, alias)
		}
	}
	return rows.Err()
}

func (r *Reader) loadReviewLinks(ctx context.Context, nodes map[string]*ReviewNode) error {
	rows, err := r.db.QueryContext(ctx, "SELECT src_ref, to_ref, kind, anchor, section, rel FROM links")
	if err != nil {
		return err
	}
	defer func() { _ = rows.Close() }()
	for rows.Next() {
		var src string
		var lk ReviewLink
		if err := rows.Scan(&src, &lk.To, &lk.Kind, &lk.Anchor, &lk.Section, &lk.Rel); err != nil {
			return err
		}
		if n, ok := nodes[src]; ok {
			n.Links = append(n.Links, lk)
		}
	}
	return rows.Err()
}

func (r *Reader) loadReviewTasks(ctx context.Context, nodes map[string]*ReviewNode) error {
	rows, err := r.db.QueryContext(ctx, "SELECT ref, section, text, done, due FROM note_tasks")
	if err != nil {
		return err
	}
	defer func() { _ = rows.Close() }()
	for rows.Next() {
		var ref, due string
		var tk model.Task
		var done int
		if err := rows.Scan(&ref, &tk.Section, &tk.Text, &done, &due); err != nil {
			return err
		}
		tk.Done = done != 0
		if due != "" {
			tk.Meta = map[string]string{"due": due}
		}
		if n, ok := nodes[ref]; ok {
			n.Tasks = append(n.Tasks, tk)
		}
	}
	return rows.Err()
}

func (r *Reader) loadNoteSections(ctx context.Context, rawRows []rawHitRow, ftsExpr string, clauses []QueryClause) (map[string][]SectionHit, error) {
	if ftsExpr == "" {
		return map[string][]SectionHit{}, nil
	}
	noteRefs := make([]string, 0, len(rawRows))
	for _, rr := range rawRows {
		if rr.kind == "note" {
			noteRefs = append(noteRefs, rr.ref)
		}
	}
	if len(noteRefs) == 0 {
		return map[string][]SectionHit{}, nil
	}
	secByRef, err := r.matchingSectionsBatch(ctx, noteRefs, ftsExpr)
	if err != nil {
		return nil, err
	}
	if len(clauses) <= 1 {
		return secByRef, nil
	}
	var unmatched []string
	for _, ref := range noteRefs {
		if len(secByRef[ref]) == 0 {
			unmatched = append(unmatched, ref)
		}
	}
	if len(unmatched) == 0 {
		return secByRef, nil
	}
	orByRef, err := r.matchingSectionsORRanked(ctx, unmatched, clauses)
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

func (r *Reader) matchingSectionsORRanked(ctx context.Context, refs []string, clauses []QueryClause) (map[string][]SectionHit, error) {
	ftsExpr := buildFTSQueryOp(clauses, " OR ")
	byRef := make(map[string][]scoredSection, len(refs))
	const chunkSize = 400
	for start := 0; start < len(refs); start += chunkSize {
		chunk := refs[start:min(start+chunkSize, len(refs))]
		counts, err := r.collectSectionClauseCounts(ctx, chunk, clauses)
		if err != nil {
			return nil, err
		}
		if err := r.collectSectionORChunk(ctx, chunk, ftsExpr, counts, byRef); err != nil {
			return nil, err
		}
	}
	return topRankedSections(byRef), nil
}

func (r *Reader) collectSectionClauseCounts(ctx context.Context, chunk []string, clauses []QueryClause) (map[int64]int, error) {
	counts := map[int64]int{}
	ph := strings.Repeat("?,", len(chunk)-1) + "?"
	baseArgs := make([]any, len(chunk)+1)
	for i, ref := range chunk {
		baseArgs[i] = ref
	}
	q := "SELECT s.rowid FROM sections_fts JOIN sections s ON s.rowid = sections_fts.rowid WHERE s.ref IN (" + ph + ") AND sections_fts MATCH ?"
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

func (r *Reader) collectSectionORChunk(ctx context.Context, chunk []string, ftsExpr string, counts map[int64]int, byRef map[string][]scoredSection) error {
	ph := strings.Repeat("?,", len(chunk)-1) + "?"
	args := make([]any, 0, len(chunk)+1)
	for _, ref := range chunk {
		args = append(args, ref)
	}
	args = append(args, ftsExpr)
	rows, err := r.db.QueryContext(ctx, "SELECT s.rowid, s.ref, s.anchor, s.start_byte, s.byte_len, s.ord FROM sections_fts JOIN sections s ON s.rowid = sections_fts.rowid WHERE s.ref IN ("+ph+") AND sections_fts MATCH ? ORDER BY s.ref ASC, s.ord ASC", args...) //nolint:gosec // parameterized placeholders only
	if err != nil {
		return err
	}
	defer func() { _ = rows.Close() }()
	for rows.Next() {
		var rowid int64
		var ref string
		var sh SectionHit
		var ord int
		if err := rows.Scan(&rowid, &ref, &sh.Anchor, &sh.StartByte, &sh.Bytes, &ord); err != nil {
			return err
		}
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
		if err := rows.Scan(&rr.ref, &rr.source, &rr.kind, &rr.off, &rr.length, &rr.score, &rr.total); err != nil {
			return nil, err
		}
		out = append(out, rr)
	}
	return out, rows.Err()
}

func (r *Reader) collectExistingRefs(ctx context.Context, chunk []string, out map[string]bool) error {
	ph := strings.Repeat("?,", len(chunk)-1) + "?"
	args := make([]any, len(chunk))
	for j, ref := range chunk {
		args[j] = ref
	}
	rows, err := r.db.QueryContext(ctx, "SELECT ref FROM records WHERE ref IN ("+ph+")", args...) //nolint:gosec // parameterized placeholders only
	if err != nil {
		return err
	}
	defer func() { _ = rows.Close() }()
	for rows.Next() {
		var ref string
		if err := rows.Scan(&ref); err != nil {
			return err
		}
		out[ref] = true
	}
	return rows.Err()
}

func (r *Reader) matchingSectionsBatch(ctx context.Context, refs []string, ftsExpr string) (map[string][]SectionHit, error) {
	const chunkSize = 400
	out := make(map[string][]SectionHit, len(refs))
	for start := 0; start < len(refs); start += chunkSize {
		chunk := refs[start:min(start+chunkSize, len(refs))]
		if err := r.collectSectionChunk(ctx, chunk, ftsExpr, out); err != nil {
			return nil, err
		}
	}
	return out, nil
}

func (r *Reader) collectSectionChunk(ctx context.Context, chunk []string, ftsExpr string, out map[string][]SectionHit) error {
	ph := strings.Repeat("?,", len(chunk)-1) + "?"
	args := make([]any, 0, len(chunk)+1)
	for _, ref := range chunk {
		args = append(args, ref)
	}
	args = append(args, ftsExpr)
	rows, err := r.db.QueryContext(ctx, "SELECT s.ref, s.anchor, s.start_byte, s.byte_len FROM sections_fts JOIN sections s ON s.rowid = sections_fts.rowid WHERE s.ref IN ("+ph+") AND sections_fts MATCH ? ORDER BY s.ref ASC, s.ord ASC", args...) //nolint:gosec // parameterized placeholders only
	if err != nil {
		return err
	}
	defer func() { _ = rows.Close() }()
	for rows.Next() {
		var ref string
		var sh SectionHit
		if err := rows.Scan(&ref, &sh.Anchor, &sh.StartByte, &sh.Bytes); err != nil {
			return err
		}
		if len(out[ref]) < 3 {
			out[ref] = append(out[ref], sh)
		}
	}
	return rows.Err()
}

type openBucket struct {
	file *os.File
	stat SourceStat
}

func (r *Reader) hydrateCached(cache map[string]*openBucket, source, ref string, off, length int64) (model.Record, error) {
	bucket := source
	if model.IsNoteDir(source) {
		bucket = "_notes"
	}
	ob, ok := cache[bucket]
	if !ok {
		stat, indexed := r.indexed[bucket]
		if !indexed {
			return model.Record{}, ErrStale
		}
		rel := bucketRelPath(bucket)
		f, info, err := fsx.OpenRegularNoFollow(r.store.Root(), rel, true)
		if err != nil {
			return model.Record{}, ErrStale
		}
		mt, sz, ino := fsx.FileStat(info)
		if mt != stat.MtimeNs || sz != stat.SizeBytes || ino != stat.Ino || sz > model.MaxFile {
			_ = f.Close()
			return model.Record{}, ErrStale
		}
		ob = &openBucket{file: f, stat: stat}
		cache[bucket] = ob
	}
	return hydrateFromFile(ob.file, ob.stat.SizeBytes, source, ref, off, length)
}

func (r *Reader) hydrateOne(source, ref string, off, length int64) (model.Record, error) {
	bucket := source
	if model.IsNoteDir(source) {
		bucket = "_notes"
	}
	stat, ok := r.indexed[bucket]
	if !ok {
		return model.Record{}, ErrStale
	}
	rel := bucketRelPath(bucket)
	f, info, err := fsx.OpenRegularNoFollow(r.store.Root(), rel, true)
	if err != nil {
		return model.Record{}, ErrStale
	}
	defer func() { _ = f.Close() }()
	mt, sz, ino := fsx.FileStat(info)
	if mt != stat.MtimeNs || sz != stat.SizeBytes || ino != stat.Ino || sz > model.MaxFile {
		return model.Record{}, ErrStale
	}
	return hydrateFromFile(f, sz, source, ref, off, length)
}

func hydrateFromFile(f *os.File, sz int64, source, ref string, off, length int64) (model.Record, error) {
	if off < 0 || length <= 0 || off > sz || length > sz-off {
		return model.Record{}, ErrStale
	}
	raw, err := fsx.PreadExact(f, off, length)
	if err != nil {
		return model.Record{}, ErrStale
	}
	var rec model.Record
	if err := json.Unmarshal(raw, &rec); err != nil {
		return model.Record{}, ErrStale
	}
	if rec.Ref != ref || rec.Source != source {
		return model.Record{}, ErrStale
	}
	return rec, nil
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
		b.WriteString(" AND EXISTS (SELECT 1 FROM tags t WHERE t.ref = r.ref AND t.tag = ?)")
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
		b.WriteString(" AND EXISTS (SELECT 1 FROM links l WHERE l.src_ref = r.ref AND l.to_ref IN (" + ph + "))")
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
				viewGuard = " AND EXISTS (SELECT 1 FROM records sr WHERE sr.ref = l.src_ref AND " + cond + ")"
				vargs = cargs
			}
		}
		b.WriteString(" AND EXISTS (SELECT 1 FROM links l WHERE l.to_ref = r.ref AND l.src_ref IN (" + ph + ")" + viewGuard + ")")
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
