"""SQLite index schema, hardened `O_NOFOLLOW`/`0600` open helpers, corruption recovery, and freshness checks."""

from __future__ import annotations

import os
import sqlite3
import stat
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import nullcontext, suppress
from typing import Any

from bf.models import NOTES_FILE, Error
from bf.storage import Store, open_regular, private_dir, writer

CACHE_PARTS = (".bf", "cache")
INDEX_NAME = "index.sqlite3"
CORPUS_LOCK = "corpus.lock"
SCHEMA_VERSION = 3
_CORRUPT_CODES = frozenset({11, 24, 26})  # SQLITE_CORRUPT, SQLITE_FORMAT, SQLITE_NOTADB
_EXPECTED_TABLES = frozenset({"meta", "sources", "records", "aliases", "links", "fts"})
_ALLOWED_PLAIN_TABLES = frozenset(
    {
        "meta",
        "sources",
        "records",
        "aliases",
        "links",
        "fts_data",
        "fts_idx",
        "fts_content",
        "fts_docsize",
        "fts_config",
    }
)
_CONTENTLESS_DELETE = sqlite3.sqlite_version_info >= (3, 43, 0)
_FTS_OPTS = "content='', contentless_delete=1, " if _CONTENTLESS_DELETE else ""
_DDL = f"""
PRAGMA user_version = {SCHEMA_VERSION};
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sources (
    source TEXT PRIMARY KEY,
    path TEXT NOT NULL,
    mtime_ns INTEGER NOT NULL,
    size_bytes INTEGER NOT NULL,
    ino INTEGER NOT NULL,
    record_count INTEGER NOT NULL,
    synced_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS records (
    rowid INTEGER PRIMARY KEY,
    ref TEXT UNIQUE NOT NULL,
    source TEXT NOT NULL,
    kind TEXT NOT NULL,
    type TEXT NOT NULL,
    status TEXT NOT NULL,
    sort_ts TEXT NOT NULL,
    tags_text TEXT NOT NULL,
    file_offset INTEGER NOT NULL,
    byte_len INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_records_source ON records(source);
CREATE INDEX IF NOT EXISTS idx_records_kind ON records(kind);
CREATE INDEX IF NOT EXISTS idx_records_type ON records(type) WHERE type <> '';
CREATE INDEX IF NOT EXISTS idx_records_status ON records(status) WHERE status <> '';
CREATE TABLE IF NOT EXISTS aliases (
    alias TEXT NOT NULL,
    ref TEXT NOT NULL,
    PRIMARY KEY (alias, ref)
);
CREATE INDEX IF NOT EXISTS idx_aliases_ref ON aliases(ref);
CREATE TABLE IF NOT EXISTS links (
    src_ref TEXT NOT NULL,
    to_ref TEXT NOT NULL,
    kind TEXT NOT NULL,
    anchor TEXT NOT NULL,
    rel TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_links_src ON links(src_ref);
CREATE INDEX IF NOT EXISTS idx_links_to ON links(to_ref);
CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(
    title,
    description,
    tags,
    aliases,
    ref,
    text,
    {_FTS_OPTS}tokenize="unicode61 remove_diacritics 2"
);
"""
_DROP_ALL = (
    "DROP TABLE IF EXISTS fts; DROP TABLE IF EXISTS links; DROP TABLE IF EXISTS aliases; "
    "DROP TABLE IF EXISTS records; DROP TABLE IF EXISTS sources; DROP TABLE IF EXISTS meta;"
)


class IndexStaleError(Error):
    """Raised when a canonical JSONL file changed between SQLite lookup and `os.pread` hydration."""


def _cache_dir(store: Store, *, create: bool = True) -> Store:
    return private_dir(store, *CACHE_PARTS, create=create)


def _is_corrupt(err: sqlite3.Error) -> bool:
    if not isinstance(err, sqlite3.DatabaseError):
        return False
    code = getattr(err, "sqlite_errorcode", None)
    if isinstance(code, int) and (code & 0xFF) in _CORRUPT_CODES:
        return True
    msg = str(err).lower()
    return any(tok in msg for tok in ("untrusted schema", "malformed", "not a database", "corrupt"))


def _check_db_files(cache_dir: Store, *, reject_sidecars: bool = False) -> bool:
    """Verify `.bf/cache/index.sqlite3` (user-owned 0600) and sidecars (user-owned regular files, no symlinks)."""
    for suffix in ("", "-journal", "-wal", "-shm"):
        leaf = f"{INDEX_NAME}{suffix}"
        with cache_dir.parent(leaf) as (parent, name):
            try:
                info = os.stat(name, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                if reject_sidecars:
                    return False
                raise Error(f".bf/cache/{leaf}: expected a regular file without symlinks")
            if info.st_uid != os.geteuid() or (not suffix and (info.st_mode & 0o077)):
                if reject_sidecars:
                    return False
                raise Error(f".bf/cache/{leaf}: must be owned by you with mode 600")
            if reject_sidecars and suffix:
                return False
    return True


def _unlink_db_files(cache_dir: Store) -> None:
    """Unlink `.bf/cache/index.sqlite3` and sidecars safely via `dir_fd` without following symlinks."""
    for suffix in ("", "-journal", "-wal", "-shm"):
        leaf = f"{INDEX_NAME}{suffix}"
        with suppress(Error, OSError), cache_dir.parent(leaf) as (parent, name):
            info = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if not stat.S_ISLNK(info.st_mode) and stat.S_ISREG(info.st_mode):
                os.unlink(name, dir_fd=parent)


def _verify_schema_safe(con: sqlite3.Connection) -> None:
    con.execute("PRAGMA trusted_schema = OFF")
    bad = con.execute("SELECT type FROM sqlite_master WHERE type IN ('trigger', 'view') LIMIT 1").fetchone()
    if bad is not None:
        raise sqlite3.DatabaseError("untrusted schema objects in index")
    for name, sql in con.execute("SELECT name, sql FROM sqlite_master WHERE type = 'table'"):
        norm = " ".join(str(sql or "").upper().split())
        if name == "fts":
            if not norm.startswith("CREATE VIRTUAL TABLE FTS USING FTS5("):
                raise sqlite3.DatabaseError("untrusted schema: unexpected fts table in index")
        elif name not in _ALLOWED_PLAIN_TABLES or not norm.startswith("CREATE TABLE "):
            raise sqlite3.DatabaseError("untrusted schema: unexpected table in index")


def _connect_rw(store: Store, brain_name: str) -> tuple[sqlite3.Connection, bool]:
    cache_dir = _cache_dir(store)
    db_path = cache_dir.root / INDEX_NAME

    def _open_and_init() -> tuple[sqlite3.Connection, bool]:
        _check_db_files(cache_dir, reject_sidecars=False)
        with cache_dir.parent(INDEX_NAME) as (parent, leaf):
            fd = open_regular(parent, leaf, f".bf/cache/{INDEX_NAME}", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or (info.st_mode & 0o077):
                raise Error(f".bf/cache/{INDEX_NAME}: must be owned by you with mode 600")
        finally:
            os.close(fd)
        con = sqlite3.connect(str(db_path), timeout=10.0)
        try:
            _verify_schema_safe(con)
            con.execute("PRAGMA journal_mode = DELETE")
            con.execute("PRAGMA synchronous = NORMAL")
            con.execute("PRAGMA temp_store = MEMORY")
            con.execute("PRAGMA cache_size = -16000")
            ver = con.execute("PRAGMA user_version").fetchone()[0]
            rebuilt = ver != SCHEMA_VERSION
            if not rebuilt:
                tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
                if not _EXPECTED_TABLES.issubset(tables):
                    raise sqlite3.DatabaseError("corrupt index missing expected tables")
                row = con.execute("SELECT value FROM meta WHERE key = 'brain'").fetchone()
                rebuilt = row is None or str(row[0]) != brain_name
            if rebuilt:
                con.executescript(_DROP_ALL)
                con.execute("PRAGMA auto_vacuum = INCREMENTAL")
                con.execute("VACUUM")
                con.executescript(_DDL)
                with con:
                    con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('brain', ?)", (brain_name,))
            return con, rebuilt
        except BaseException:
            con.close()
            raise

    try:
        return _open_and_init()
    except sqlite3.Error as err:
        if not _is_corrupt(err):
            raise
        _unlink_db_files(cache_dir)
        con, _ = _open_and_init()
        return con, True


def with_rw_retry[T](
    store: Store,
    brain_name: str,
    action: Callable[[sqlite3.Connection, bool], T],
    *,
    locked: bool = False,
) -> T:
    """Run `action(con, rebuilt)` under `.bf/corpus.lock`, recreating the DB once ONLY on verified SQLite corruption."""
    with nullcontext() if locked else writer(store, wait=30.0, name=CORPUS_LOCK):
        for attempt in range(2):
            con: sqlite3.Connection | None = None
            try:
                con, rebuilt = _connect_rw(store, brain_name)
                return action(con, rebuilt)
            except sqlite3.Error as err:
                if con is not None:
                    with suppress(sqlite3.Error):
                        con.close()
                if _is_corrupt(err) and attempt == 0:
                    _unlink_db_files(_cache_dir(store))
                    continue
                raise Error(f".bf/cache/{INDEX_NAME}: SQLite index error ({type(err).__name__})") from err
            finally:
                if con is not None:
                    with suppress(sqlite3.Error):
                        con.close()
    raise AssertionError("unreachable")  # pragma: no cover


def open_readonly(store: Store) -> sqlite3.Connection | None:
    """Open `.bf/cache/index.sqlite3` strictly read-only (`mode=ro`) after checking `O_NOFOLLOW`, `0600`, non-WAL, and schema."""
    con: sqlite3.Connection | None = None
    try:
        cache_dir = _cache_dir(store, create=False)
        if not _check_db_files(cache_dir, reject_sidecars=True):
            return None
        with cache_dir.parent(INDEX_NAME) as (parent, leaf):
            fd = open_regular(parent, leaf, f".bf/cache/{INDEX_NAME}", os.O_RDONLY)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or (info.st_mode & 0o077):
                return None
            header = os.pread(fd, 20, 0)
            # Require rollback-journal header (0x01 0x01) so ?mode=ro never creates a -shm file.
            if len(header) < 20 or header[:16] != b"SQLite format 3\x00" or header[18:20] != b"\x01\x01":
                return None
        finally:
            os.close(fd)
        db_path = cache_dir.root / INDEX_NAME
        con = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True, timeout=1.0)
        _verify_schema_safe(con)
        con.execute("PRAGMA query_only = ON")
        if con.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
            con.close()
            return None
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        if not _EXPECTED_TABLES.issubset(tables):
            con.close()
            return None
        return con
    except (Error, OSError, sqlite3.Error):
        if con is not None:
            con.close()
        return None
    except BaseException:
        if con is not None:
            con.close()
        raise


def get_meta(store: Store, key: str) -> str:
    """Read a metadata value from `.bf/cache/index.sqlite3` strictly read-only, returning `''` if absent or corrupt."""
    con = open_readonly(store)
    if con is None:
        return ""
    try:
        row = con.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return str(row[0]) if row else ""
    except sqlite3.Error:
        return ""
    finally:
        con.close()


def is_source_fresh(con: sqlite3.Connection, store: Store, bucket_key: str, rel_path: str) -> bool:
    """Return True if `bucket_key` in open read-only `con` matches `(mtime_ns, size_bytes, ino)` of `rel_path`."""
    try:
        st = store.stat(rel_path)
    except FileNotFoundError:
        row = con.execute("SELECT 1 FROM sources WHERE source = ?", (bucket_key,)).fetchone()
        return row is None
    row = con.execute("SELECT mtime_ns, size_bytes, ino FROM sources WHERE source = ?", (bucket_key,)).fetchone()
    return row is not None and (int(row[0]), int(row[1]), int(row[2])) == (st.st_mtime_ns, st.st_size, st.st_ino)


def open_with_freshness(
    store: Store,
    sources: Iterable[str],
    *,
    include_notes: bool = True,
    exact_sources: bool = True,
    ignore_sources: Iterable[str] = (),
) -> tuple[sqlite3.Connection | None, dict[str, tuple[int, int]], set[str], bool]:
    """Open `.bf/cache/index.sqlite3` once read-only and partition requested buckets into fresh vs stale.

    Returns `(con, fresh_meta, stale_buckets, any_stale)` where `fresh_meta` maps each fresh bucket key
    (`"_notes"` or `<source>`) to `(record_count, size_bytes)`. Caller must close `con` when not `None`.
    """
    desired: dict[str, tuple[int, int, int]] = {}
    if include_notes:
        with suppress(FileNotFoundError):
            st = store.stat(NOTES_FILE)
            desired["_notes"] = (st.st_mtime_ns, st.st_size, st.st_ino)
    ignored = set(ignore_sources)
    src_set: set[str] = set()
    for src in sources:
        if src in ignored:
            continue
        src_set.add(src)
        rel = f"memories/{src}.jsonl"
        with suppress(FileNotFoundError):
            st = store.stat(rel)
            desired[src] = (st.st_mtime_ns, st.st_size, st.st_ino)
    con = open_readonly(store)
    if con is None:
        return None, {}, set(desired), bool(desired)
    try:
        all_rows = con.execute("SELECT source, mtime_ns, size_bytes, ino, record_count FROM sources").fetchall()
    except sqlite3.Error:
        con.close()
        return None, {}, set(desired), True
    all_indexed = {str(row[0]): ((int(row[1]), int(row[2]), int(row[3])), int(row[4])) for row in all_rows}
    fresh_meta: dict[str, tuple[int, int]] = {}
    stale_buckets: set[str] = set()
    for key, disk_sig in desired.items():
        if (idx_entry := all_indexed.get(key)) is not None and idx_entry[0] == disk_sig:
            fresh_meta[key] = (idx_entry[1], disk_sig[1])
        else:
            stale_buckets.add(key)
    if exact_sources:
        scoped_keys = {
            k for k in all_indexed if (k == "_notes" and include_notes) or (k != "_notes" and k not in ignored)
        }
        extra_deleted = bool(scoped_keys - set(desired))
    else:
        checked_keys = ({"_notes"} if include_notes else set()) | src_set
        extra_deleted = any(k in all_indexed and k not in desired for k in checked_keys)
    return con, fresh_meta, stale_buckets, bool(stale_buckets) or extra_deleted


SQL_CHUNK_SIZE = 500


def iter_sql_chunks(
    con: sqlite3.Connection,
    sql_prefix: str,
    items: Sequence[str],
    *,
    head_params: Sequence[Any] = (),
    chunk_size: int = SQL_CHUNK_SIZE,
) -> Iterator[tuple[Any, ...]]:
    """Execute a chunked `IN (?, ...)` query safely within SQLite's bind-parameter limit."""
    for i in range(0, len(items), chunk_size):
        chunk = items[i : i + chunk_size]
        ph = ", ".join("?" for _ in chunk)
        yield from con.execute(f"{sql_prefix}({ph})", [*head_params, *chunk])


def is_stale(
    store: Store,
    sources: Iterable[str],
    *,
    include_notes: bool = True,
    exact_sources: bool = True,
    ignore_sources: Iterable[str] = (),
) -> bool:
    """Read-only O(sources) staleness check comparing `.bf/cache/index.sqlite3` against requested disk files."""
    con, _, _, any_stale = open_with_freshness(
        store, sources, include_notes=include_notes, exact_sources=exact_sources, ignore_sources=ignore_sources
    )
    if con is not None:
        con.close()
    return any_stale
