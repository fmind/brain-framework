"""Strictly disposable offset-indexed SQLite FTS5 + ref/alias/link cache under `.bf/cache/index.sqlite3`.

Flat JSONL (`memories/_notes.jsonl` and `memories/<source>.jsonl`) stays canonical on disk.
Write commands (`bf build`, `bf ingest`) update `.bf/cache/index.sqlite3` incrementally under `.bf/corpus.lock`.
Read-only commands (`bf query`, `bf read`, `bf review`, `bf status`) open it strictly read-only (`mode=ro`),
hydrate matched records via `os.pread` from canonical JSONL, and fall back gracefully to streaming JSONL.
"""

from __future__ import annotations

import re
import sqlite3
import unicodedata
from collections.abc import Callable, Collection, Iterable, Sequence
from typing import Any

from bf import models, refs
from bf.index_db import (
    CACHE_PARTS,
    CORPUS_LOCK,
    INDEX_NAME,
    SCHEMA_VERSION,
    IndexStaleError,
    get_meta,
    is_source_fresh,
    is_stale,
    iter_sql_chunks,
    open_readonly,
    open_with_freshness,
)
from bf.index_sync import sync_all, sync_source_delta
from bf.models import NOTES_FILE, Error, InputError, decode
from bf.storage import Store, pread_exact

__all__ = [
    "CACHE_PARTS",
    "CORPUS_LOCK",
    "INDEX_NAME",
    "NOTE_BOOST",
    "SCHEMA_VERSION",
    "WORD_RE",
    "IndexStaleError",
    "build_fts_query",
    "get_meta",
    "hydrate_rows",
    "is_source_fresh",
    "is_stale",
    "lookup_alias",
    "lookup_existing_refs",
    "lookup_ref",
    "open_readonly",
    "open_with_freshness",
    "parse_query_clauses",
    "search_fts",
    "sync_all",
    "sync_source_delta",
]

NOTE_BOOST = 2.5
_MAX_QUERY_CHARS = 1024
_MAX_QUERY_CLAUSES = 64
_FTS_TOKEN_RE = re.compile(r'"([^"]+)"|(\S+)')
WORD_RE = re.compile(r"[^\W_]+", re.UNICODE)


def _expected_bucket_path(bucket: str) -> str:
    if bucket == "_notes":
        return NOTES_FILE
    if models.NAME_RE.fullmatch(bucket):
        return f"memories/{bucket}.jsonl"
    raise IndexStaleError(f"index contains invalid bucket name {bucket!r}")


def _hydrate_bucket(
    store: Store,
    bucket: str,
    entries: Sequence[tuple[str, int, int]],
    bucket_meta: dict[str, tuple[str, int, int, int]],
    out: dict[str, dict[str, Any]],
) -> None:
    if bucket not in bucket_meta:
        raise IndexStaleError(f"index missing source metadata for {bucket}")
    rel_path, exp_mtime, exp_size, exp_ino = bucket_meta[bucket]
    if rel_path != _expected_bucket_path(bucket):
        raise IndexStaleError(f"index source path mismatch for {bucket}")
    try:
        with store.open_for_reads(rel_path) as (fd, info):
            if info.st_size > models.MAX_FILE or (info.st_mtime_ns, info.st_size, info.st_ino) != (
                exp_mtime,
                exp_size,
                exp_ino,
            ):
                raise IndexStaleError(f"{rel_path} changed since index sync")
            for ref, offset, byte_len in entries:
                if offset < 0 or byte_len <= 0 or byte_len > models.MAX_FILE or offset + byte_len > info.st_size:
                    raise IndexStaleError(f"{rel_path}: out-of-range offset for {ref}")
                raw_full = pread_exact(fd, byte_len, offset)
                if len(raw_full) != byte_len:
                    raise IndexStaleError(f"{rel_path}: short read at offset {offset}")
                try:
                    parsed = decode(raw_full.strip(), rel_path, check_duplicates=False)
                except Error as err:
                    raise IndexStaleError(f"{rel_path}: decode mismatch at offset {offset}") from err
                if not isinstance(parsed, dict) or str(parsed.get("ref") or "") != ref:
                    raise IndexStaleError(f"{rel_path}: ref mismatch at offset {offset}")
                out[ref] = parsed
    except (FileNotFoundError, OSError) as err:
        raise IndexStaleError(f"{rel_path}: unreadable during hydration") from err


def hydrate_rows(
    con: sqlite3.Connection, store: Store, rows: Sequence[tuple[str, str, str, int, int]]
) -> dict[str, dict[str, Any]]:
    """Batch-hydrate matched `(ref, source, kind, file_offset, byte_len)` rows via `os.pread` with stat verification."""
    if not rows:
        return {}
    by_bucket: dict[str, list[tuple[str, int, int]]] = {}
    for ref, source, kind, offset, byte_len in rows:
        bucket = "_notes" if kind == "note" else source
        by_bucket.setdefault(bucket, []).append((ref, offset, byte_len))

    ph = ", ".join("?" for _ in by_bucket)
    meta_rows = con.execute(
        f"SELECT source, path, mtime_ns, size_bytes, ino FROM sources WHERE source IN ({ph})",  # noqa: S608
        list(by_bucket),
    ).fetchall()
    bucket_meta = {str(r[0]): (str(r[1]), int(r[2]), int(r[3]), int(r[4])) for r in meta_rows}

    out: dict[str, dict[str, Any]] = {}
    for bucket, entries in by_bucket.items():
        _hydrate_bucket(store, bucket, entries, bucket_meta, out)
    return out


def _fold_marks(value: str) -> str:
    """Compose to NFC and drop residual combining marks so Latin NFD, Hangul, and kana reach FTS5 intact."""
    return "".join(ch for ch in unicodedata.normalize("NFC", value) if not unicodedata.combining(ch))


def parse_query_clauses(raw: str, *, fold: Callable[[str], str] = _fold_marks) -> list[tuple[str, str]]:
    """Tokenize free-text query into `("phrase"|"prefix"|"word", folded)` clauses enforcing length & term bounds."""
    stripped = raw.strip()
    if len(stripped) > _MAX_QUERY_CHARS:
        raise InputError(f"query exceeds {_MAX_QUERY_CHARS} characters")
    clauses: list[tuple[str, str]] = []
    for m in _FTS_TOKEN_RE.finditer(stripped):
        phrase, word = m.group(1), m.group(2)
        if phrase is not None:
            words = WORD_RE.findall(fold(phrase))
            if words:
                clauses.append(("phrase", " ".join(words)))
        elif word:
            prefix = word.endswith("*") and len(word) > 1
            core = word[:-1] if prefix else word
            parts = WORD_RE.findall(fold(core))
            if not parts:
                continue
            if prefix:
                clauses.extend(("word", p) for p in parts[:-1])
                clauses.append(("prefix", parts[-1]))
            else:
                clauses.extend(("word", p) for p in parts)
        if len(clauses) > _MAX_QUERY_CLAUSES:
            raise InputError(f"query exceeds {_MAX_QUERY_CLAUSES} terms")
    return clauses


def build_fts_query(raw: str) -> str:
    """Convert free-text query into a safe SQLite FTS5 MATCH expression (multi-term AND, phrases, prefix `*`)."""
    clauses = parse_query_clauses(raw, fold=_fold_marks)
    out: list[str] = []
    for kind, val in clauses:
        escaped = val.replace('"', '""')
        out.append(f'"{escaped}"*' if kind == "prefix" else f'"{escaped}"')
    return " AND ".join(out)


def _build_search_where(
    *,
    kind: str,
    source: str,
    ref_prefix: str,
    rtype: str,
    status: str,
    tag: str,
    since_key: str,
    links_to: Sequence[str],
    exclude: Iterable[str],
) -> tuple[list[str], list[Any]] | None:
    where: list[str] = []
    params: list[Any] = []
    for col, val in (("r.kind", kind), ("r.source", source), ("r.type", rtype), ("r.status", status)):
        if val:
            where.append(f"{col} = ?")
            params.append(val)
    if ref_prefix:
        pfx_slash = f"{ref_prefix}/"
        where.append("(r.ref = ? OR r.ref = ? OR r.ref = ? OR substr(r.ref, 1, ?) = ?)")
        params.extend((ref_prefix, f"{ref_prefix}.md", f"{ref_prefix}/index.md", len(pfx_slash), pfx_slash))
    if tag:
        if any(ch.isspace() for ch in tag):
            return None
        where.append("instr(' ' || r.tags_text || ' ', ?) > 0")
        params.append(f" {tag} ")
    if since_key:
        where.append("r.sort_ts >= ?")
        params.append(since_key)
    if links_to:
        lt_list = list(dict.fromkeys(links_to))
        ph = ", ".join("?" for _ in lt_list)
        where.append(f"EXISTS (SELECT 1 FROM links l WHERE l.src_ref = r.ref AND l.to_ref IN ({ph}))")  # noqa: S608
        params.extend(lt_list)
    if excl := sorted({s for s in exclude if s}):
        placeholders = ", ".join("?" for _ in excl)
        where.append(f"r.source NOT IN ({placeholders})")
        params.extend(excl)
    return where, params


def search_fts(
    con: sqlite3.Connection,
    store: Store,
    *,
    query_text: str = "",
    kind: str = "",
    source: str = "",
    ref_prefix: str = "",
    rtype: str = "",
    status: str = "",
    tag: str = "",
    since_key: str = "",
    links_to: Sequence[str] = (),
    exclude: Iterable[str] = (),
    limit: int | None = 20,
) -> tuple[list[tuple[dict[str, Any], float]], bool]:
    """Execute ranked BM25 (note-boosted) or structured filter query over `.bf/cache/index.sqlite3` and hydrate hits."""
    built = _build_search_where(
        kind=kind,
        source=source,
        ref_prefix=ref_prefix,
        rtype=rtype,
        status=status,
        tag=tag,
        since_key=since_key,
        links_to=links_to,
        exclude=exclude,
    )
    if built is None:
        return [], False
    where, params = built
    fts_expr = build_fts_query(query_text) if query_text else ""
    if query_text and not fts_expr:
        return [], False

    lim_sql = "" if limit is None else " LIMIT ?"
    if fts_expr:
        where.insert(0, "fts MATCH ?")
        exec_params: list[Any] = [NOTE_BOOST, fts_expr, *params]
        where_sql = " AND ".join(where)
        sql = (
            "SELECT r.ref, r.source, r.kind, r.file_offset, r.byte_len, "  # noqa: S608
            "(bm25(fts, 10.0, 5.0, 3.0, 4.0, 2.0, 1.0) * CASE WHEN r.kind = 'note' THEN ? ELSE 1.0 END) AS score "
            f"FROM fts JOIN records r ON r.rowid = fts.rowid WHERE {where_sql} "
            f"ORDER BY score ASC, r.sort_ts DESC, r.ref ASC{lim_sql}"
        )
    else:
        exec_params = list(params)
        where_sql = (" WHERE " + " AND ".join(where)) if where else ""
        sql = (
            f"SELECT r.ref, r.source, r.kind, r.file_offset, r.byte_len, 0.0 AS score FROM records r{where_sql} "  # noqa: S608
            "ORDER BY CASE WHEN r.kind = 'note' THEN 0 ELSE 1 END ASC, "
            f"r.sort_ts DESC, r.ref ASC{lim_sql}"
        )
    if limit is not None:
        exec_params.append(limit + 1)

    rows = con.execute(sql, exec_params).fetchall()
    truncated = limit is not None and len(rows) > limit
    picked = rows[:limit] if limit is not None else rows
    hydrated = hydrate_rows(con, store, [(str(r[0]), str(r[1]), str(r[2]), int(r[3]), int(r[4])) for r in picked])
    out: list[tuple[dict[str, Any], float]] = []
    for ref_val, _, _, _, _, score in picked:
        if (rec := hydrated.get(str(ref_val))) is not None:
            out.append((rec, round(-float(score), 4) if fts_expr else 0.0))
    return out, truncated


def lookup_ref(con: sqlite3.Connection, store: Store, ref: str) -> dict[str, Any] | None:
    row = con.execute(
        "SELECT ref, source, kind, file_offset, byte_len FROM records WHERE ref = ? LIMIT 1", (ref,)
    ).fetchone()
    if row is None:
        return None
    hydrated = hydrate_rows(con, store, [(str(row[0]), str(row[1]), str(row[2]), int(row[3]), int(row[4]))])
    return hydrated.get(str(row[0]))


def lookup_existing_refs(con: sqlite3.Connection, source: str, wanted_refs: Collection[str]) -> set[str]:
    """Return the subset of `wanted_refs` present in `records` for memory `source`."""
    sql = "SELECT ref FROM records WHERE kind = 'memory' AND source = ? AND ref IN "
    return {str(row[0]) for row in iter_sql_chunks(con, sql, sorted(wanted_refs), head_params=(source,))}


def lookup_alias(
    con: sqlite3.Connection,
    store: Store,
    identity: str,
    *,
    kind: str = "",
    sources: Collection[str] | None = None,
) -> dict[str, Any] | None:
    """Resolve `identity` via `aliases` / `entity` preferring authored notes, then alphabetical ref."""
    candidates = list(refs.alias_variants(identity))
    if not candidates:
        return None
    placeholders = ", ".join("?" for _ in candidates)
    where = [f"a.alias IN ({placeholders})"]
    params: list[Any] = list(candidates)
    if kind:
        where.append("r.kind = ?")
        params.append(kind)
    where_sql = " AND ".join(where)
    if sources is None:
        sql = (
            "SELECT r.ref, r.source, r.kind, r.file_offset, r.byte_len "  # noqa: S608
            "FROM aliases a JOIN records r ON r.ref = a.ref "
            f"WHERE {where_sql} "
            "ORDER BY CASE WHEN r.kind = 'note' THEN 0 ELSE 1 END ASC, r.ref ASC LIMIT 1"
        )
        row = con.execute(sql, params).fetchone()
    else:
        allowed = set(sources)
        if not allowed:
            return None
        sql = (
            "SELECT r.ref, r.source, r.kind, r.file_offset, r.byte_len "  # noqa: S608
            "FROM aliases a JOIN records r ON r.ref = a.ref "
            f"WHERE {where_sql} "
            "ORDER BY CASE WHEN r.kind = 'note' THEN 0 ELSE 1 END ASC, r.ref ASC"
        )
        row = next((r for r in con.execute(sql, params) if str(r[1]) in allowed), None)
    if row is None:
        return None
    hydrated = hydrate_rows(con, store, [(str(row[0]), str(row[1]), str(row[2]), int(row[3]), int(row[4]))])
    return hydrated.get(str(row[0]))
