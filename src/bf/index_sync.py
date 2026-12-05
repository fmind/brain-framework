"""Incremental and delta SQLite FTS5 indexing writers under `.bf/corpus.lock`."""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Generator, Iterable, Mapping, Sequence
from contextlib import closing, suppress
from typing import Any

from bf import index_db, models, refs, storage_fs
from bf.models import NOTES_FILE, Error, decode, now_utc
from bf.storage import Store, valid_memory_sources

_CHUNK_SIZE = 2000
_INSERT_RECORDS_SQL = (
    "INSERT INTO records(rowid, ref, source, kind, type, status, sort_ts, tags_text, file_offset, byte_len) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)


def _delete_bucket_rows(con: sqlite3.Connection, bucket_key: str) -> None:
    if bucket_key == "_notes":
        con.execute("DELETE FROM fts WHERE rowid IN (SELECT rowid FROM records WHERE kind = 'note')")
        con.execute("DELETE FROM aliases WHERE ref IN (SELECT ref FROM records WHERE kind = 'note')")
        con.execute("DELETE FROM links WHERE src_ref IN (SELECT ref FROM records WHERE kind = 'note')")
        con.execute("DELETE FROM records WHERE kind = 'note'")
    else:
        con.execute(
            "DELETE FROM fts WHERE rowid IN (SELECT rowid FROM records WHERE kind = 'memory' AND source = ?)",
            (bucket_key,),
        )
        con.execute(
            "DELETE FROM aliases WHERE ref IN (SELECT ref FROM records WHERE kind = 'memory' AND source = ?)",
            (bucket_key,),
        )
        con.execute(
            "DELETE FROM links WHERE src_ref IN (SELECT ref FROM records WHERE kind = 'memory' AND source = ?)",
            (bucket_key,),
        )
        con.execute("DELETE FROM records WHERE kind = 'memory' AND source = ?", (bucket_key,))
    con.execute("DELETE FROM sources WHERE source = ?", (bucket_key,))


def _delete_refs(con: sqlite3.Connection, ref_list: Sequence[str]) -> None:
    for i in range(0, len(ref_list), index_db.SQL_CHUNK_SIZE):
        chunk = list(ref_list[i : i + index_db.SQL_CHUNK_SIZE])
        ph = ", ".join("?" for _ in chunk)
        con.execute(f"DELETE FROM fts WHERE rowid IN (SELECT rowid FROM records WHERE ref IN ({ph}))", chunk)  # noqa: S608
        con.execute(f"DELETE FROM aliases WHERE ref IN ({ph})", chunk)  # noqa: S608
        con.execute(f"DELETE FROM links WHERE src_ref IN ({ph})", chunk)  # noqa: S608
        con.execute(f"DELETE FROM records WHERE ref IN ({ph})", chunk)  # noqa: S608


def _collect_obj_links(
    ref: str, obj: Mapping[str, Any], brain_name: str, link_rows: list[tuple[str, str, str, str, str]]
) -> None:
    for lk in obj.get("links") or ():
        if isinstance(lk, Mapping) and isinstance(lk.get("to"), str):
            to_ref = refs.strip_local_uri(str(lk["to"]), brain_name)
            meta = lk.get("meta") if isinstance(lk.get("meta"), Mapping) else {}
            link_rows.append(
                (ref, to_ref, str(lk.get("kind") or ""), str(lk.get("anchor") or ""), str(meta.get("rel") or ""))
            )


def _prepare_chunk_rows(
    chunk_map: Mapping[str, tuple[int, int, Mapping[str, Any]]],
    next_rid: int,
    forced_kind: str,
    bucket_key: str,
    brain_name: str,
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
        entity = str(obj.get("entity") or "")
        rec_source = str(obj.get("source") or "") if forced_kind == "note" else bucket_key
        tags_text = " ".join(str(t) for t in (obj.get("tags") or ()) if isinstance(t, str))
        sort_ts = models.ts_key(str(obj.get("updated") or obj.get("created") or ""))
        alias_vals: set[str] = {entity} if entity else set()
        alias_vals.update(al for al in (obj.get("aliases") or ()) if isinstance(al, str) and al)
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
    dedup_existing: bool,
) -> int:
    if not chunk_map:
        return next_rid
    # Delete colliding refs first so fts rowids stay in sync with records.
    if dedup_existing:
        _delete_refs(con, list(chunk_map))
    elif cross_dups := [r for r in chunk_map if r in seen_refs]:
        _delete_refs(con, cross_dups)
    next_rid, rec_rows, fts_rows, alias_rows, link_rows = _prepare_chunk_rows(
        chunk_map, next_rid, forced_kind, bucket_key, brain_name
    )
    if dedup_existing:
        con.executemany(_INSERT_RECORDS_SQL, rec_rows)
    else:
        con.execute("SAVEPOINT sp_chunk")
        try:
            con.executemany(_INSERT_RECORDS_SQL, rec_rows)
        except sqlite3.IntegrityError:
            con.execute("ROLLBACK TO sp_chunk")
            _delete_refs(con, list(chunk_map))
            con.executemany(_INSERT_RECORDS_SQL, rec_rows)
        con.execute("RELEASE sp_chunk")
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
    dedup_existing: bool = True,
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
                con, chunk, next_rid, seen_refs, forced_kind, bucket_key, brain_name, dedup_existing=dedup_existing
            )
            chunk.clear()
    _flush_chunk(con, chunk, next_rid, seen_refs, forced_kind, bucket_key, brain_name, dedup_existing=dedup_existing)
    return len(seen_refs)


def _index_jsonl_source(con: sqlite3.Connection, store: Store, bucket_key: str, rel_path: str, brain_name: str) -> int:
    """Open `rel_path` once via `O_NOFOLLOW`, stream offsets from that fd, and record its matching `fstat`."""
    with store.open_for_reads(rel_path) as (fd, info):

        def _rows() -> Generator[tuple[int, int, dict[str, Any]]]:
            with closing(storage_fs.iter_lines_fd(fd, rel_path, models.MAX_FILE, closefd=False)) as lines:
                for idx, (offset, raw_ln) in enumerate(lines, 1):
                    stripped = raw_ln.strip()
                    if not stripped:
                        continue
                    parsed = decode(stripped, f"{rel_path}:{idx}", check_duplicates=False)
                    if isinstance(parsed, dict):
                        yield offset, len(raw_ln), parsed

        return _insert_records(con, bucket_key, rel_path, info, _rows(), brain_name)


def _maintain_index(con: sqlite3.Connection) -> None:
    """Run bounded FTS5 segment merge and incremental page reclamation after write churn."""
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
) -> int:
    _delete_bucket_rows(con, bucket_key)
    count = _batch_insert(con, rows, brain_name, bucket_key=bucket_key, dedup_existing=False)
    con.execute(
        "INSERT OR REPLACE INTO sources(source, path, mtime_ns, size_bytes, ino, record_count, synced_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (bucket_key, rel_path, st.st_mtime_ns, st.st_size, st.st_ino, count, now_utc()),
    )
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
    reserved: frozenset[str] | None = None,
    meta_updates: Mapping[str, str] | None = None,
) -> dict[str, int]:
    src_list = list(sources) if sources is not None else valid_memory_sources(store, reserved=reserved)
    reindexed = removed = 0
    desired: dict[str, tuple[str, os.stat_result]] = {}
    with suppress(FileNotFoundError):
        desired["_notes"] = (NOTES_FILE, store.stat(NOTES_FILE))
    for src in src_list:
        rel = f"memories/{src}.jsonl"
        with suppress(FileNotFoundError):
            desired[src] = (rel, store.stat(rel))

    existing = {
        row[0]: (int(row[1]), int(row[2]), int(row[3]))
        for row in con.execute("SELECT source, mtime_ns, size_bytes, ino FROM sources").fetchall()
    }
    stale_keys = set(existing) - set(desired)
    to_sync = [
        (key, rel_path, st)
        for key, (rel_path, st) in sorted(desired.items())
        if existing.get(key) != (st.st_mtime_ns, st.st_size, st.st_ino)
    ]
    pending_meta: list[tuple[str, str]] = []
    if meta_updates:
        cur_meta = dict(con.execute("SELECT key, value FROM meta").fetchall())
        pending_meta = [(k, v) for k, v in meta_updates.items() if cur_meta.get(k) != v]
    if stale_keys or to_sync or pending_meta:
        with con:
            if not con.in_transaction:
                con.execute("BEGIN")
            for old_src in stale_keys:
                _delete_bucket_rows(con, old_src)
                removed += 1
            for key, rel_path, _ in to_sync:
                con.execute("SAVEPOINT sp_src")
                try:
                    _index_jsonl_source(con, store, key, rel_path, brain_name)
                except (Error, OSError):
                    con.execute("ROLLBACK TO sp_src")
                    con.execute("RELEASE sp_src")
                    _delete_bucket_rows(con, key)
                else:
                    con.execute("RELEASE sp_src")
                    reindexed += 1
            if pending_meta:
                con.executemany("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", pending_meta)
    if reindexed or removed:
        _maintain_index(con)
    return {"reindexed": reindexed, "removed": removed}


def _refresh_shifted_offsets(
    con: sqlite3.Connection,
    bucket_key: str,
    changed_refs: set[str],
    row_offsets: Mapping[str, tuple[int, int]],
) -> None:
    if bucket_key == "_notes":
        cur_rows = con.execute("SELECT rowid, ref, file_offset, byte_len FROM records WHERE kind = 'note'").fetchall()
    else:
        cur_rows = con.execute(
            "SELECT rowid, ref, file_offset, byte_len FROM records WHERE kind = 'memory' AND source = ?",
            (bucket_key,),
        ).fetchall()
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
    meta_updates: Mapping[str, str] | None,
) -> bool:
    try:
        st = store.stat(rel_path)
    except FileNotFoundError:
        _delete_bucket_rows(con, bucket_key)
        _upsert_meta(con, meta_updates)
        return True
    row = con.execute("SELECT mtime_ns, size_bytes, ino FROM sources WHERE source = ?", (bucket_key,)).fetchone()
    in_sync = (pre_stat is None and row is None and len(changed_list) == total_count) or (
        pre_stat is not None and row is not None and (int(row[0]), int(row[1]), int(row[2])) == pre_stat
    )
    if not in_sync:
        try:
            _index_jsonl_source(con, store, bucket_key, rel_path, brain_name)
        except FileNotFoundError:
            _delete_bucket_rows(con, bucket_key)
        _upsert_meta(con, meta_updates)
        return True
    changed_refs = {str(obj.get("ref") or "") for _, _, obj in changed_list if obj.get("ref")}
    if del_refs := sorted({*rem_list, *changed_refs}):
        _delete_refs(con, del_refs)
    if changed_list:
        _batch_insert(con, changed_list, brain_name, bucket_key=bucket_key)
    # Refresh shifted byte offsets for unchanged rows without reindexing FTS5.
    _refresh_shifted_offsets(con, bucket_key, changed_refs, row_offsets)
    con.execute(
        "INSERT OR REPLACE INTO sources(source, path, mtime_ns, size_bytes, ino, record_count, synced_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (bucket_key, rel_path, st.st_mtime_ns, st.st_size, st.st_ino, total_count, now_utc()),
    )
    _upsert_meta(con, meta_updates)
    return bool(changed_list or rem_list)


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
    reserved: frozenset[str] | None = None,
    meta_updates: Mapping[str, str] | None = None,
    locked: bool = False,
) -> None:
    """Delta-update changed/removed rows and shifted file offsets without re-tokenizing unchanged rows in FTS5."""
    changed_list = list(changed_rows)
    rem_list = list(removed_refs)

    def _run(con: sqlite3.Connection, rebuilt: bool) -> None:
        if rebuilt:
            _sync_all_in_tx(con, store, brain_name, reserved=reserved, meta_updates=meta_updates)
            return
        with con:
            mutated = _apply_source_delta(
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
                meta_updates=meta_updates,
            )
        if mutated:
            _maintain_index(con)

    index_db.with_rw_retry(store, brain_name, _run, locked=locked)


def sync_all(
    store: Store,
    brain_name: str,
    sources: Iterable[str] | None = None,
    *,
    reserved: frozenset[str] | None = None,
    meta_updates: Mapping[str, str] | None = None,
    locked: bool = False,
) -> dict[str, int]:
    """Incrementally sync `.bf/cache/index.sqlite3`, discovering memory sources inside `.bf/corpus.lock` when omitted."""

    def _run(con: sqlite3.Connection, _rebuilt: bool) -> dict[str, int]:
        return _sync_all_in_tx(con, store, brain_name, sources=sources, reserved=reserved, meta_updates=meta_updates)

    return index_db.with_rw_retry(store, brain_name, _run, locked=locked)
