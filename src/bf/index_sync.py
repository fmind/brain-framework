"""Incremental and delta SQLite FTS5 indexing writers under `.bf/corpus.lock`."""

from __future__ import annotations

import os
import sqlite3
import stat
from collections.abc import Callable, Collection, Generator, Iterable, Mapping, Sequence
from contextlib import closing, nullcontext, suppress
from typing import Any

from bf import index, models, refs, storage
from bf.models import Error, decode, now_utc
from bf.storage import Store, valid_memory_sources, writer

_CHUNK_SIZE = 2000
_CORRUPT_CODES = frozenset({11, 24, 26})  # SQLITE_CORRUPT, SQLITE_FORMAT, SQLITE_NOTADB
_CONTENTLESS_DELETE = sqlite3.sqlite_version_info >= (3, 43, 0)
_FTS_OPTS = "content='', contentless_delete=1, " if _CONTENTLESS_DELETE else ""
_DDL = f"""
PRAGMA user_version = {index.SCHEMA_VERSION};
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
    synced_at TEXT NOT NULL,
    fts_indexed INTEGER NOT NULL DEFAULT 1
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
_INSERT_RECORDS_SQL = (
    "INSERT INTO records(rowid, ref, source, kind, type, status, sort_ts, tags_text, file_offset, byte_len) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)


def _is_corrupt(err: sqlite3.Error) -> bool:
    if not isinstance(err, sqlite3.DatabaseError):
        return False
    code = getattr(err, "sqlite_errorcode", None)
    if isinstance(code, int) and (code & 0xFF) in _CORRUPT_CODES:
        return True
    msg = str(err).lower()
    return any(tok in msg for tok in ("untrusted schema", "malformed", "not a database", "corrupt"))


def _unlink_db_files(cdir: Store) -> None:
    """Unlink `.bf/cache/index.sqlite3` and sidecars safely via `dir_fd` without following symlinks."""
    for suffix in index.DB_SIDECARS:
        leaf = f"{index.INDEX_NAME}{suffix}"
        with suppress(Error, OSError), cdir.parent(leaf) as (parent, name):
            if stat.S_ISREG(os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode):
                os.unlink(name, dir_fd=parent)


def _connect_rw(store: Store, brain_name: str) -> tuple[sqlite3.Connection, bool]:
    cdir = index.cache_dir(store)
    index.check_db_files(cdir, reject_sidecars=False)
    index.check_db_fd(cdir, os.O_RDWR | os.O_CREAT)
    con = sqlite3.connect(str(cdir.root / index.INDEX_NAME), timeout=10.0)
    try:
        index.verify_schema_safe(con)
        con.execute("PRAGMA journal_mode = DELETE")
        con.execute("PRAGMA synchronous = NORMAL")
        con.execute("PRAGMA temp_store = MEMORY")
        con.execute("PRAGMA cache_size = -16000")
        ver = con.execute("PRAGMA user_version").fetchone()[0]
        rebuilt = ver != index.SCHEMA_VERSION
        if not rebuilt:
            if not index.has_expected_schema(con):
                raise sqlite3.DatabaseError("corrupt index missing expected tables")
            rebuilt = index.read_meta(con, "brain") != brain_name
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


def _with_rw_retry[T](
    store: Store,
    brain_name: str,
    action: Callable[[sqlite3.Connection, bool], T],
    *,
    locked: bool = False,
) -> T:
    """Run `action(con, rebuilt)` under `.bf/corpus.lock`, recreating the DB once ONLY on verified SQLite corruption."""
    with nullcontext() if locked else writer(store, wait=30.0, name=index.CORPUS_LOCK):
        for attempt in range(2):
            try:
                con, rebuilt = _connect_rw(store, brain_name)
                try:
                    return action(con, rebuilt)
                finally:
                    with suppress(sqlite3.Error):
                        con.close()
            except sqlite3.Error as err:
                if _is_corrupt(err) and attempt == 0:
                    _unlink_db_files(index.cache_dir(store))
                    continue
                raise Error(f".bf/cache/{index.INDEX_NAME}: SQLite index error ({type(err).__name__})") from err
    raise AssertionError("unreachable")  # pragma: no cover


def _bucket_where(bucket_key: str) -> tuple[str, tuple[str, ...]]:
    return ("kind = 'note'", ()) if bucket_key == "_notes" else ("kind = 'memory' AND source = ?", (bucket_key,))


def _delete_cascade(
    con: sqlite3.Connection, rec_cond: str, params: Sequence[Any], *, direct_ref_expr: str = ""
) -> None:
    ref_expr = direct_ref_expr or f"(SELECT ref FROM records WHERE {rec_cond})"  # noqa: S608
    con.execute(f"DELETE FROM fts WHERE rowid IN (SELECT rowid FROM records WHERE {rec_cond})", params)  # noqa: S608
    con.execute(f"DELETE FROM aliases WHERE ref IN {ref_expr}", params)  # noqa: S608
    con.execute(f"DELETE FROM links WHERE src_ref IN {ref_expr}", params)  # noqa: S608
    con.execute(f"DELETE FROM records WHERE {rec_cond}", params)  # noqa: S608


def _delete_bucket_rows(con: sqlite3.Connection, bucket_key: str) -> None:
    cond, params = _bucket_where(bucket_key)
    _delete_cascade(con, cond, params)
    con.execute("DELETE FROM sources WHERE source = ?", (bucket_key,))


def _upsert_source_row(
    con: sqlite3.Connection,
    bucket_key: str,
    rel_path: str,
    st: os.stat_result,
    count: int,
    *,
    fts_indexed: bool = True,
) -> None:
    con.execute(
        "INSERT OR REPLACE INTO sources(source, path, mtime_ns, size_bytes, ino, record_count, synced_at, fts_indexed) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (bucket_key, rel_path, st.st_mtime_ns, st.st_size, st.st_ino, count, now_utc(), 1 if fts_indexed else 0),
    )


def _delete_refs(con: sqlite3.Connection, ref_list: Sequence[str]) -> None:
    for i in range(0, len(ref_list), index.SQL_CHUNK_SIZE):
        chunk = list(ref_list[i : i + index.SQL_CHUNK_SIZE])
        ph = f"({', '.join('?' for _ in chunk)})"
        _delete_cascade(con, f"ref IN {ph}", chunk, direct_ref_expr=ph)


def _collect_obj_links(
    ref: str, obj: Mapping[str, Any], brain_name: str, link_rows: list[tuple[str, str, str, str, str]]
) -> None:
    for lk in obj.get("links") or ():
        if isinstance(lk, Mapping) and isinstance(lk.get("to"), str):
            kind = str(lk.get("kind") or "")
            anchor = str(lk.get("anchor") or "")
            meta = lk.get("meta") if isinstance(lk.get("meta"), Mapping) else {}
            rel = str(meta.get("rel") or "")
            link_rows.extend(
                (ref, to_ref, kind, anchor, rel) for to_ref in refs.link_match_targets(kind, str(lk["to"]), brain_name)
            )


def _prepare_chunk_rows(
    chunk_map: Mapping[str, tuple[int, int, Mapping[str, Any]]],
    next_rid: int,
    forced_kind: str,
    bucket_key: str,
    brain_name: str,
    *,
    index_fts: bool = True,
) -> tuple[
    int, list[tuple[Any, ...]], list[tuple[Any, ...]], list[tuple[str, str]], list[tuple[str, str, str, str, str]]
]:
    rec_rows: list[tuple[Any, ...]] = []
    fts_rows: list[tuple[Any, ...]] = []
    alias_rows: list[tuple[str, str]] = []
    link_rows: list[tuple[str, str, str, str, str]] = []
    for ref, (offset, byte_len, obj) in chunk_map.items():
        rid = next_rid
        next_rid += 1
        rec_source = str(obj.get("source") or "") if forced_kind == "note" else bucket_key
        tags_text = " ".join(str(t) for t in (obj.get("tags") or ()) if isinstance(t, str))
        sort_ts = models.ts_key(str(obj.get("updated") or obj.get("created") or ""))
        raw_aliases = refs.record_aliases(obj)
        alias_set: set[str] = set()
        for raw_al in raw_aliases:
            alias_set.add(raw_al)
            if (stripped := refs.strip_local_uri(raw_al, brain_name, strip_anchor=False)) and stripped != raw_al:
                alias_set.add(stripped)
        alias_vals = tuple(sorted(alias_set))
        rec_rows.append(
            (
                rid,
                ref,
                rec_source,
                forced_kind,
                str(obj.get("type") or ""),
                str(obj.get("status") or ""),
                sort_ts,
                tags_text,
                offset,
                byte_len,
            )
        )
        if index_fts:
            fts_rows.append(
                (
                    rid,
                    str(obj.get("title") or ""),
                    str(obj.get("description") or ""),
                    tags_text,
                    " ".join(sorted(alias_vals)),
                    ref,
                    str(obj.get("text") or ""),
                )
            )
        if alias_vals:
            alias_rows.extend((a, ref) for a in alias_vals)
        _collect_obj_links(ref, obj, brain_name, link_rows)
    return next_rid, rec_rows, fts_rows, alias_rows, link_rows


def _flush_chunk(
    con: sqlite3.Connection,
    chunk_map: Mapping[str, tuple[int, int, Mapping[str, Any]]],
    next_rid: int,
    seen_refs: set[str],
    forced_kind: str,
    bucket_key: str,
    brain_name: str,
    *,
    index_fts: bool = True,
) -> int:
    if not chunk_map:
        return next_rid
    if cross_dups := [r for r in chunk_map if r in seen_refs]:
        _delete_refs(con, cross_dups)
    next_rid, rec_rows, fts_rows, alias_rows, link_rows = _prepare_chunk_rows(
        chunk_map, next_rid, forced_kind, bucket_key, brain_name, index_fts=index_fts
    )
    con.execute("SAVEPOINT sp_chunk")
    try:
        con.executemany(_INSERT_RECORDS_SQL, rec_rows)
    except sqlite3.IntegrityError:
        con.execute("ROLLBACK TO sp_chunk")
        _delete_refs(con, list(chunk_map))
        con.executemany(_INSERT_RECORDS_SQL, rec_rows)
    con.execute("RELEASE sp_chunk")
    if fts_rows:
        con.executemany(
            "INSERT INTO fts(rowid, title, description, tags, aliases, ref, text) VALUES (?, ?, ?, ?, ?, ?, ?)",
            fts_rows,
        )
    if alias_rows:
        con.executemany("INSERT OR IGNORE INTO aliases(alias, ref) VALUES (?, ?)", alias_rows)
    if link_rows:
        con.executemany("INSERT INTO links(src_ref, to_ref, kind, anchor, rel) VALUES (?, ?, ?, ?, ?)", link_rows)
    seen_refs.update(chunk_map)
    return next_rid


def _batch_insert(
    con: sqlite3.Connection,
    rows: Iterable[tuple[int, int, Mapping[str, Any]]],
    brain_name: str,
    *,
    bucket_key: str,
    index_fts: bool = True,
) -> int:
    """Stream offset-indexed rows into SQLite in bounded chunks while keeping `records` and `fts` rowids strictly aligned."""
    forced_kind = "note" if bucket_key == "_notes" else "memory"
    next_rid = int(con.execute("SELECT COALESCE(MAX(rowid), 0) FROM records").fetchone()[0] or 0) + 1
    seen_refs: set[str] = set()
    chunk: dict[str, tuple[int, int, Mapping[str, Any]]] = {}
    for offset, byte_len, obj in rows:
        if not (ref := str(obj.get("ref") or "")):
            continue
        chunk[ref] = (offset, byte_len, obj)
        if len(chunk) >= _CHUNK_SIZE:
            next_rid = _flush_chunk(
                con, chunk, next_rid, seen_refs, forced_kind, bucket_key, brain_name, index_fts=index_fts
            )
            chunk.clear()
    _flush_chunk(con, chunk, next_rid, seen_refs, forced_kind, bucket_key, brain_name, index_fts=index_fts)
    return len(seen_refs)


def _index_jsonl_source(
    con: sqlite3.Connection,
    store: Store,
    bucket_key: str,
    rel_path: str,
    brain_name: str,
    *,
    index_fts: bool = True,
) -> int:
    """Open `rel_path` once via `O_NOFOLLOW`, stream offsets from that fd, and record its matching `fstat`."""
    with store.open_for_reads(rel_path) as (fd, info):

        def _rows() -> Generator[tuple[int, int, dict[str, Any]]]:
            with closing(storage.iter_lines_fd(fd, rel_path, models.MAX_FILE, closefd=False)) as lines:
                for idx, (offset, raw_ln) in enumerate(lines, 1):
                    if not (stripped := raw_ln.strip()):
                        continue
                    parsed = decode(stripped, f"{rel_path}:{idx}", check_duplicates=False)
                    if isinstance(parsed, dict):
                        yield offset, len(raw_ln), parsed

        return _insert_records(con, bucket_key, rel_path, info, _rows(), brain_name, index_fts=index_fts)


def _maintain_index(con: sqlite3.Connection, *, fts_mutated: bool = True) -> None:
    """Run bounded FTS5 segment merge and incremental page reclamation after write churn."""
    if fts_mutated:
        with con:
            con.execute("INSERT INTO fts(fts, rank) VALUES('merge', 16)")
    con.execute("PRAGMA incremental_vacuum(256)")


def _insert_records(
    con: sqlite3.Connection,
    bucket_key: str,
    rel_path: str,
    st: os.stat_result,
    rows: Iterable[tuple[int, int, Mapping[str, Any]]],
    brain_name: str,
    *,
    index_fts: bool = True,
) -> int:
    _delete_bucket_rows(con, bucket_key)
    count = _batch_insert(con, rows, brain_name, bucket_key=bucket_key, index_fts=index_fts)
    _upsert_source_row(con, bucket_key, rel_path, st, count, fts_indexed=index_fts)
    return count


def _upsert_meta(con: sqlite3.Connection, meta_updates: Mapping[str, str] | None) -> None:
    if meta_updates:
        con.executemany("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", list(meta_updates.items()))


def _sync_all_in_tx(
    con: sqlite3.Connection,
    store: Store,
    brain_name: str,
    *,
    sources: Iterable[str] | None = None,
    excluded_sources: Collection[str] = (),
    meta_updates: Mapping[str, str] | None = None,
) -> dict[str, int]:
    src_list = list(sources) if sources is not None else valid_memory_sources(store)
    excl_set = frozenset(excluded_sources)
    reindexed = removed = 0
    fts_mutated = False
    desired, _ = index.collect_desired_buckets(store, src_list)
    existing = {
        row[0]: ((int(row[1]), int(row[2]), int(row[3])), int(row[4]))
        for row in con.execute("SELECT source, mtime_ns, size_bytes, ino, fts_indexed FROM sources").fetchall()
    }
    stale_keys = set(existing) - set(desired)
    to_sync = [
        (key, index.bucket_path(key), key == "_notes" or key not in excl_set)
        for key, sig in sorted(desired.items())
        if existing.get(key) != (sig, 1 if (key == "_notes" or key not in excl_set) else 0)
    ]
    pending_meta: dict[str, str] = {}
    if meta_updates:
        cur_meta = dict(con.execute("SELECT key, value FROM meta").fetchall())
        pending_meta = {k: v for k, v in meta_updates.items() if cur_meta.get(k) != v}
    if stale_keys or to_sync or pending_meta:
        with con:
            if not con.in_transaction:
                con.execute("BEGIN")
            for old_src in stale_keys:
                if existing[old_src][1]:
                    fts_mutated = True
                _delete_bucket_rows(con, old_src)
                removed += 1
            for key, rel_path, want_fts in to_sync:
                con.execute("SAVEPOINT sp_src")
                try:
                    _index_jsonl_source(con, store, key, rel_path, brain_name, index_fts=want_fts)
                except (Error, OSError):
                    con.execute("ROLLBACK TO sp_src")
                    con.execute("RELEASE sp_src")
                    _delete_bucket_rows(con, key)
                    fts_mutated = True
                else:
                    con.execute("RELEASE sp_src")
                    reindexed += 1
                    if want_fts or (key in existing and existing[key][1]):
                        fts_mutated = True
            _upsert_meta(con, pending_meta)
    if reindexed or removed:
        _maintain_index(con, fts_mutated=fts_mutated)
    return {"reindexed": reindexed, "removed": removed}


def _refresh_shifted_offsets(
    con: sqlite3.Connection,
    bucket_key: str,
    changed_refs: set[str],
    row_offsets: Mapping[str, tuple[int, int]],
) -> None:
    cond, params = _bucket_where(bucket_key)
    cur_rows = con.execute(f"SELECT rowid, ref, file_offset, byte_len FROM records WHERE {cond}", params).fetchall()  # noqa: S608
    shifted: list[tuple[int, int, int]] = []
    stray_refs: list[str] = []
    for rid, r_ref, old_off, old_len in cur_rows:
        ref_s = str(r_ref)
        if ref_s in changed_refs:
            continue
        if (new_pos := row_offsets.get(ref_s)) is None:
            stray_refs.append(ref_s)
        elif new_pos != (int(old_off), int(old_len)):
            shifted.append((new_pos[0], new_pos[1], int(rid)))
    if stray_refs:
        _delete_refs(con, stray_refs)
    if shifted:
        con.executemany("UPDATE records SET file_offset = ?, byte_len = ? WHERE rowid = ?", shifted)


def _apply_source_delta(
    con: sqlite3.Connection,
    store: Store,
    brain_name: str,
    bucket_key: str,
    rel_path: str,
    *,
    pre_stat: tuple[int, int, int] | None,
    changed_list: list[tuple[int, int, Mapping[str, Any]]],
    rem_list: list[str],
    row_offsets: Mapping[str, tuple[int, int]],
    total_count: int,
    index_fts: bool,
    append_only: bool,
    meta_updates: Mapping[str, str] | None,
) -> tuple[bool, bool]:
    try:
        st = store.stat(rel_path)
    except FileNotFoundError:
        _delete_bucket_rows(con, bucket_key)
        _upsert_meta(con, meta_updates)
        return True, True
    row = con.execute(
        "SELECT mtime_ns, size_bytes, ino, fts_indexed FROM sources WHERE source = ?", (bucket_key,)
    ).fetchone()
    want_fts_i = 1 if index_fts else 0
    in_sync = (pre_stat is None and row is None and len(changed_list) == total_count) or (
        pre_stat is not None
        and row is not None
        and (int(row[0]), int(row[1]), int(row[2]), int(row[3])) == (*pre_stat, want_fts_i)
    )
    if not in_sync:
        had_fts = bool(row is not None and int(row[3]))
        try:
            _index_jsonl_source(con, store, bucket_key, rel_path, brain_name, index_fts=index_fts)
        except FileNotFoundError:
            _delete_bucket_rows(con, bucket_key)
        _upsert_meta(con, meta_updates)
        return True, (index_fts or had_fts)
    changed_refs = {str(obj.get("ref") or "") for _, _, obj in changed_list if obj.get("ref")}
    if not append_only and (del_refs := sorted({*rem_list, *changed_refs})):
        _delete_refs(con, del_refs)
    if changed_list:
        _batch_insert(con, changed_list, brain_name, bucket_key=bucket_key, index_fts=index_fts)
    if not append_only:
        # Refresh shifted byte offsets for unchanged rows without reindexing FTS5.
        _refresh_shifted_offsets(con, bucket_key, changed_refs, row_offsets)
    _upsert_source_row(con, bucket_key, rel_path, st, total_count, fts_indexed=index_fts)
    _upsert_meta(con, meta_updates)
    mutated = bool(changed_list or rem_list)
    return mutated, (mutated and index_fts)


def sync_source_delta(
    store: Store,
    brain_name: str,
    bucket_key: str,
    rel_path: str,
    *,
    pre_stat: tuple[int, int, int] | None,
    changed_rows: Iterable[tuple[int, int, Mapping[str, Any]]],
    row_offsets: Mapping[str, tuple[int, int]],
    removed_refs: Iterable[str],
    total_count: int,
    index_fts: bool = True,
    append_only: bool = False,
    excluded_sources: Collection[str] = (),
    meta_updates: Mapping[str, str] | None = None,
    locked: bool = False,
) -> None:
    """Delta-update changed/removed rows and shifted file offsets without re-tokenizing unchanged rows in FTS5."""
    changed_list = list(changed_rows)
    rem_list = list(removed_refs)

    def _run(con: sqlite3.Connection, rebuilt: bool) -> None:
        if rebuilt:
            _sync_all_in_tx(con, store, brain_name, excluded_sources=excluded_sources, meta_updates=meta_updates)
            return
        with con:
            mutated, fts_mutated = _apply_source_delta(
                con,
                store,
                brain_name,
                bucket_key,
                rel_path,
                pre_stat=pre_stat,
                changed_list=changed_list,
                rem_list=rem_list,
                row_offsets=row_offsets,
                total_count=total_count,
                index_fts=index_fts,
                append_only=append_only,
                meta_updates=meta_updates,
            )
        if mutated:
            _maintain_index(con, fts_mutated=fts_mutated)

    _with_rw_retry(store, brain_name, _run, locked=locked)


def sync_all(
    store: Store,
    brain_name: str,
    sources: Iterable[str] | None = None,
    *,
    excluded_sources: Collection[str] = (),
    meta_updates: Mapping[str, str] | None = None,
    locked: bool = False,
) -> dict[str, int]:
    """Incrementally sync `.bf/cache/index.sqlite3`, discovering memory sources inside `.bf/corpus.lock` when omitted."""
    return _with_rw_retry(
        store,
        brain_name,
        lambda con, _rebuilt: _sync_all_in_tx(
            con, store, brain_name, sources=sources, excluded_sources=excluded_sources, meta_updates=meta_updates
        ),
        locked=locked,
    )
