// Package index manages the disposable SQLite FTS5 cache v8 (.bf/cache/index.sqlite3)
// with read-only header/sidecar security gates, strict DDL allowlisting, section-level
// FTS5 spans, review metadata/tasks, streaming delta sync, and pread JSONL hydration.
package index

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"syscall"

	_ "modernc.org/sqlite" // Register pure-Go SQLite driver (CGO_ENABLED=0).

	"github.com/fmind/brain-framework/v43/internal/fsx"
	"github.com/fmind/brain-framework/v43/internal/model"
)

const (
	// CacheRel is the brain-relative path of the disposable SQLite cache.
	CacheRel = ".bf/cache/index.sqlite3"
	// CorpusLockRel is the unified brain-relative lock serializing note builds and index syncs.
	CorpusLockRel = ".bf/locks/corpus.lock"
	// NoteBoost multiplies note BM25 scores relative to memory records.
	NoteBoost = 2.5

	syncChunkSize = 2000
	mergeRank     = 16
	vacuumPages   = 256
)

var (
	// ErrStale indicates the cache is missing, mismatched, or behind disk JSONL files.
	ErrStale = errors.New("search index is stale")
	// ErrUnsafe indicates the cache failed security validation (WAL, sidecars, mode, triggers/views, or unexpected schema).
	ErrUnsafe = errors.New("search index failed security validation")

	sidecarSuffixes = []string{"-journal", "-wal", "-shm"}

	expectedTableDDL = map[string]string{
		"meta":       "CREATE TABLE meta ( key TEXT PRIMARY KEY, value TEXT NOT NULL )",
		"sources":    "CREATE TABLE sources ( source TEXT PRIMARY KEY, path TEXT NOT NULL, mtime_ns INTEGER NOT NULL, size_bytes INTEGER NOT NULL, ino INTEGER NOT NULL, record_count INTEGER NOT NULL, synced_at TEXT NOT NULL, fts_indexed INTEGER NOT NULL DEFAULT 1 )",
		"records":    "CREATE TABLE records ( rowid INTEGER PRIMARY KEY, ref TEXT NOT NULL UNIQUE, source TEXT NOT NULL, kind TEXT NOT NULL, type TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT '', title TEXT NOT NULL DEFAULT '', updated TEXT NOT NULL DEFAULT '', eff_ts TEXT NOT NULL DEFAULT '', sort_ts TEXT NOT NULL DEFAULT '', ingested_at TEXT NOT NULL DEFAULT '', stale_after TEXT NOT NULL DEFAULT '', review_aliases INTEGER NOT NULL DEFAULT 0, file_offset INTEGER NOT NULL, byte_len INTEGER NOT NULL )",
		"tags":       "CREATE TABLE tags ( tag TEXT NOT NULL, rec_id INTEGER NOT NULL, PRIMARY KEY (tag, rec_id) ) WITHOUT ROWID",
		"aliases":    "CREATE TABLE aliases ( alias TEXT NOT NULL, rec_id INTEGER NOT NULL, PRIMARY KEY (alias, rec_id) ) WITHOUT ROWID",
		"links":      "CREATE TABLE links ( src_id INTEGER NOT NULL, to_ref TEXT NOT NULL, kind TEXT NOT NULL, anchor TEXT NOT NULL DEFAULT '', section TEXT NOT NULL DEFAULT '', rel TEXT NOT NULL DEFAULT '' )",
		"sections":   "CREATE TABLE sections ( rowid INTEGER PRIMARY KEY, rec_id INTEGER NOT NULL, anchor TEXT NOT NULL, title TEXT NOT NULL, level INTEGER NOT NULL, ord INTEGER NOT NULL, start_byte INTEGER NOT NULL, byte_len INTEGER NOT NULL, lines INTEGER NOT NULL )",
		"note_tasks": "CREATE TABLE note_tasks ( rec_id INTEGER NOT NULL, section TEXT NOT NULL DEFAULT '', text TEXT NOT NULL, done INTEGER NOT NULL DEFAULT 0, due TEXT NOT NULL DEFAULT '' )",
	}

	expectedIndexDDL = map[string]string{
		"idx_records_source": "CREATE INDEX idx_records_source ON records(source)",
		"idx_records_kind":   "CREATE INDEX idx_records_kind ON records(kind) WHERE kind = 'note'",
		"idx_records_type":   "CREATE INDEX idx_records_type ON records(type) WHERE type <> ''",
		"idx_records_status": "CREATE INDEX idx_records_status ON records(status) WHERE status <> ''",
		"idx_tags_rec":       "CREATE INDEX idx_tags_rec ON tags(rec_id)",
		"idx_aliases_rec":    "CREATE INDEX idx_aliases_rec ON aliases(rec_id)",
		"idx_links_src":      "CREATE INDEX idx_links_src ON links(src_id)",
		"idx_links_to":       "CREATE INDEX idx_links_to ON links(to_ref)",
		"idx_sections_rec":   "CREATE INDEX idx_sections_rec ON sections(rec_id)",
		"idx_note_tasks_rec": "CREATE INDEX idx_note_tasks_rec ON note_tasks(rec_id)",
		"idx_note_tasks_due": "CREATE INDEX idx_note_tasks_due ON note_tasks(due) WHERE due <> ''",
	}

	expectedFTSTableDDL = map[string]string{
		"fts":                  "CREATE VIRTUAL TABLE fts USING fts5(title, description, tags, aliases, ref, text, content='', contentless_delete=1, tokenize='unicode61 remove_diacritics 2')",
		"fts_config":           "CREATE TABLE 'fts_config'(k PRIMARY KEY, v) WITHOUT ROWID",
		"fts_data":             "CREATE TABLE 'fts_data'(id INTEGER PRIMARY KEY, block BLOB)",
		"fts_docsize":          "CREATE TABLE 'fts_docsize'(id INTEGER PRIMARY KEY, sz BLOB, origin INTEGER)",
		"fts_idx":              "CREATE TABLE 'fts_idx'(segid, term, pgno, PRIMARY KEY(segid, term)) WITHOUT ROWID",
		"sections_fts":         "CREATE VIRTUAL TABLE sections_fts USING fts5(title, body, content='', contentless_delete=1, tokenize='unicode61 remove_diacritics 2')",
		"sections_fts_config":  "CREATE TABLE 'sections_fts_config'(k PRIMARY KEY, v) WITHOUT ROWID",
		"sections_fts_data":    "CREATE TABLE 'sections_fts_data'(id INTEGER PRIMARY KEY, block BLOB)",
		"sections_fts_docsize": "CREATE TABLE 'sections_fts_docsize'(id INTEGER PRIMARY KEY, sz BLOB, origin INTEGER)",
		"sections_fts_idx":     "CREATE TABLE 'sections_fts_idx'(segid, term, pgno, PRIMARY KEY(segid, term)) WITHOUT ROWID",
	}

	corruptCodes = map[int]bool{
		11: true, // SQLITE_CORRUPT
		24: true, // SQLITE_FORMAT
		26: true, // SQLITE_NOTADB
	}
)

const ddlSchemaV8 = `
CREATE TABLE meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE sources (
    source       TEXT PRIMARY KEY,
    path         TEXT NOT NULL,
    mtime_ns     INTEGER NOT NULL,
    size_bytes   INTEGER NOT NULL,
    ino          INTEGER NOT NULL,
    record_count INTEGER NOT NULL,
    synced_at    TEXT NOT NULL,
    fts_indexed  INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE records (
    rowid          INTEGER PRIMARY KEY,
    ref            TEXT NOT NULL UNIQUE,
    source         TEXT NOT NULL,
    kind           TEXT NOT NULL,
    type           TEXT NOT NULL DEFAULT '',
    status         TEXT NOT NULL DEFAULT '',
    title          TEXT NOT NULL DEFAULT '',
    updated        TEXT NOT NULL DEFAULT '',
    eff_ts         TEXT NOT NULL DEFAULT '',
    sort_ts        TEXT NOT NULL DEFAULT '',
    ingested_at    TEXT NOT NULL DEFAULT '',
    stale_after    TEXT NOT NULL DEFAULT '',
    review_aliases INTEGER NOT NULL DEFAULT 0,
    file_offset    INTEGER NOT NULL,
    byte_len       INTEGER NOT NULL
);
CREATE INDEX idx_records_source ON records(source);
CREATE INDEX idx_records_kind   ON records(kind)   WHERE kind = 'note';
CREATE INDEX idx_records_type   ON records(type)   WHERE type <> '';
CREATE INDEX idx_records_status ON records(status) WHERE status <> '';
CREATE TABLE tags (
    tag    TEXT NOT NULL,
    rec_id INTEGER NOT NULL,
    PRIMARY KEY (tag, rec_id)
) WITHOUT ROWID;
CREATE INDEX idx_tags_rec ON tags(rec_id);
CREATE TABLE aliases (
    alias  TEXT NOT NULL,
    rec_id INTEGER NOT NULL,
    PRIMARY KEY (alias, rec_id)
) WITHOUT ROWID;
CREATE INDEX idx_aliases_rec ON aliases(rec_id);
CREATE TABLE links (
    src_id  INTEGER NOT NULL,
    to_ref  TEXT NOT NULL,
    kind    TEXT NOT NULL,
    anchor  TEXT NOT NULL DEFAULT '',
    section TEXT NOT NULL DEFAULT '',
    rel     TEXT NOT NULL DEFAULT ''
);
CREATE INDEX idx_links_src ON links(src_id);
CREATE INDEX idx_links_to  ON links(to_ref);
CREATE TABLE sections (
    rowid      INTEGER PRIMARY KEY,
    rec_id     INTEGER NOT NULL,
    anchor     TEXT NOT NULL,
    title      TEXT NOT NULL,
    level      INTEGER NOT NULL,
    ord        INTEGER NOT NULL,
    start_byte INTEGER NOT NULL,
    byte_len   INTEGER NOT NULL,
    lines      INTEGER NOT NULL
);
CREATE INDEX idx_sections_rec ON sections(rec_id);
CREATE TABLE note_tasks (
    rec_id  INTEGER NOT NULL,
    section TEXT NOT NULL DEFAULT '',
    text    TEXT NOT NULL,
    done    INTEGER NOT NULL DEFAULT 0,
    due     TEXT NOT NULL DEFAULT ''
);
CREATE INDEX idx_note_tasks_rec ON note_tasks(rec_id);
CREATE INDEX idx_note_tasks_due ON note_tasks(due) WHERE due <> '';
CREATE VIRTUAL TABLE fts USING fts5(
    title, description, tags, aliases, ref, text,
    content='', contentless_delete=1,
    tokenize='unicode61 remove_diacritics 2'
);
CREATE VIRTUAL TABLE sections_fts USING fts5(
    title, body,
    content='', contentless_delete=1,
    tokenize='unicode61 remove_diacritics 2'
);
PRAGMA user_version = 8;
`

func sqliteURI(absPath string, readOnly bool) string {
	u := url.URL{Scheme: "file", Path: filepath.ToSlash(absPath)}
	q := u.Query()
	q.Add("_pragma", "trusted_schema(0)")
	if readOnly {
		q.Set("mode", "ro")
		q.Add("_pragma", "query_only(1)")
	} else {
		q.Add("_pragma", "busy_timeout(5000)")
	}
	u.RawQuery = q.Encode()
	return u.String()
}

func bucketRelPath(source string) string {
	return filepath.ToSlash(filepath.Join("memories", source+".jsonl"))
}

func checkPrivateDir(store *fsx.Store, rel string) error {
	info, err := store.Root().Lstat(rel)
	if err != nil {
		return err
	}
	if info.Mode()&os.ModeSymlink != 0 || !info.IsDir() {
		return fmt.Errorf("%w: %s is not a real directory", ErrUnsafe, rel)
	}
	if err := fsx.CheckPrivateInfo(info, rel); err != nil {
		return fmt.Errorf("%w: %w", ErrUnsafe, err)
	}
	return nil
}

// CheckDBFiles validates .bf/.bf/cache directories and the SQLite cache file
// (no symlinks, regular, owner UID, mode 0600) and optionally rejects sidecars.
func CheckDBFiles(store *fsx.Store, rejectSidecars bool) (os.FileInfo, error) {
	for _, dir := range []string{".bf", ".bf/cache"} {
		if err := checkPrivateDir(store, dir); err != nil {
			if fsx.IsNotExist(err) {
				return nil, ErrStale
			}
			return nil, err
		}
	}
	f, info, err := fsx.OpenRegularNoFollow(store.Root(), CacheRel, true)
	if err != nil {
		if fsx.IsNotExist(err) {
			return nil, ErrStale
		}
		return nil, fmt.Errorf("%w: %w", ErrUnsafe, err)
	}
	header := make([]byte, 20)
	n, readErr := f.ReadAt(header, 0)
	closeErr := f.Close()
	if err := errors.Join(readErr, closeErr); err != nil || n < 20 {
		return nil, fmt.Errorf("%w: invalid SQLite header", ErrUnsafe)
	}
	if string(header[:16]) != "SQLite format 3\x00" {
		return nil, fmt.Errorf("%w: not a SQLite database", ErrUnsafe)
	}
	if header[18] != 0x01 || header[19] != 0x01 {
		return nil, fmt.Errorf("%w: unsupported SQLite journal header %02x%02x (expected rollback 0101)", ErrUnsafe, header[18], header[19])
	}
	if rejectSidecars {
		for _, sfx := range sidecarSuffixes {
			if _, err := store.Root().Lstat(CacheRel + sfx); err == nil {
				return nil, fmt.Errorf("%w: unexpected SQLite sidecar %s%s", ErrUnsafe, CacheRel, sfx)
			} else if !fsx.IsNotExist(err) {
				return nil, fmt.Errorf("%w: inspect sidecar: %w", ErrUnsafe, err)
			}
		}
	}
	return info, nil
}

// OpenReadOnly opens .bf/cache/index.sqlite3 strictly read-only after passing
// all file, sidecar, rollback-header, trusted_schema, query_only, version, and
// schema-allowlist security checks.
func OpenReadOnly(ctx context.Context, store *fsx.Store) (*sql.DB, error) {
	if _, err := CheckDBFiles(store, true); err != nil {
		return nil, err
	}
	db, err := sql.Open("sqlite", sqliteURI(store.Abs(CacheRel), true))
	if err != nil {
		return nil, fmt.Errorf("%w: %w", ErrUnsafe, err)
	}
	db.SetMaxOpenConns(1)
	if err := verifyReadOnlyDB(ctx, db); err != nil {
		_ = db.Close()
		return nil, err
	}
	return db, nil
}

func verifyReadOnlyDB(ctx context.Context, db *sql.DB) error {
	var trusted, qOnly, uv int
	if err := db.QueryRowContext(ctx, "PRAGMA trusted_schema").Scan(&trusted); err != nil || trusted != 0 {
		return fmt.Errorf("%w: trusted_schema not disabled", ErrUnsafe)
	}
	if err := db.QueryRowContext(ctx, "PRAGMA query_only").Scan(&qOnly); err != nil || qOnly != 1 {
		return fmt.Errorf("%w: query_only not enabled", ErrUnsafe)
	}
	if err := db.QueryRowContext(ctx, "PRAGMA user_version").Scan(&uv); err != nil {
		return fmt.Errorf("%w: user_version: %w", ErrStale, err)
	}
	if uv != model.IndexSchemaVersion {
		return fmt.Errorf("%w: schema version %d (expected %d)", ErrStale, uv, model.IndexSchemaVersion)
	}
	return verifySchemaAllowlist(ctx, db)
}

func normalizeDDL(s string) string {
	s = strings.ReplaceAll(s, "(", " ( ")
	s = strings.ReplaceAll(s, ")", " ) ")
	s = strings.ReplaceAll(s, ",", " , ")
	return strings.ToUpper(strings.Join(strings.Fields(s), " "))
}

func verifySchemaAllowlist(ctx context.Context, db *sql.DB) error {
	rows, err := db.QueryContext(ctx, "SELECT type, name, COALESCE(sql, '') FROM sqlite_master WHERE type IN ('table', 'index', 'view', 'trigger')")
	if err != nil {
		return fmt.Errorf("%w: sqlite_master: %w", ErrUnsafe, err)
	}
	defer func() { _ = rows.Close() }()
	seenTables := map[string]bool{}
	seenIndexes := map[string]bool{}
	seenFTSTables := map[string]bool{}
	for rows.Next() {
		var typ, name, ddl string
		if err := rows.Scan(&typ, &name, &ddl); err != nil {
			return fmt.Errorf("%w: scan sqlite_master: %w", ErrUnsafe, err)
		}
		switch typ {
		case "view", "trigger":
			return fmt.Errorf("%w: forbidden SQLite %s %q", ErrUnsafe, typ, name)
		case "index":
			if ddl == "" && strings.HasPrefix(name, "sqlite_autoindex_") {
				continue
			}
			want, ok := expectedIndexDDL[name]
			if !ok || normalizeDDL(ddl) != normalizeDDL(want) {
				return fmt.Errorf("%w: unexpected SQLite index %q", ErrUnsafe, name)
			}
			seenIndexes[name] = true
		case "table":
			if err := verifyTableObject(name, ddl, seenTables, seenFTSTables); err != nil {
				return err
			}
		}
	}
	if err := rows.Err(); err != nil {
		return fmt.Errorf("%w: iterate sqlite_master: %w", ErrUnsafe, err)
	}
	if len(seenFTSTables) != len(expectedFTSTableDDL) || len(seenTables) != len(expectedTableDDL) || len(seenIndexes) != len(expectedIndexDDL) {
		return fmt.Errorf("%w: incomplete SQLite v%d schema", ErrUnsafe, model.IndexSchemaVersion)
	}
	return nil
}

func verifyTableObject(name, ddl string, seenTables, seenFTSTables map[string]bool) error {
	if want, ok := expectedTableDDL[name]; ok {
		if normalizeDDL(ddl) != normalizeDDL(want) {
			return fmt.Errorf("%w: modified SQLite table %q", ErrUnsafe, name)
		}
		seenTables[name] = true
		return nil
	}
	wantFTS, ok := expectedFTSTableDDL[name]
	if !ok {
		return fmt.Errorf("%w: unexpected SQLite table %q", ErrUnsafe, name)
	}
	if normalizeDDL(ddl) != normalizeDDL(wantFTS) {
		return fmt.Errorf("%w: unsafe FTS5 table definition for %q", ErrUnsafe, name)
	}
	seenFTSTables[name] = true
	return nil
}

func ensurePrivateCacheFile(store *fsx.Store) error {
	f, err := store.Root().OpenFile(CacheRel, os.O_CREATE|os.O_EXCL|os.O_RDWR|syscall.O_NOFOLLOW, fsx.FileModePrivate)
	if err == nil {
		return f.Close()
	}
	if fsx.IsNotExist(err) {
		return nil
	}
	if !os.IsExist(err) && !errors.Is(err, syscall.ELOOP) {
		return err
	}
	if _, cerr := CheckDBFiles(store, true); cerr == nil {
		return nil
	}
	removeDBAndSidecars(store)
	nf, nerr := store.Root().OpenFile(CacheRel, os.O_CREATE|os.O_EXCL|os.O_RDWR|syscall.O_NOFOLLOW, fsx.FileModePrivate)
	if nerr != nil {
		return nerr
	}
	return nf.Close()
}

func openReadWrite(ctx context.Context, store *fsx.Store) (*sql.DB, error) {
	if err := fsx.EnsureDir(store.Root(), ".bf/cache", true); err != nil {
		return nil, err
	}
	if err := ensurePrivateCacheFile(store); err != nil {
		return nil, err
	}
	db, err := sql.Open("sqlite", sqliteURI(store.Abs(CacheRel), false))
	if err != nil {
		return nil, err
	}
	db.SetMaxOpenConns(1)
	if err := store.Root().Chmod(CacheRel, fsx.FileModePrivate); err != nil && !fsx.IsNotExist(err) {
		_ = db.Close()
		return nil, err
	}
	for _, stmt := range []string{
		"PRAGMA trusted_schema = OFF",
		"PRAGMA journal_mode = DELETE",
		"PRAGMA synchronous = NORMAL",
		"PRAGMA auto_vacuum = INCREMENTAL",
	} {
		if _, err := db.ExecContext(ctx, stmt); err != nil {
			_ = db.Close()
			return nil, err
		}
	}
	if err := verifySchemaAllowlistIfNonEmpty(ctx, db); err != nil {
		_ = db.Close()
		removeDBAndSidecars(store)
		return nil, fmt.Errorf("%w: recreated after unsafe cache schema: %w", ErrStale, err)
	}
	return db, nil
}

func verifySchemaAllowlistIfNonEmpty(ctx context.Context, db *sql.DB) error {
	var count int
	if err := db.QueryRowContext(ctx, "SELECT COUNT(*) FROM sqlite_master WHERE type IN ('table', 'index', 'view', 'trigger')").Scan(&count); err != nil {
		return err
	}
	if count == 0 {
		return nil
	}
	return verifySchemaAllowlist(ctx, db)
}

func isCorruptSQLiteErr(err error) bool {
	if err == nil {
		return false
	}
	type coder interface {
		error
		Code() int
	}
	if c, ok := errors.AsType[coder](err); ok {
		return corruptCodes[c.Code()&0xFF]
	}
	msg := strings.ToLower(err.Error())
	return strings.Contains(msg, "database disk image is malformed") || strings.Contains(msg, "file is not a database")
}

func removeDBAndSidecars(store *fsx.Store) {
	for _, rel := range append([]string{CacheRel}, CacheRel+"-journal", CacheRel+"-wal", CacheRel+"-shm") {
		info, err := store.Root().Lstat(rel)
		if err != nil {
			continue
		}
		if info.Mode()&os.ModeSymlink != 0 || info.Mode().IsRegular() {
			_ = store.Root().Remove(rel)
		}
	}
}
