package index

import (
	"bytes"
	"context"
	"database/sql"
	"encoding/json/v2"
	"errors"
	"os"
	"strconv"
	"strings"
	"time"

	"github.com/fmind/brain-framework/v44/internal/fsx"
	"github.com/fmind/brain-framework/v44/internal/markdown"
	"github.com/fmind/brain-framework/v44/internal/model"
)

const (
	// MaxDeltaShifts caps per-source offset shifts eligible for incremental delta updates.
	MaxDeltaShifts = 1000
	// MaxDeltaDeletes caps per-source deletions eligible for incremental delta updates.
	MaxDeltaDeletes = 500
)

// SourceStat captures (mtimeNs, sizeBytes, ino, ftsIndexed) for freshness comparison.
type SourceStat struct {
	Source     string
	Rel        string
	MtimeNs    int64
	SizeBytes  int64
	Ino        uint64
	FTSIndexed bool
}

// DeltaChange describes records to delete, upsert, or offset-shift during SyncSourceDelta.
type DeltaChange struct {
	Source      string
	Rel         string
	PreStat     SourceStat
	PostStat    SourceStat
	FTSIndexed  bool
	AppendOnly  bool
	DeletedRefs []string
	Upserted    []IndexedEntry
	ShiftedOffs []OffsetShift
}

// IndexedEntry holds a parsed record along with its JSONL offset and byte length.
type IndexedEntry struct {
	Record model.Record
	Offset int64
	Length int64
}

// OffsetShift updates file_offset/byte_len for unchanged rows without re-tokenizing FTS5.
type OffsetShift struct {
	Ref    string
	Offset int64
	Length int64
}

// PrecompiledNote holds optional section spans and body text already parsed by bf build.
type PrecompiledNote struct {
	Body     string
	Sections []markdown.SectionSpan
}

// SyncAll incrementally reconciles .bf/cache/index.sqlite3 against all JSONL buckets
// under memories/, reusing precompiled note sections when supplied.
func SyncAll(ctx context.Context, store *fsx.Store, brainName, buildSig string, searchExclude map[string]bool, precompiled map[string]PrecompiledNote, alreadyLocked bool) error {
	if !alreadyLocked {
		lk, err := fsx.AcquireLock(store.Root(), CorpusLockRel, 30*time.Second)
		if err != nil {
			return err
		}
		defer func() { _ = lk.Release() }()
	}
	return withRWRetry(ctx, store, func(db *sql.DB) error {
		if err := ensureSchemaV8(ctx, db, brainName, buildSig); err != nil {
			return err
		}
		return syncAllInTx(ctx, store, db, brainName, buildSig, searchExclude, precompiled)
	})
}

// SyncSourceDelta updates a single source bucket incrementally when preStat matches
// the indexed row; returns applied=false if caller should fall back to SyncAll.
func SyncSourceDelta(ctx context.Context, store *fsx.Store, brainName, buildSig string, searchExclude map[string]bool, delta DeltaChange, alreadyLocked bool) (bool, error) {
	if !delta.AppendOnly && (len(delta.ShiftedOffs) > MaxDeltaShifts || len(delta.DeletedRefs) > MaxDeltaDeletes) {
		return false, nil
	}
	if !alreadyLocked {
		lk, err := fsx.AcquireLock(store.Root(), CorpusLockRel, 30*time.Second)
		if err != nil {
			return false, err
		}
		defer func() { _ = lk.Release() }()
	}
	applied := false
	err := withRWRetry(ctx, store, func(db *sql.DB) error {
		var uv int
		var sig string
		sigErr := db.QueryRowContext(ctx, "SELECT value FROM meta WHERE key = 'build_sig'").Scan(&sig)
		if err := db.QueryRowContext(ctx, "PRAGMA user_version").Scan(&uv); err != nil || uv != model.IndexSchemaVersion || sigErr != nil || sig != buildSig {
			if err := ensureSchemaV8(ctx, db, brainName, buildSig); err != nil {
				return err
			}
			if err := syncAllInTx(ctx, store, db, brainName, buildSig, searchExclude, nil); err != nil {
				return err
			}
			applied = true
			return nil
		}
		ok, err := applyDeltaInTx(ctx, store, db, delta)
		if err != nil {
			return err
		}
		applied = ok
		return nil
	})
	return applied, err
}

func withRWRetry(ctx context.Context, store *fsx.Store, fn func(db *sql.DB) error) error {
	for attempt := range 2 {
		db, err := openReadWrite(ctx, store)
		if err != nil {
			if attempt == 0 && (isCorruptSQLiteErr(err) || errors.Is(err, ErrStale)) {
				removeDBAndSidecars(store)
				continue
			}
			return err
		}
		err = fn(db)
		_ = db.Close()
		_ = store.Root().Chmod(CacheRel, fsx.FileModePrivate)
		if err == nil {
			return nil
		}
		if attempt == 0 && (isCorruptSQLiteErr(err) || errors.Is(err, ErrStale)) {
			removeDBAndSidecars(store)
			continue
		}
		return err
	}
	return errors.New("SQLite index sync failed after corruption recovery")
}

func ensureSchemaV8(ctx context.Context, db *sql.DB, brainName, buildSig string) error {
	var uv int
	if err := db.QueryRowContext(ctx, "PRAGMA user_version").Scan(&uv); err == nil && uv == model.IndexSchemaVersion {
		var sig string
		if serr := db.QueryRowContext(ctx, "SELECT value FROM meta WHERE key = 'build_sig'").Scan(&sig); serr == nil && sig == buildSig {
			return nil
		}
	}
	tx, err := db.BeginTx(ctx, nil)
	if err != nil {
		return err
	}
	defer func() { _ = tx.Rollback() }()
	drops, err := listSchemaDrops(ctx, tx)
	if err != nil {
		return err
	}
	for _, stmt := range drops {
		if _, err := tx.ExecContext(ctx, stmt); err != nil {
			return err
		}
	}
	if _, err := tx.ExecContext(ctx, ddlSchemaV8); err != nil {
		return err
	}
	if _, err := tx.ExecContext(ctx, "INSERT OR REPLACE INTO meta(key, value) VALUES('brain', ?), ('build_sig', ?)", brainName, buildSig); err != nil {
		return err
	}
	return tx.Commit()
}

// DiscoverBuckets lists all canonical JSONL buckets under memories/.
func DiscoverBuckets(store *fsx.Store, searchExclude map[string]bool) ([]SourceStat, error) {
	entries, err := fsx.ReadDirNoFollow(store.Root(), "memories", true)
	if err != nil {
		if fsx.IsNotExist(err) {
			return nil, nil
		}
		return nil, err
	}
	var out []SourceStat
	for _, e := range entries {
		name := e.Name()
		if !strings.HasSuffix(name, ".jsonl") {
			continue
		}
		src := strings.TrimSuffix(name, ".jsonl")
		if src != "_notes" && (!model.NameRe.MatchString(src) || model.ReservedMemorySources[src]) {
			continue
		}
		rel := "memories/" + name
		info, err := store.Root().Lstat(rel)
		if err != nil || info.Mode()&os.ModeSymlink != 0 || !info.Mode().IsRegular() {
			continue
		}
		mt, sz, ino := fsx.FileStat(info)
		out = append(out, SourceStat{
			Source:     src,
			Rel:        rel,
			MtimeNs:    mt,
			SizeBytes:  sz,
			Ino:        ino,
			FTSIndexed: src == "_notes" || !searchExclude[src],
		})
	}
	return out, nil
}

func syncAllInTx(ctx context.Context, store *fsx.Store, db *sql.DB, brainName, buildSig string, searchExclude map[string]bool, precompiled map[string]PrecompiledNote) error {
	buckets, err := DiscoverBuckets(store, searchExclude)
	if err != nil {
		return err
	}
	tx, err := db.BeginTx(ctx, nil)
	if err != nil {
		return err
	}
	defer func() { _ = tx.Rollback() }()

	if _, err := tx.ExecContext(ctx, "INSERT OR REPLACE INTO meta(key, value) VALUES('brain', ?), ('build_sig', ?)", brainName, buildSig); err != nil {
		return err
	}
	existing, err := loadIndexedSources(ctx, tx)
	if err != nil {
		return err
	}
	diskSet := make(map[string]bool, len(buckets))
	for _, b := range buckets {
		diskSet[b.Source] = true
		if prev, ok := existing[b.Source]; ok && prev == b {
			continue
		}
		if err := deleteSourceRows(ctx, tx, b.Source); err != nil {
			return err
		}
		if err := indexJSONLBucket(ctx, store, tx, b, precompiled); err != nil {
			return err
		}
	}
	for src := range existing {
		if !diskSet[src] {
			if err := deleteSourceRows(ctx, tx, src); err != nil {
				return err
			}
		}
	}
	if err := tx.Commit(); err != nil {
		return err
	}
	return maintainIndex(ctx, db)
}

func loadIndexedSources(ctx context.Context, tx *sql.Tx) (map[string]SourceStat, error) {
	rows, err := tx.QueryContext(ctx, "SELECT source, path, mtime_ns, size_bytes, ino, fts_indexed FROM sources")
	if err != nil {
		return nil, err
	}
	defer func() { _ = rows.Close() }()
	out := map[string]SourceStat{}
	for rows.Next() {
		var s SourceStat
		var ftsInt int
		if err := rows.Scan(&s.Source, &s.Rel, &s.MtimeNs, &s.SizeBytes, &s.Ino, &ftsInt); err != nil {
			return nil, err
		}
		s.FTSIndexed = ftsInt != 0
		out[s.Source] = s
	}
	return out, rows.Err()
}

func deleteSourceRows(ctx context.Context, tx *sql.Tx, source string) error {
	if source == "_notes" {
		if _, err := tx.ExecContext(ctx, "DELETE FROM fts WHERE rowid IN (SELECT rowid FROM records WHERE kind = 'note')"); err != nil {
			return err
		}
		if _, err := tx.ExecContext(ctx, "DELETE FROM sections_fts WHERE rowid IN (SELECT rowid FROM sections WHERE rec_id IN (SELECT rowid FROM records WHERE kind = 'note'))"); err != nil {
			return err
		}
		for _, q := range []string{
			"DELETE FROM sections WHERE rec_id IN (SELECT rowid FROM records WHERE kind = 'note')",
			"DELETE FROM note_tasks WHERE rec_id IN (SELECT rowid FROM records WHERE kind = 'note')",
			"DELETE FROM tags WHERE rec_id IN (SELECT rowid FROM records WHERE kind = 'note')",
			"DELETE FROM aliases WHERE rec_id IN (SELECT rowid FROM records WHERE kind = 'note')",
			"DELETE FROM links WHERE src_id IN (SELECT rowid FROM records WHERE kind = 'note')",
			"DELETE FROM records WHERE kind = 'note'",
			"DELETE FROM sources WHERE source = '_notes'",
		} {
			if _, err := tx.ExecContext(ctx, q); err != nil {
				return err
			}
		}
		return nil
	}
	if _, err := tx.ExecContext(ctx, "DELETE FROM fts WHERE rowid IN (SELECT rowid FROM records WHERE source = ?)", source); err != nil {
		return err
	}
	if _, err := tx.ExecContext(ctx, "DELETE FROM sections_fts WHERE rowid IN (SELECT rowid FROM sections WHERE rec_id IN (SELECT rowid FROM records WHERE source = ?))", source); err != nil {
		return err
	}
	for _, q := range []string{
		"DELETE FROM sections WHERE rec_id IN (SELECT rowid FROM records WHERE source = ?)",
		"DELETE FROM note_tasks WHERE rec_id IN (SELECT rowid FROM records WHERE source = ?)",
		"DELETE FROM tags WHERE rec_id IN (SELECT rowid FROM records WHERE source = ?)",
		"DELETE FROM aliases WHERE rec_id IN (SELECT rowid FROM records WHERE source = ?)",
		"DELETE FROM links WHERE src_id IN (SELECT rowid FROM records WHERE source = ?)",
		"DELETE FROM records WHERE source = ?",
		"DELETE FROM sources WHERE source = ?",
	} {
		if _, err := tx.ExecContext(ctx, q, source); err != nil {
			return err
		}
	}
	return nil
}

func deleteRefsRows(ctx context.Context, tx *sql.Tx, refs []string) error {
	if len(refs) == 0 {
		return nil
	}
	queries := []string{
		"DELETE FROM fts WHERE rowid IN (SELECT rowid FROM records WHERE ref = ?)",
		"DELETE FROM sections_fts WHERE rowid IN (SELECT rowid FROM sections WHERE rec_id IN (SELECT rowid FROM records WHERE ref = ?))",
		"DELETE FROM sections WHERE rec_id IN (SELECT rowid FROM records WHERE ref = ?)",
		"DELETE FROM note_tasks WHERE rec_id IN (SELECT rowid FROM records WHERE ref = ?)",
		"DELETE FROM tags WHERE rec_id IN (SELECT rowid FROM records WHERE ref = ?)",
		"DELETE FROM aliases WHERE rec_id IN (SELECT rowid FROM records WHERE ref = ?)",
		"DELETE FROM links WHERE src_id IN (SELECT rowid FROM records WHERE ref = ?)",
		"DELETE FROM records WHERE ref = ?",
	}
	for _, q := range queries {
		if err := execPreparedForRefs(ctx, tx, q, refs); err != nil {
			return err
		}
	}
	return nil
}

func execPreparedForRefs(ctx context.Context, tx *sql.Tx, query string, refs []string) error {
	st, err := tx.PrepareContext(ctx, query)
	if err != nil {
		return err
	}
	defer func() { _ = st.Close() }()
	for _, ref := range refs {
		if _, err := st.ExecContext(ctx, ref); err != nil {
			return err
		}
	}
	return nil
}

func applyDeltaInTx(ctx context.Context, store *fsx.Store, db *sql.DB, delta DeltaChange) (bool, error) {
	tx, err := db.BeginTx(ctx, nil)
	if err != nil {
		return false, err
	}
	defer func() { _ = tx.Rollback() }()
	var mt, sz int64
	var ino uint64
	var ftsInt int
	err = tx.QueryRowContext(ctx, "SELECT mtime_ns, size_bytes, ino, fts_indexed FROM sources WHERE source = ?", delta.Source).Scan(&mt, &sz, &ino, &ftsInt)
	if errors.Is(err, sql.ErrNoRows) {
		return false, nil
	}
	if err != nil {
		return false, err
	}
	if mt != delta.PreStat.MtimeNs || sz != delta.PreStat.SizeBytes || ino != delta.PreStat.Ino || (ftsInt != 0) != delta.FTSIndexed {
		return false, nil
	}
	if err := applyDeltaMutations(ctx, tx, delta); err != nil {
		return false, err
	}
	stmts, err := prepareInsertStmts(ctx, tx, store, nil)
	if err != nil {
		return false, err
	}
	defer stmts.close()
	for _, u := range delta.Upserted {
		if err := stmts.insertRecord(ctx, u.Record, delta.Source, u.Offset, u.Length, delta.FTSIndexed); err != nil {
			return false, err
		}
	}
	if err := updateDeltaSourceRow(ctx, tx, delta); err != nil {
		return false, err
	}
	if err := tx.Commit(); err != nil {
		return false, err
	}
	return true, maintainIndex(ctx, db)
}

func applyDeltaMutations(ctx context.Context, tx *sql.Tx, delta DeltaChange) error {
	if delta.AppendOnly {
		return nil
	}
	toDel := make([]string, 0, len(delta.DeletedRefs)+len(delta.Upserted))
	toDel = append(toDel, delta.DeletedRefs...)
	for _, u := range delta.Upserted {
		toDel = append(toDel, u.Record.Ref)
	}
	if err := deleteRefsRows(ctx, tx, toDel); err != nil {
		return err
	}
	if len(delta.ShiftedOffs) == 0 {
		return nil
	}
	updStmt, err := tx.PrepareContext(ctx, "UPDATE records SET file_offset = ?, byte_len = ? WHERE ref = ?")
	if err != nil {
		return err
	}
	defer func() { _ = updStmt.Close() }()
	for _, sh := range delta.ShiftedOffs {
		if _, err := updStmt.ExecContext(ctx, sh.Offset, sh.Length, sh.Ref); err != nil {
			return err
		}
	}
	return nil
}

func updateDeltaSourceRow(ctx context.Context, tx *sql.Tx, delta DeltaChange) error {
	var count int
	countSQL := "SELECT COUNT(*) FROM records WHERE source = ?"
	var countArgs []any
	if delta.Source == "_notes" {
		countSQL = "SELECT COUNT(*) FROM records WHERE kind = 'note'"
	} else {
		countArgs = []any{delta.Source}
	}
	if err := tx.QueryRowContext(ctx, countSQL, countArgs...).Scan(&count); err != nil {
		return err
	}
	ftsFlag := 0
	if delta.FTSIndexed {
		ftsFlag = 1
	}
	_, err := tx.ExecContext(ctx,
		"INSERT OR REPLACE INTO sources(source, path, mtime_ns, size_bytes, ino, record_count, synced_at, fts_indexed) VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
		delta.Source, bucketRelPath(delta.Source), delta.PostStat.MtimeNs, delta.PostStat.SizeBytes, delta.PostStat.Ino, count, model.NowUTC(time.Time{}), ftsFlag,
	)
	return err
}

func indexJSONLBucket(ctx context.Context, store *fsx.Store, tx *sql.Tx, b SourceStat, precompiled map[string]PrecompiledNote) error {
	f, info, err := fsx.OpenRegularNoFollow(store.Root(), b.Rel, true)
	if err != nil {
		if fsx.IsNotExist(err) {
			return nil
		}
		return err
	}
	defer func() { _ = f.Close() }()
	mt, sz, ino := fsx.FileStat(info)

	stmts, err := prepareInsertStmts(ctx, tx, store, precompiled)
	if err != nil {
		return err
	}
	defer stmts.close()

	count := 0
	scanErr := fsx.ScanJSONLLines(f, model.MaxFile, func(off int64, line []byte) error {
		trimmed := bytes.TrimSpace(line)
		if len(trimmed) == 0 {
			return nil
		}
		var rec model.Record
		if err := json.Unmarshal(trimmed, &rec); err != nil {
			return model.NewRuntimeError("corrupt_jsonl", b.Rel+": "+err.Error(), err)
		}
		if err := stmts.insertRecord(ctx, rec, b.Source, off, int64(len(line)), b.FTSIndexed); err != nil {
			return err
		}
		count++
		if count%syncChunkSize == 0 {
			return ctx.Err()
		}
		return nil
	})
	if scanErr != nil {
		return scanErr
	}
	ftsFlag := 0
	if b.FTSIndexed {
		ftsFlag = 1
	}
	_, err = tx.ExecContext(ctx,
		"INSERT OR REPLACE INTO sources(source, path, mtime_ns, size_bytes, ino, record_count, synced_at, fts_indexed) VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
		b.Source, bucketRelPath(b.Source), mt, sz, ino, count, model.NowUTC(time.Time{}), ftsFlag,
	)
	return err
}

type insertStmts struct {
	store       *fsx.Store
	precompiled map[string]PrecompiledNote
	rec         *sql.Stmt
	fts         *sql.Stmt
	tag         *sql.Stmt
	alias       *sql.Stmt
	link        *sql.Stmt
	sec         *sql.Stmt
	secFTS      *sql.Stmt
	task        *sql.Stmt
}

func listSchemaDrops(ctx context.Context, tx *sql.Tx) ([]string, error) {
	rows, err := tx.QueryContext(ctx, "SELECT type, name FROM sqlite_master WHERE type IN ('table', 'view', 'trigger') AND name NOT LIKE 'sqlite_%'")
	if err != nil {
		return nil, err
	}
	defer func() { _ = rows.Close() }()
	var drops []string
	for rows.Next() {
		var typ, name string
		if err := rows.Scan(&typ, &name); err != nil {
			return nil, err
		}
		quoted := `"` + strings.ReplaceAll(name, `"`, `""`) + `"`
		drops = append(drops, "DROP "+strings.ToUpper(typ)+" IF EXISTS "+quoted)
	}
	return drops, rows.Err()
}

func prepareInsertStmts(ctx context.Context, tx *sql.Tx, store *fsx.Store, precompiled map[string]PrecompiledNote) (_ *insertStmts, retErr error) {
	stmts := &insertStmts{store: store, precompiled: precompiled}
	defer func() {
		if retErr != nil {
			stmts.close()
		}
	}()
	var err error
	if stmts.rec, err = tx.PrepareContext(ctx, "INSERT INTO records(ref, source, kind, type, status, title, updated, eff_ts, sort_ts, ingested_at, stale_after, review_aliases, file_offset, byte_len) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"); err != nil {
		return nil, err
	}
	if stmts.fts, err = tx.PrepareContext(ctx, "INSERT INTO fts(rowid, title, description, tags, aliases, ref, text) VALUES(?, ?, ?, ?, ?, ?, ?)"); err != nil {
		return nil, err
	}
	if stmts.tag, err = tx.PrepareContext(ctx, "INSERT OR IGNORE INTO tags(tag, rec_id) VALUES(?, ?)"); err != nil {
		return nil, err
	}
	if stmts.alias, err = tx.PrepareContext(ctx, "INSERT OR IGNORE INTO aliases(alias, rec_id) VALUES(?, ?)"); err != nil {
		return nil, err
	}
	if stmts.link, err = tx.PrepareContext(ctx, "INSERT INTO links(src_id, to_ref, kind, anchor, section, rel) VALUES(?, ?, ?, ?, ?, ?)"); err != nil {
		return nil, err
	}
	if stmts.sec, err = tx.PrepareContext(ctx, "INSERT INTO sections(rec_id, anchor, title, level, ord, start_byte, byte_len, lines) VALUES(?, ?, ?, ?, ?, ?, ?, ?)"); err != nil {
		return nil, err
	}
	if stmts.secFTS, err = tx.PrepareContext(ctx, "INSERT INTO sections_fts(rowid, title, body) VALUES(?, ?, ?)"); err != nil {
		return nil, err
	}
	if stmts.task, err = tx.PrepareContext(ctx, "INSERT INTO note_tasks(rec_id, section, text, done, due) VALUES(?, ?, ?, ?, ?)"); err != nil {
		return nil, err
	}
	return stmts, nil
}

func (s *insertStmts) close() {
	for _, st := range []*sql.Stmt{s.rec, s.fts, s.tag, s.alias, s.link, s.sec, s.secFTS, s.task} {
		if st != nil {
			_ = st.Close()
		}
	}
}

func (s *insertStmts) insertRecord(ctx context.Context, rec model.Record, bucketSource string, off, length int64, ftsIndexed bool) error {
	ref := rec.Ref
	source := rec.Source
	if source == "" {
		source = bucketSource
	}
	effTS := rec.EffectiveTS()
	sortTS := model.TSKey(effTS, false)
	title := ""
	if rec.Kind == "note" {
		title = rec.Title
	}
	revFlag := 0
	if rec.ReviewAliases {
		revFlag = 1
	}
	res, err := s.rec.ExecContext(ctx, ref, source, rec.Kind, rec.Type, rec.Status, title, rec.Updated, effTS, sortTS, rec.IngestedAt, rec.StaleAfter, revFlag, off, length)
	if err != nil {
		return err
	}
	rowid, err := res.LastInsertId()
	if err != nil {
		return err
	}
	aliases := rec.CombinedAliases()
	if err := s.insertRecordRelations(ctx, rec, rowid, aliases); err != nil {
		return err
	}
	if !ftsIndexed {
		return nil
	}
	if _, err := s.fts.ExecContext(ctx, rowid,
		rec.Title,
		rec.Description,
		strings.Join(rec.Tags, " "),
		strings.Join(aliases, " "),
		ref,
		rec.Text,
	); err != nil {
		return err
	}
	if rec.Kind == "note" {
		return s.insertSections(ctx, rowid, ref)
	}
	return nil
}

func (s *insertStmts) insertRecordRelations(ctx context.Context, rec model.Record, recID int64, aliases []string) error {
	for _, t := range rec.Tags {
		if _, err := s.tag.ExecContext(ctx, t, recID); err != nil {
			return err
		}
	}
	for _, a := range aliases {
		if _, err := s.alias.ExecContext(ctx, a, recID); err != nil {
			return err
		}
	}
	for _, lk := range rec.Links {
		if _, err := s.link.ExecContext(ctx, recID, lk.To, lk.Kind, lk.Anchor, lk.Section, lk.Rel()); err != nil {
			return err
		}
	}
	if rec.Kind != "note" {
		return nil
	}
	for _, tk := range rec.Tasks {
		done := 0
		if tk.Done {
			done = 1
		}
		if _, err := s.task.ExecContext(ctx, recID, tk.Section, tk.Text, done, tk.Due()); err != nil {
			return err
		}
	}
	return nil
}

func (s *insertStmts) insertSections(ctx context.Context, recID int64, ref string) error {
	var body string
	var spans []markdown.SectionSpan
	if pre, ok := s.precompiled[ref]; ok {
		body = pre.Body
		spans = pre.Sections
	} else {
		if s.store == nil || !markdown.IsAllowedNotePath(ref) {
			return nil
		}
		raw, err := fsx.ReadRegular(s.store.Root(), ref, model.MaxNote, false)
		if err != nil {
			return nil //nolint:nilerr // missing/unreadable note skips section FTS rows
		}
		_, _, parsedBody, err := markdown.SplitFrontmatter(raw, ref, false)
		if err != nil {
			return nil //nolint:nilerr // frontmatter error skips section FTS rows
		}
		body = parsedBody
		spans = markdown.ParseMarkdownSections(body)
	}
	ord := 0
	for _, sp := range spans {
		if sp.Level < 2 {
			continue
		}
		res, err := s.sec.ExecContext(ctx, recID, sp.ID, sp.Title, sp.Level, ord, sp.StartByte, sp.Bytes, sp.Lines)
		if err != nil {
			return err
		}
		secID, err := res.LastInsertId()
		if err != nil {
			return err
		}
		leaf := ""
		if sp.StartByte >= 0 && sp.LeafEnd <= len(body) && sp.LeafEnd >= sp.StartByte {
			leaf = body[sp.StartByte:sp.LeafEnd]
		}
		if _, err := s.secFTS.ExecContext(ctx, secID, sp.Title, leaf); err != nil {
			return err
		}
		ord++
	}
	return nil
}

func maintainIndex(ctx context.Context, db *sql.DB) error {
	for _, stmt := range []string{
		"INSERT INTO fts(fts, rank) VALUES('merge', " + strconv.Itoa(mergeRank) + ")",
		"INSERT INTO sections_fts(sections_fts, rank) VALUES('merge', " + strconv.Itoa(mergeRank) + ")",
		"PRAGMA incremental_vacuum(" + strconv.Itoa(vacuumPages) + ")",
	} {
		if _, err := db.ExecContext(ctx, stmt); err != nil {
			return err
		}
	}
	return nil
}
