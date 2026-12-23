"""Unified JSONL record storage (`memories/<source>.jsonl`, `memories/_notes.jsonl`), parsing, validation, and ingestion."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import closing, nullcontext, suppress
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from bf import config, events, index, index_sync, models, refs, schemas, storage
from bf.models import (
    DEFAULT_NOTES,
    RESERVED_MEMORY_SOURCES,
    Error,
    InputError,
    clean,
    decode,
    encode,
    now_utc,
    safe_error,
    sanitize_record_strings,
)
from bf.storage import Store, memory_file, source_lock

__all__ = [
    "Mode",
    "forgotten_ids",
    "ingest",
    "parse_batch",
]
Mode = Literal["upsert", "snapshot"]
MAX_EVENT_REFS = 64
MAX_EVENT_REFS_BYTES = 32_768
_NOTE_ROOTS = tuple(f"{folder}/" for folder in DEFAULT_NOTES)


@dataclass(slots=True)
class _MergeStats:
    next_lines: dict[str, bytes]
    changed_by_ref: dict[str, dict[str, Any]]
    added_refs: list[str]
    updated_refs: list[str]
    removed_ids: list[str]
    unchanged: int
    skipped_forgotten: int


def _parse_incomplete_flag(inc: object, label: str) -> tuple[bool, int]:
    if isinstance(inc, dict) and set(inc) == {"missed"} and type(m := inc["missed"]) is int and m >= 0:
        return m > 0, m
    if isinstance(inc, bool):
        return inc, 0
    raise Error(f"{label}.incomplete: expected a boolean or {{'missed': non-negative integer}}")


def _check_record_array(raw: object, label: str) -> list[dict[str, Any]]:
    if not isinstance(raw, list) or not all(isinstance(x, dict) for x in raw):
        raise Error(f"{label}: expected a JSON array of record objects")
    return [dict(x) for x in raw]


def _parse_envelope_dict(whole: dict[str, Any], label: str) -> tuple[list[dict[str, Any]], bool, int]:
    if set(whole) == {"incomplete"}:
        inc_flag, missed = _parse_incomplete_flag(whole["incomplete"], label)
        return [], inc_flag, missed
    if "records" not in whole or "id" in whole:
        return [dict(whole)], False, 0
    if extra := sorted(set(whole) - {"records", "incomplete"}):
        raise Error(f"{label}: unknown batch envelope keys {', '.join(extra)}")
    recs = _check_record_array(whole["records"], f"{label}.records")
    inc_flag, missed = _parse_incomplete_flag(whole["incomplete"], label) if "incomplete" in whole else (False, 0)
    return recs, inc_flag, missed


def _try_decode_whole_object(text: str, label: str) -> dict[str, Any] | None:
    try:
        whole = decode(text, label)
    except Error as err:
        if "duplicate key" in str(err) or "must be finite" in str(err):
            raise
        return None
    return whole if isinstance(whole, dict) else None


def parse_batch(data: bytes, label: str = "input") -> tuple[list[dict[str, Any]], bool, int]:
    """Parse JSON array, `{"records": [...], "incomplete"?}` envelope, single object, or streaming JSONL with `{"incomplete": ...}` trailer."""
    if len(data) > models.MAX_BATCH:
        raise Error(f"{label} exceeds {models.MAX_BATCH} bytes; split the batch")
    try:
        text = data.decode("utf-8").removeprefix("\ufeff").strip()
    except UnicodeDecodeError as error:
        raise Error(f"{label} is not valid UTF-8") from error
    if not text:
        return [], False, 0
    if text.startswith("["):
        return _check_record_array(decode(text, label), label), False, 0
    if text.startswith("{") and (whole := _try_decode_whole_object(text, label)) is not None:
        return _parse_envelope_dict(whole, label)
    items: list[dict[str, Any]] = []
    incomplete = False
    missed_total = 0
    for num, ln in enumerate(text.replace("\r\n", "\n").replace("\r", "\n").split("\n"), 1):
        if stripped := ln.strip():
            line_lbl = f"{label} line {num}"
            if not isinstance(parsed := decode(stripped, line_lbl), dict):
                raise Error(f"{line_lbl}: expected a JSON object")
            if set(parsed) == {"incomplete"}:
                line_inc, line_missed = _parse_incomplete_flag(parsed.get("incomplete"), line_lbl)
                incomplete = incomplete or line_inc
                missed_total += line_missed
            else:
                items.append(dict(parsed))
    return items, incomplete, missed_total


def _is_note_or_sibling_path(tgt: str, sibling_roots: Mapping[str, str] | None) -> bool:
    stripped = tgt[1:] if tgt.startswith("/") and not tgt.startswith("//") else tgt
    if stripped.startswith(_NOTE_ROOTS) or tgt.startswith("../"):
        return True
    return bool(sibling_roots and "/" in tgt and tgt.split("/", 1)[0] in sibling_roots)


def _unpack_link_dict(
    item: dict[str, Any], label: str, sibling_roots: Mapping[str, str] | None = None
) -> tuple[str, str, dict[str, str], bool, str]:
    if extra := sorted(set(item) - {"to", "kind", "anchor", "rel", "meta", "section"}):
        raise Error(f"{label}.links: unknown link keys {', '.join(extra)}; put metadata under 'meta'")
    for field_key in ("kind", "anchor", "section"):
        if item.get(field_key) is not None and not isinstance(item[field_key], str):
            raise Error(f"{label}.links: {field_key} must be a string")
    raw_meta = {} if item.get("meta") is None else item["meta"]
    if not isinstance(raw_meta, dict) or not all(isinstance(x, str) for kv in raw_meta.items() for x in kv):
        raise Error(f"{label}.links: link meta must map strings to strings")
    meta: dict[str, str] = {str(k): str(v) for k, v in raw_meta.items()}
    if "rel" in item and item["rel"] is not None:
        if not isinstance(rel_s := item["rel"], str) or not rel_s.strip():
            raise Error(f"{label}.links: rel must be a non-empty string")
        rel_clean = rel_s.strip()
        if "rel" in meta and meta["rel"] != rel_clean:
            raise Error(f"{label}.links: conflicting link rel {rel_clean!r} vs meta.rel {meta['rel']!r}")
        meta["rel"] = rel_clean
    tgt, frag = str(item["to"]), str(item.get("anchor") or "")
    if frag and "#" in tgt and tgt.partition("#")[2] != frag:
        raise Error(f"{label}.links: conflicting #anchor on target")
    tgt = f"{tgt}#{frag}" if frag and "#" not in tgt else tgt
    return (
        tgt,
        str(item.get("section") or ""),
        meta,
        not _is_note_or_sibling_path(tgt, sibling_roots),
        str(item.get("kind") or ""),
    )


def normalize_record_links(
    raw_links: object, label: str, brain_name: str, *, sibling_roots: Mapping[str, str] | None = None
) -> list[dict[str, Any]]:
    if raw_links is None:
        return []
    if not isinstance(raw_links, list):
        raise Error(f"{label}.links must be a list")
    out: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()
    for item in raw_links:
        if isinstance(item, str):
            if not item.strip():
                raise Error(f"{label}.links entries must be nonempty link targets")
            tgt, sec, meta, req, kind = item, "", None, not _is_note_or_sibling_path(item, sibling_roots), ""
        elif isinstance(item, dict) and isinstance(item.get("to"), str):
            tgt, sec, meta, req, kind = _unpack_link_dict(item, label, sibling_roots)
        else:
            raise Error(f"{label}.links entries must be target strings or link objects")
        parsed = refs.parse_link(
            label,
            tgt,
            brain_name,
            section=sec,
            attr_meta=meta,
            relative_base=False,
            require_uri=req,
            sibling_roots=sibling_roots,
        )
        if kind and parsed["kind"] != kind:
            raise Error(f"{label}.links: link kind {kind!r} does not match target")
        if prob := refs.record_link_problem(parsed):
            raise Error(f"{label}: {prob}")
        refs.add_link(seen, out, parsed)
    return refs.dedupe_typed_links(out)


def _validate_record_id(raw: dict[str, Any], label: str) -> str:
    raw_id_orig = raw.get("id")
    if not isinstance(raw_id_orig, str):
        raise Error(f"{label}: missing required string 'id'")
    if models.invisible(raw_id_orig):
        raise Error(f"{label}.id must contain no invisible format characters")
    rec_id = clean(models.strip_unsafe_text(raw_id_orig), f"{label}.id")
    if not refs.is_valid_record_id(rec_id):
        raise Error(f"{label}.id must contain no whitespace, '#', '//' prefix, or non-URL '?'")
    return rec_id


def _normalize_optional_record_fields(rec: dict[str, Any], label: str) -> None:
    if (txt := rec.get("text")) is None:
        rec["text"] = ""
    elif not isinstance(txt, str) or len(txt) > 4 << 20:
        raise Error(f"{label}.text {'exceeds 4 MiB' if isinstance(txt, str) else 'must be a string'}")
    if "url" in rec:
        if not isinstance(rec["url"], str):
            raise Error(f"{label}.url must be a string")
        if rec["url"]:
            rec["url"] = refs.validate_url(rec["url"], f"{label}.url")
        else:
            rec.pop("url")
    for field_name in ("created", "updated"):
        if field_name in rec:
            if not isinstance(val := rec[field_name], str):
                raise Error(f"{label}.{field_name} must be an ISO 8601 date or timestamp string")
            if not val:
                del rec[field_name]
            else:
                rec[field_name] = models.normalize_iso_date_or_time(val, f"{label}.{field_name}")
    if "stale_after" in rec and rec["stale_after"] is not None:
        rec["stale_after"] = models.validate_stale_after(rec["stale_after"], f"{label}.stale_after")


def _prepare_record(
    raw: dict[str, Any], source: str, idx: int, brain_name: str, sibling_roots: Mapping[str, str] | None = None
) -> dict[str, Any]:
    label = f"{source}[{idx}]"
    rec_id = _validate_record_id(raw, label)
    rec = sanitize_record_strings(dict(raw))
    if not isinstance(raw_title := rec.get("title"), str):
        raise Error(f"{label}: missing required string 'title'")
    exp_ref = f"{source}:{rec_id}"
    rec["id"] = rec_id
    rec["title"] = clean(models.strip_unsafe_text(raw_title), f"{label}.title")
    for key, exp in (("source", source), ("ref", exp_ref), ("kind", "memory")):
        if key in rec and rec[key] != exp:
            raise Error(f"{label}.{key} must {'equal' if key == 'kind' else 'match'} {exp!r}")
    rec["source"], rec["ref"], rec["kind"] = source, exp_ref, "memory"
    _normalize_optional_record_fields(rec, label)
    rec["tags"] = refs.normalize_tags(rec["tags"], label) if rec.get("tags") is not None else []
    rec["links"] = normalize_record_links(rec.get("links"), label, brain_name, sibling_roots=sibling_roots)
    rec.pop("ingested_at", None)
    encode(rec)
    return rec


def _bound_refs(ref_list: list[str]) -> tuple[list[str], bool]:
    kept: list[str] = []
    used = 0
    for ref in ref_list:
        if len(kept) >= MAX_EVENT_REFS:
            return kept, True
        cost = len(encode(ref))
        if used + cost > MAX_EVENT_REFS_BYTES:
            return kept, True
        kept.append(ref)
        used += cost
    return kept, False


def forgotten_ids(store: Store, source: str) -> set[str]:
    """Return the set of explicitly forgotten record IDs from `memories/<source>.forgotten`."""
    try:
        raw = store.read(f"memories/{source}.forgotten", models.MAX_NOTE)
    except FileNotFoundError:
        return set()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise Error(f"memories/{source}.forgotten: file is not valid UTF-8") from None
    prefix = f"{source}:"
    out: set[str] = set()
    for ln in text.split("\n"):
        item = ln.strip()
        if not item or item.startswith("#"):
            continue
        out.add(item)
        if item.startswith(prefix) and len(item) > len(prefix):
            out.add(item.removeprefix(prefix))
    return out


def validate_ingest_args(
    source: str, *, mode: Mode = "upsert", schema_name: str = "", allow_removal: bool = False
) -> None:
    """Validate brain-independent `bf ingest` arguments before reading stdin/files or `bf.yaml`."""
    if not models.NAME_RE.fullmatch(source):
        raise InputError("source must start with a lowercase letter and use only lowercase letters, digits, or '-'")
    if source in RESERVED_MEMORY_SOURCES:
        raise InputError(f"source {source!r} is reserved; choose a sensor name")
    if mode not in {"upsert", "snapshot"}:
        raise InputError("mode must be upsert or snapshot")
    if allow_removal and mode != "snapshot":
        raise InputError("--allow-removal applies only to --mode snapshot")
    if schema_name:
        if not models.NAME_RE.fullmatch(schema_name):
            raise InputError("schema name must use lowercase letters, digits, or '-'")
        if schema_name in RESERVED_MEMORY_SOURCES:
            raise InputError(f"schema name {schema_name!r} is reserved")


def _prepare_and_validate_batch(
    raw_items: list[dict[str, Any]],
    source: str,
    brain_name: str,
    stamp: str,
    user_validator: Any,
    sibling_roots: Mapping[str, str] | None = None,
) -> tuple[list[dict[str, Any]], set[str]]:
    prepared: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for idx, item in enumerate(raw_items):
        rec = _prepare_record(item, source, idx, brain_name, sibling_roots)
        if (rec_id := str(rec["id"])) in seen_ids:
            raise Error(f"{source}: duplicate record id {rec_id!r} in input batch")
        seen_ids.add(rec_id)
        candidate = {**rec, "ingested_at": stamp}
        if core_errs := schemas.validate_core_record(candidate, f"{source}[{idx}]"):
            raise Error("; ".join(core_errs))
        if user_validator is not None and (
            user_errs := schemas.validate_instance(user_validator, candidate, f"{source}[{idx}]")
        ):
            raise Error("; ".join(user_errs))
        prepared.append(rec)
    return prepared, seen_ids


@dataclass(frozen=True, slots=True)
class _ExistingSource:
    pre_stat: tuple[int, int, int] | None
    rows: dict[str, tuple[bytes, dict[str, Any] | None]]
    clean_append: bool


def _load_existing_records(store: Store, target_file: str, seen_ids: set[str]) -> _ExistingSource:
    pre_stat: tuple[int, int, int] | None = None
    existing: dict[str, tuple[bytes, dict[str, Any] | None]] = {}
    clean_append = False
    with suppress(FileNotFoundError), store.open_for_reads(target_file) as (fd, st_pre):
        pre_stat = (st_pre.st_mtime_ns, st_pre.st_size, st_pre.st_ino)
        clean_append = st_pre.st_size > 0
        with closing(storage.iter_lines_fd(fd, target_file, models.MAX_FILE, closefd=False)) as raw_lines:
            for idx, (_, raw_ln) in enumerate(raw_lines, 1):
                stripped = raw_ln.strip()
                if raw_ln != stripped + b"\n":
                    clean_append = False
                if not stripped:
                    continue
                parsed = decode(stripped, f"{target_file}:{idx}", check_duplicates=False)
                if not isinstance(parsed, dict):
                    raise Error(f"{target_file}:{idx}: expected a JSON object")
                if isinstance(eid := parsed.get("id"), str) and eid:
                    if eid in existing:
                        clean_append = False
                    existing[eid] = (stripped, parsed if eid in seen_ids else None)
                else:
                    clean_append = False
    return _ExistingSource(pre_stat, existing, clean_append)


def _merge_records(
    prepared: list[dict[str, Any]],
    existing: dict[str, tuple[bytes, dict[str, Any] | None]],
    forgotten: set[str],
    source: str,
    stamp: str,
    *,
    snap_complete: bool,
    allow_removal: bool,
) -> _MergeStats:
    next_lines: dict[str, bytes] = {}
    changed_by_ref: dict[str, dict[str, Any]] = {}
    added_refs: list[str] = []
    updated_refs: list[str] = []
    unchanged = skipped_forgotten = 0
    for rec in prepared:
        rec_id = str(rec["id"])
        if rec_id in forgotten:
            skipped_forgotten += 1
            continue
        ref = f"{source}:{rec_id}"
        if (prev := existing.get(rec_id)) is not None:
            old_raw, old_rec = prev
            cmp_old = {k: v for k, v in (old_rec or {}).items() if k != "ingested_at"}
            if old_rec is not None and encode(cmp_old) == encode(rec):
                next_lines[rec_id] = old_raw
                unchanged += 1
                continue
        stamped = {**rec, "ingested_at": stamp}
        next_lines[rec_id] = encode(stamped).rstrip(b"\n")
        changed_by_ref[ref] = stamped
        (updated_refs if prev is not None else added_refs).append(ref)
    if not snap_complete:
        for eid, (old_raw, _) in existing.items():
            if eid not in forgotten and eid not in next_lines:
                next_lines[eid] = old_raw
    removed_ids = [eid for eid in existing if eid not in next_lines]
    unforgotten_existing = sum(1 for eid in existing if eid not in forgotten)
    unexpected_removed = sum(1 for eid in removed_ids if eid not in forgotten)
    surviving = len(next_lines)
    too_many = unexpected_removed > 0 and (
        surviving == 0 or (unforgotten_existing >= 10 and unexpected_removed * 2 > unforgotten_existing)
    )
    if snap_complete and unforgotten_existing and not allow_removal and too_many:
        raise Error(
            f"{source}: snapshot would remove {unexpected_removed} of {unforgotten_existing} records; pass --allow-removal"
        )
    return _MergeStats(next_lines, changed_by_ref, added_refs, updated_refs, removed_ids, unchanged, skipped_forgotten)


def _ordered_write_keys(mode: Mode, existing_keys: list[str], next_lines: dict[str, bytes]) -> list[str]:
    if mode != "upsert" or not existing_keys:
        return sorted(next_lines)
    kept = [k for k in existing_keys if k in next_lines]
    kept_set = set(kept)
    return [*kept, *sorted(k for k in next_lines if k not in kept_set)]


def _build_append_lines(
    source: str,
    new_recs: list[dict[str, Any]],
    start_offset: int,
    stamp: str,
) -> tuple[bytes, list[tuple[int, int, dict[str, Any]]], list[str]]:
    chunks: list[bytes] = []
    changed_rows: list[tuple[int, int, dict[str, Any]]] = []
    added_refs: list[str] = []
    pos = start_offset
    for rec in sorted(new_recs, key=lambda r: str(r["id"])):
        stamped = {**rec, "ingested_at": stamp}
        line_b = encode(stamped).rstrip(b"\n") + b"\n"
        line_len = len(line_b)
        chunks.append(line_b)
        changed_rows.append((pos, line_len, stamped))
        added_refs.append(f"{source}:{rec['id']}")
        pos += line_len
    if pos > models.MAX_FILE:
        raise Error(f"{memory_file(source)}: file exceeds {models.MAX_FILE} bytes")
    return b"".join(chunks), changed_rows, added_refs


def _index_append_probe(
    store: Store,
    brain_name: str,
    source: str,
    file_sig: tuple[int, int, int],
    want_fts_i: int,
    candidate_refs: list[str],
) -> int | None:
    con = index.open_readonly(store)
    if con is None:
        return None
    with closing(con):
        if index.read_meta(con, "brain") != brain_name:
            return None
        row = con.execute(
            "SELECT mtime_ns, size_bytes, ino, record_count, fts_indexed FROM sources WHERE source = ?",
            (source,),
        ).fetchone()
        if row is None or (int(row[0]), int(row[1]), int(row[2]), int(row[4])) != (*file_sig, want_fts_i):
            return None
        for i in range(0, len(candidate_refs), index.SQL_CHUNK_SIZE):
            chunk = candidate_refs[i : i + index.SQL_CHUNK_SIZE]
            ph = ", ".join("?" for _ in chunk)
            hit = con.execute(f"SELECT 1 FROM records WHERE source = ? AND ref IN ({ph}) LIMIT 1", (source, *chunk))  # noqa: S608
            if hit.fetchone() is not None:
                return None
        return int(row[3])


def _try_indexed_pure_append(
    store: Store,
    cfg: config.Config,
    source: str,
    target_file: str,
    prepared: list[dict[str, Any]],
    forgotten: set[str],
    stamp: str,
    *,
    incomplete: bool,
    incomplete_missed: int,
) -> tuple[bool, int, int, int, str, dict[str, Any]]:
    new_recs = [rec for rec in prepared if str(rec["id"]) not in forgotten]
    skipped_forgotten = len(prepared) - len(new_recs)
    if not new_recs:
        return False, 0, 0, 0, "", {}
    try:
        with store.open_for_reads(target_file) as (fd, st_info):
            if st_info.st_size <= 0 or storage.pread_exact(fd, 1, st_info.st_size - 1) != b"\n":
                return False, 0, 0, 0, "", {}
            file_sig = (st_info.st_mtime_ns, st_info.st_size, st_info.st_ino)
    except FileNotFoundError:
        return False, 0, 0, 0, "", {}
    index_fts = source not in cfg.search_exclude
    candidate_refs = [f"{source}:{rec['id']}" for rec in new_recs]
    prev_count = _index_append_probe(store, cfg.name, source, file_sig, int(index_fts), candidate_refs)
    if prev_count is None:
        return False, 0, 0, 0, "", {}
    append_bytes, changed_rows, added_refs = _build_append_lines(source, new_recs, file_sig[1], stamp)
    storage.append_regular(
        store, target_file, append_bytes, mode=0o600, dir_mode=0o700, label=target_file, durable=True
    )
    surviving = prev_count + len(new_recs)
    index_warning = ""
    try:
        index_sync.sync_source_delta(
            store,
            cfg.name,
            source,
            target_file,
            pre_stat=file_sig,
            changed_rows=changed_rows,
            row_offsets={},
            removed_refs=[],
            total_count=surviving,
            index_fts=index_fts,
            append_only=True,
            excluded_sources=cfg.search_exclude,
            locked=False,
        )
    except (Error, OSError) as err:
        index_warning = safe_error(err)
    added_out, added_trunc = _bound_refs(sorted(added_refs))
    event_data = {
        "records": surviving,
        "added": len(added_refs),
        "updated": 0,
        "removed": 0,
        "incomplete": incomplete,
        **({"incomplete_missed": incomplete_missed} if incomplete_missed > 0 else {}),
        **({"added_refs": added_out} if added_out else {}),
        **({"refs_truncated": True} if added_trunc else {}),
    }
    return True, surviving, len(added_refs), skipped_forgotten, index_warning, event_data


def _write_source_file(
    store: Store,
    source: str,
    target_file: str,
    mode: Mode,
    existing_src: _ExistingSource,
    stats: _MergeStats,
) -> tuple[dict[str, tuple[int, int]], tuple[int, int, int] | None, bool]:
    row_offsets: dict[str, tuple[int, int]] = {}
    surviving = len(stats.next_lines)
    if surviving == 0:
        with suppress(FileNotFoundError):
            store.delete(target_file)
        return row_offsets, existing_src.pre_stat, False

    pre_stat = existing_src.pre_stat
    chunks: list[bytes] = []
    added_chunks: list[bytes] = []
    pos = 0
    existing_pos = 0
    for key in _ordered_write_keys(mode, list(existing_src.rows), stats.next_lines):
        line_b = stats.next_lines[key]
        line_len = len(line_b) + 1
        row_offsets[f"{source}:{key}"] = (pos, line_len)
        chunks.append(line_b)
        chunks.append(b"\n")
        if key not in existing_src.rows:
            added_chunks.append(line_b)
            added_chunks.append(b"\n")
        pos += line_len
        if key in existing_src.rows:
            existing_pos = pos
    if pos > models.MAX_FILE:
        raise Error(f"{target_file}: file exceeds {models.MAX_FILE} bytes")
    append_only = (
        mode == "upsert"
        and pre_stat is not None
        and existing_src.clean_append
        and not stats.updated_refs
        and not stats.removed_ids
        and bool(stats.added_refs)
        and existing_pos == pre_stat[1]
    )
    if append_only:
        storage.append_regular(
            store, target_file, b"".join(added_chunks), mode=0o600, dir_mode=0o700, label=target_file, durable=True
        )
    else:
        store.write(target_file, b"".join(chunks), mode=0o600, dir_mode=0o700)
    return row_offsets, pre_stat, append_only


def _write_and_sync_source(
    store: Store,
    cfg: config.Config,
    source: str,
    target_file: str,
    mode: Mode,
    existing_src: _ExistingSource,
    stats: _MergeStats,
    *,
    incomplete: bool,
    incomplete_missed: int = 0,
) -> tuple[str, dict[str, Any]]:
    row_offsets, sync_pre_stat, append_only = _write_source_file(store, source, target_file, mode, existing_src, stats)
    surviving = len(stats.next_lines)
    changed_rows = [(*row_offsets[ref], rec_obj) for ref, rec_obj in stats.changed_by_ref.items()]
    index_warning = ""
    try:
        index_sync.sync_source_delta(
            store,
            cfg.name,
            source,
            target_file,
            pre_stat=sync_pre_stat,
            changed_rows=changed_rows,
            row_offsets=row_offsets,
            removed_refs=[f"{source}:{eid}" for eid in stats.removed_ids],
            total_count=surviving,
            index_fts=(source not in cfg.search_exclude),
            append_only=append_only,
            excluded_sources=cfg.search_exclude,
            locked=False,
        )
    except (Error, OSError) as err:
        index_warning = safe_error(err)
    added_out, added_trunc = _bound_refs(sorted(stats.added_refs))
    updated_out, updated_trunc = _bound_refs(sorted(stats.updated_refs))
    event_data = {
        "records": surviving,
        "added": len(stats.added_refs),
        "updated": len(stats.updated_refs),
        "removed": len(stats.removed_ids),
        "incomplete": incomplete,
        **({"incomplete_missed": incomplete_missed} if incomplete_missed > 0 else {}),
        **({"added_refs": added_out} if added_out else {}),
        **({"updated_refs": updated_out} if updated_out else {}),
        **({"refs_truncated": True} if (added_trunc or updated_trunc) else {}),
    }
    return index_warning, event_data


def ingest(
    store: Store,
    source: str,
    data: bytes,
    *,
    mode: Mode = "upsert",
    schema_name: str = "",
    allow_removal: bool = False,
    dry_run: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Validate against core record schema + optional `schemas/<schema>.json`, write canonical JSONL, best-effort sync FTS5, and emit `records.ingested`."""
    validate_ingest_args(source, mode=mode, schema_name=schema_name, allow_removal=allow_removal)
    cfg = config.load(store)

    configured_schema = cfg.source_schemas.get(source, "")
    eff_schema = schema_name or configured_schema or source
    user_validator = schemas.load_validator(store, f"schemas/{eff_schema}.json")
    if (schema_name or source in cfg.explicit_source_schemas) and user_validator is None:
        raise Error(f"schemas/{eff_schema}.json: explicitly requested schema not found")

    raw_items, incomplete, incomplete_missed = parse_batch(data)
    stamp = now_utc(now)
    sib_roots = config.sibling_rel_roots(store.root, cfg.brains)
    prepared, seen_ids = _prepare_and_validate_batch(raw_items, source, cfg.name, stamp, user_validator, sib_roots)

    target_file = memory_file(source)
    index_warning = ""
    with nullcontext() if dry_run else source_lock(store, source):
        forgotten = forgotten_ids(store, source)
        if mode == "upsert" and not dry_run and prepared:
            fast_ok, fast_total, fast_added, fast_forg, fast_warn, fast_ev = _try_indexed_pure_append(
                store,
                cfg,
                source,
                target_file,
                prepared,
                forgotten,
                stamp,
                incomplete=incomplete,
                incomplete_missed=incomplete_missed,
            )
            if fast_ok:
                events.append_event(store, "records.ingested", source, fast_ev, now=now)
                out_fast: dict[str, Any] = {
                    "ok": True,
                    "brain": cfg.name,
                    "source": source,
                    "mode": mode,
                    "records": fast_total,
                    "added": fast_added,
                    "updated": 0,
                    "unchanged": 0,
                    "removed": 0,
                    "forgotten": fast_forg,
                    "incomplete": incomplete,
                    **({"incomplete_missed": incomplete_missed} if incomplete_missed > 0 else {}),
                    "dry_run": False,
                }
                if fast_warn:
                    out_fast["index_warning"] = fast_warn
                return out_fast
        existing_src = _load_existing_records(store, target_file, seen_ids)
        stats = _merge_records(
            prepared,
            existing_src.rows,
            forgotten,
            source,
            stamp,
            snap_complete=(mode == "snapshot" and not incomplete),
            allow_removal=allow_removal,
        )
        if not dry_run and (stats.added_refs or stats.updated_refs or stats.removed_ids):
            index_warning, emitted_event_data = _write_and_sync_source(
                store,
                cfg,
                source,
                target_file,
                mode,
                existing_src,
                stats,
                incomplete=incomplete,
                incomplete_missed=incomplete_missed,
            )
            events.append_event(store, "records.ingested", source, emitted_event_data, now=now)

    out_doc: dict[str, Any] = {
        "ok": True,
        "brain": cfg.name,
        "source": source,
        "mode": mode,
        "records": len(stats.next_lines),
        "added": len(stats.added_refs),
        "updated": len(stats.updated_refs),
        "unchanged": stats.unchanged,
        "removed": len(stats.removed_ids),
        "forgotten": stats.skipped_forgotten,
        "incomplete": incomplete,
        **({"incomplete_missed": incomplete_missed} if incomplete_missed > 0 else {}),
        "dry_run": dry_run,
    }
    if not dry_run and index_warning:
        out_doc["index_warning"] = index_warning
    return out_doc
