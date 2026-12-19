"""Strictly read-only offset-indexed SQLite FTS5 + ref/alias/link cache under `.bf/cache/index.sqlite3`.

Flat JSONL (`memories/_notes.jsonl` and `memories/<source>.jsonl`) stays canonical on disk.
Write commands (`bf build`, `bf ingest`) update `.bf/cache/index.sqlite3` incrementally via `bf.index_sync`.
Read-only commands (`bf query`, `bf read`, `bf review`, `bf status`) open it strictly read-only (`mode=ro`),
hydrate matched records via `os.pread` from canonical JSONL, and fall back gracefully to streaming JSONL.
"""

from __future__ import annotations

import os
import re
import sqlite3
import stat
import unicodedata
from collections.abc import Callable, Collection, Iterable, Iterator, Sequence
from contextlib import closing, suppress
from dataclasses import dataclass
from typing import Any

from bf import models, refs
from bf.models import NOTES_FILE, Error, InputError, decode
from bf.storage import Store, fstat_regular, memory_file, open_regular, pread_exact, private_dir

CACHE_PARTS = (".bf", "cache")
INDEX_NAME = "index.sqlite3"
CORPUS_LOCK = "corpus.lock"
SCHEMA_VERSION = 5
SQL_CHUNK_SIZE = 500
DB_SIDECARS = ("", "-journal", "-wal", "-shm")
NOTE_BOOST = 2.5
_MAX_QUERY_CHARS = 1024
_MAX_QUERY_CLAUSES = 64
_FTS_TOKEN_RE = re.compile(r'"([^"]+)"|(\S+)')
WORD_RE = re.compile(r"[^\W_]+", re.UNICODE)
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


class IndexStaleError(Error):
    """Raised when a canonical JSONL file changed between SQLite lookup and `os.pread` hydration."""


@dataclass(frozen=True, slots=True)
class QuerySpec:
    """Shared filter and ranking parameters for SQLite FTS5 and JSONL fallback queries."""

    query_text: str = ""
    scopes: tuple[tuple[str, str, str], ...] = ()
    rtype: str = ""
    status: str = ""
    tag: str = ""
    since_key: str = ""
    until_key: str = ""
    links_to: tuple[str, ...] = ()
    exclude: frozenset[str] = frozenset()
    exclude_closed_actions: bool = False
    limit: int | None = 20


def cache_dir(store: Store, *, create: bool = True) -> Store:
    return private_dir(store, *CACHE_PARTS, create=create, durable=False)


def bucket_path(bucket: str) -> str:
    if bucket == "_notes":
        return NOTES_FILE
    if models.NAME_RE.fullmatch(bucket):
        return memory_file(bucket)
    raise IndexStaleError(f"index contains invalid bucket name {bucket!r}")


def check_db_files(cdir: Store, *, reject_sidecars: bool = False) -> bool:
    """Verify `.bf/cache/index.sqlite3` (user-owned 0600) and sidecars (user-owned regular files, no symlinks)."""
    for suffix in DB_SIDECARS:
        leaf = f"{INDEX_NAME}{suffix}"
        with cdir.parent(leaf) as (parent, name):
            try:
                info = os.stat(name, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(info.st_mode):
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


def check_db_fd(cdir: Store, flags: int, *, check_header: bool = False) -> None:
    """Verify `.bf/cache/index.sqlite3` descriptor is a user-owned `0600` regular file (and non-WAL if read-only)."""
    with cdir.parent(INDEX_NAME) as (parent, leaf):
        fd = open_regular(parent, leaf, f".bf/cache/{INDEX_NAME}", flags, 0o600)
    try:
        fstat_regular(fd, f".bf/cache/{INDEX_NAME}", private=True)
        if check_header:
            header = os.pread(fd, 20, 0)
            # Require rollback-journal header (0x01 0x01) so ?mode=ro never creates a -shm file.
            if len(header) < 20 or header[:16] != b"SQLite format 3\x00" or header[18:20] != b"\x01\x01":
                raise Error("non-rollback-journal index header")
    finally:
        os.close(fd)


def verify_schema_safe(con: sqlite3.Connection) -> None:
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


def has_expected_schema(con: sqlite3.Connection) -> bool:
    if con.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
        return False
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    return _EXPECTED_TABLES.issubset(tables)


def open_readonly(store: Store) -> sqlite3.Connection | None:
    """Open `.bf/cache/index.sqlite3` strictly read-only (`mode=ro`) after checking `O_NOFOLLOW`, `0600`, non-WAL, and schema."""
    con: sqlite3.Connection | None = None
    try:
        cdir = cache_dir(store, create=False)
        if not check_db_files(cdir, reject_sidecars=True):
            return None
        check_db_fd(cdir, os.O_RDONLY, check_header=True)
        con = sqlite3.connect(f"{(cdir.root / INDEX_NAME).as_uri()}?mode=ro", uri=True, timeout=1.0)
        verify_schema_safe(con)
        con.execute("PRAGMA query_only = ON")
        if not has_expected_schema(con):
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


def read_meta(con: sqlite3.Connection, key: str) -> str:
    """Read metadata `key` from an already-open SQLite connection, returning `''` if absent or unreadable."""
    try:
        row = con.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return str(row[0]) if row else ""
    except sqlite3.Error:
        return ""


def get_meta(store: Store, key: str) -> str:
    """Read a metadata value from `.bf/cache/index.sqlite3` strictly read-only, returning `''` if absent or corrupt."""
    con = open_readonly(store)
    if con is None:
        return ""
    with closing(con):
        return read_meta(con, key)


def collect_desired_buckets(
    store: Store, sources: Iterable[str], *, include_notes: bool = True, ignored: Collection[str] = ()
) -> tuple[dict[str, tuple[int, int, int]], set[str]]:
    desired: dict[str, tuple[int, int, int]] = {}
    if include_notes:
        with suppress(FileNotFoundError):
            st = store.stat(NOTES_FILE)
            desired["_notes"] = (st.st_mtime_ns, st.st_size, st.st_ino)
    src_set: set[str] = set()
    for src in sources:
        if src in ignored:
            continue
        src_set.add(src)
        with suppress(FileNotFoundError):
            st = store.stat(memory_file(src))
            desired[src] = (st.st_mtime_ns, st.st_size, st.st_ino)
    return desired, src_set


def _brain_matches(con: sqlite3.Connection, brain_name: str) -> bool:
    return not brain_name or read_meta(con, "brain") == brain_name


def partition_freshness(
    con: sqlite3.Connection | None,
    store: Store,
    sources: Iterable[str],
    *,
    include_notes: bool = True,
    exact_sources: bool = True,
    ignore_sources: Iterable[str] = (),
    brain_name: str = "",
    expected_fts_excluded: Collection[str] | None = None,
) -> tuple[dict[str, tuple[int, int]], set[str], bool]:
    """Partition requested buckets against an already-open read-only `con` into `(fresh_meta, stale_buckets, any_stale)`."""
    ignored = set(ignore_sources)
    desired, src_set = collect_desired_buckets(store, sources, include_notes=include_notes, ignored=ignored)
    if con is None:
        return {}, set(desired), bool(desired)
    if not _brain_matches(con, brain_name):
        return {}, set(desired), True
    all_rows = con.execute(
        "SELECT source, mtime_ns, size_bytes, ino, record_count, fts_indexed FROM sources"
    ).fetchall()
    all_indexed = {str(row[0]): ((int(row[1]), int(row[2]), int(row[3])), int(row[4]), int(row[5])) for row in all_rows}
    fts_excl = frozenset(expected_fts_excluded) if expected_fts_excluded is not None else None
    fresh_meta: dict[str, tuple[int, int]] = {}
    stale_buckets: set[str] = set()
    for key, disk_sig in desired.items():
        idx_entry = all_indexed.get(key)
        fts_ok = idx_entry is not None and (
            fts_excl is None or key == "_notes" or idx_entry[2] == (0 if key in fts_excl else 1)
        )
        if idx_entry is not None and idx_entry[0] == disk_sig and fts_ok:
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
    return fresh_meta, stale_buckets, bool(stale_buckets) or extra_deleted


def index_freshness(
    store: Store,
    sources: Iterable[str],
    *,
    include_notes: bool = True,
    exact_sources: bool = True,
    ignore_sources: Iterable[str] = (),
    brain_name: str = "",
    expected_fts_excluded: Collection[str] | None = None,
) -> tuple[dict[str, tuple[int, int]], bool, str]:
    """Read-only O(sources) freshness check returning `(fresh_meta, any_stale, build_sig)` and closing SQLite cleanly."""
    con = open_readonly(store)
    if con is None:
        fresh_meta, _, any_stale = partition_freshness(
            None,
            store,
            sources,
            include_notes=include_notes,
            exact_sources=exact_sources,
            ignore_sources=ignore_sources,
            brain_name=brain_name,
            expected_fts_excluded=expected_fts_excluded,
        )
        return fresh_meta, any_stale, ""
    try:
        with closing(con):
            fresh_meta, _, any_stale = partition_freshness(
                con,
                store,
                sources,
                include_notes=include_notes,
                exact_sources=exact_sources,
                ignore_sources=ignore_sources,
                brain_name=brain_name,
                expected_fts_excluded=expected_fts_excluded,
            )
            return fresh_meta, any_stale, read_meta(con, "build_sig")
    except sqlite3.Error:
        return {}, True, ""


def fresh_source_count(
    con: sqlite3.Connection | None, store: Store, bucket_key: str, rel_path: str, *, brain_name: str = ""
) -> int | None:
    """Return indexed `record_count` if `bucket_key` in open read-only `con` matches `rel_path`'s disk stat, else `None`."""
    if con is None:
        return None
    try:
        if not _brain_matches(con, brain_name):
            return None
        row = con.execute(
            "SELECT mtime_ns, size_bytes, ino, record_count FROM sources WHERE source = ?", (bucket_key,)
        ).fetchone()
        if row is None:
            return None
        st = store.stat(rel_path)
    except (sqlite3.Error, Error, OSError):
        return None
    return int(row[3]) if (int(row[0]), int(row[1]), int(row[2])) == (st.st_mtime_ns, st.st_size, st.st_ino) else None


def is_source_fresh(
    con: sqlite3.Connection, store: Store, bucket_key: str, rel_path: str, *, brain_name: str = ""
) -> bool:
    """Return True if `bucket_key` in open read-only `con` matches `(mtime_ns, size_bytes, ino)` of `rel_path`."""
    if not _brain_matches(con, brain_name):
        return False
    row = con.execute("SELECT mtime_ns, size_bytes, ino FROM sources WHERE source = ?", (bucket_key,)).fetchone()
    try:
        st = store.stat(rel_path)
    except FileNotFoundError:
        return row is None
    return row is not None and (int(row[0]), int(row[1]), int(row[2])) == (st.st_mtime_ns, st.st_size, st.st_ino)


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
    if rel_path != bucket_path(bucket):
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


def hydrate_rows(con: sqlite3.Connection, store: Store, rows: Sequence[tuple[Any, ...]]) -> dict[str, dict[str, Any]]:
    """Batch-hydrate matched `(ref, source, kind, file_offset, byte_len, ...)` rows via `os.pread` with stat verification."""
    if not rows:
        return {}
    by_bucket: dict[str, list[tuple[str, int, int]]] = {}
    for row in rows:
        ref, source, kind, offset, byte_len = str(row[0]), str(row[1]), str(row[2]), int(row[3]), int(row[4])
        bucket = "_notes" if kind == "note" else source
        by_bucket.setdefault(bucket, []).append((ref, offset, byte_len))

    meta_sql = "SELECT source, path, mtime_ns, size_bytes, ino FROM sources WHERE source IN "
    bucket_meta = {
        str(r[0]): (str(r[1]), int(r[2]), int(r[3]), int(r[4]))
        for r in iter_sql_chunks(con, meta_sql, sorted(by_bucket))
    }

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
            parts = WORD_RE.findall(fold(word[:-1] if prefix else word))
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
    return " AND ".join(
        f'"{escaped}"*' if kind == "prefix" else f'"{escaped}"'
        for kind, val in clauses
        for escaped in (val.replace('"', '""'),)
    )


def _scope_sql(scopes: Sequence[tuple[str, str, str]]) -> tuple[str, list[Any]]:
    branches: list[str] = []
    params: list[Any] = []
    for s_kind, s_source, s_prefix in scopes:
        parts: list[str] = []
        if s_kind:
            parts.append("r.kind = ?")
            params.append(s_kind)
        if s_source:
            parts.append("r.source = ?")
            params.append(s_source)
        if s_prefix:
            if s_prefix.endswith(".md"):
                parts.append("r.ref = ?")
                params.append(s_prefix)
            else:
                pfx_slash = f"{s_prefix}/"
                parts.append("(r.ref = ? OR r.ref = ? OR r.ref = ? OR substr(r.ref, 1, ?) = ?)")
                params.extend((s_prefix, f"{s_prefix}.md", f"{s_prefix}/index.md", len(pfx_slash), pfx_slash))
        if parts:
            branches.append(f"({' AND '.join(parts)})" if len(parts) > 1 else parts[0])
    if not branches:
        return "", []
    return (f"({' OR '.join(branches)})" if len(branches) > 1 else branches[0]), params


def _build_search_where(spec: QuerySpec) -> tuple[list[str], list[Any]] | None:
    where: list[str] = []
    params: list[Any] = []
    scope_expr, scope_params = _scope_sql(spec.scopes)
    if scope_expr:
        where.append(scope_expr)
        params.extend(scope_params)
    for col, val in (("r.type", spec.rtype), ("r.status", spec.status)):
        if val:
            where.append(f"{col} = ?")
            params.append(val)
    if spec.tag:
        if any(ch.isspace() for ch in spec.tag):
            return None
        where.append("instr(' ' || r.tags_text || ' ', ?) > 0")
        params.append(f" {spec.tag} ")
    if spec.since_key:
        where.append("r.sort_ts >= ?")
        params.append(spec.since_key)
    if spec.until_key:
        where.append("r.sort_ts != '' AND r.sort_ts <= ?")
        params.append(spec.until_key)
    if spec.links_to:
        lt_list = list(dict.fromkeys(spec.links_to))
        ph = ", ".join("?" for _ in lt_list)
        where.append(f"EXISTS (SELECT 1 FROM links l WHERE l.src_ref = r.ref AND l.to_ref IN ({ph}))")  # noqa: S608
        params.extend(lt_list)
    if excl := sorted({s for s in spec.exclude if s}):
        placeholders = ", ".join("?" for _ in excl)
        where.append(f"r.source NOT IN ({placeholders})")
        params.extend(excl)
    if spec.exclude_closed_actions:
        where.append("NOT (r.kind = 'note' AND r.source = 'actions' AND r.status IN ('done', 'cancelled'))")
    return where, params


def search_fts(
    con: sqlite3.Connection,
    store: Store,
    spec: QuerySpec | None = None,
    *,
    query_text: str = "",
) -> tuple[list[tuple[dict[str, Any], float]], bool]:
    """Execute ranked BM25 (note-boosted) or structured filter query over `.bf/cache/index.sqlite3` and hydrate hits."""
    eff = spec if spec is not None else QuerySpec(query_text=query_text)
    if (built := _build_search_where(eff)) is None:
        return [], False
    where, params = built
    fts_expr = build_fts_query(eff.query_text) if eff.query_text else ""
    if eff.query_text and not fts_expr:
        return [], False

    lim_sql = "" if eff.limit is None else " LIMIT ?"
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
    if eff.limit is not None:
        exec_params.append(eff.limit + 1)

    rows = con.execute(sql, exec_params).fetchall()
    truncated = eff.limit is not None and len(rows) > eff.limit
    picked = rows[: eff.limit] if eff.limit is not None else rows
    hydrated = hydrate_rows(con, store, picked)
    out = [
        (rec, round(-float(score), 4) if fts_expr else 0.0)
        for ref_val, _, _, _, _, score in picked
        if (rec := hydrated.get(str(ref_val))) is not None
    ]
    return out, truncated


def lookup_ref(con: sqlite3.Connection, store: Store, ref: str) -> dict[str, Any] | None:
    row = con.execute(
        "SELECT ref, source, kind, file_offset, byte_len FROM records WHERE ref = ? LIMIT 1", (ref,)
    ).fetchone()
    return hydrate_rows(con, store, (row,)).get(str(row[0])) if row is not None else None


def lookup_existing_refs(con: sqlite3.Connection, source: str, wanted_refs: Collection[str]) -> set[str]:
    """Return the subset of `wanted_refs` present in `records` for memory `source`."""
    sql = "SELECT ref FROM records WHERE kind = 'memory' AND source = ? AND ref IN "
    return {str(row[0]) for row in iter_sql_chunks(con, sql, sorted(wanted_refs), head_params=(source,))}


def lookup_existing_aliases(con: sqlite3.Connection, wanted_aliases: Collection[str]) -> set[str]:
    """Return the subset of `wanted_aliases` present in `aliases` for memory records."""
    sql = (
        "SELECT DISTINCT a.alias FROM aliases a JOIN records r ON r.ref = a.ref WHERE r.kind = 'memory' AND a.alias IN "
    )
    return {str(row[0]) for row in iter_sql_chunks(con, sql, sorted(wanted_aliases))}


def known_alias_prefixes(con: sqlite3.Connection) -> set[str]:
    """Return distinct `<prefix>` stems from valid memory `<prefix>:<id>` aliases (stripping leading `urn:`)."""
    rows = con.execute(
        "WITH bare_aliases(bare) AS ("
        "  SELECT CASE WHEN lower(substr(a.alias, 1, 4)) = 'urn:' THEN substr(a.alias, 5) ELSE a.alias END"
        "  FROM aliases a JOIN records r ON r.ref = a.ref WHERE r.kind = 'memory'"
        "), split_aliases(pfx, rest) AS ("
        "  SELECT substr(bare, 1, instr(bare, ':') - 1), substr(bare, instr(bare, ':') + 1)"
        "  FROM bare_aliases WHERE instr(bare, ':') > 1"
        ") SELECT DISTINCT pfx FROM split_aliases "
        "WHERE rest != '' AND substr(rest, 1, 2) != '//' AND instr(rest, '#') = 0 "
        "AND (instr(rest, '?') = 0 OR lower(substr(rest, 1, 7)) = 'http://' OR lower(substr(rest, 1, 8)) = 'https://') "
        "AND instr(rest, ' ') = 0 AND instr(rest, char(9)) = 0 AND instr(rest, char(10)) = 0 AND instr(rest, char(13)) = 0"
    )
    return {str(row[0]) for row in rows if row[0]}


def lookup_alias(
    con: sqlite3.Connection,
    store: Store,
    identity: str,
    *,
    kind: str = "",
    sources: Collection[str] | None = None,
    allow_row: Callable[[str, str, str], bool] | None = None,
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
    sql = (
        "SELECT r.ref, r.source, r.kind, r.file_offset, r.byte_len "  # noqa: S608
        f"FROM aliases a JOIN records r ON r.ref = a.ref WHERE {' AND '.join(where)} "
        "ORDER BY CASE WHEN r.kind = 'note' THEN 0 ELSE 1 END ASC, r.ref ASC"
    )
    if sources is None and allow_row is None:
        row = con.execute(f"{sql} LIMIT 1", params).fetchone()
    else:
        allowed = set(sources) if sources is not None else None
        if allowed is not None and not allowed:
            return None
        row = next(
            (
                r
                for r in con.execute(sql, params)
                if (allowed is None or str(r[1]) in allowed)
                and (allow_row is None or allow_row(str(r[0]), str(r[1]), str(r[2])))
            ),
            None,
        )
    return hydrate_rows(con, store, (row,)).get(str(row[0])) if row is not None else None
