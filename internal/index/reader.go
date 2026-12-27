package index

import (
	"context"
	"database/sql"
	"encoding/json/v2"
	"errors"
	"fmt"
	"os"
	"strings"

	"github.com/fmind/brain-framework/v43/internal/fsx"
	"github.com/fmind/brain-framework/v43/internal/model"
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
	q := "SELECT r.ref, r.source FROM aliases a JOIN records r ON r.rowid = a.rec_id WHERE a.alias IN (" + placeholders + ") ORDER BY CASE WHEN r.kind = 'note' THEN 0 ELSE 1 END, r.ref ASC LIMIT 1"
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
	rows, err := r.db.QueryContext(ctx, "SELECT a.alias FROM aliases a JOIN records r ON r.rowid = a.rec_id WHERE r.ref = ?", ref)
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
