"""Unified JSONL record storage (`memories/<source>.jsonl`, `memories/_notes.jsonl`), validation, and ingestion."""

from __future__ import annotations

from collections.abc import Generator, Iterable
from contextlib import closing, nullcontext, suppress
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from bf import events, index, models, schemas
from bf.models import Error, InputError, decode, encode, failure, now_utc, printable, redact_secrets
from bf.records_parse import parse_batch as parse_batch
from bf.records_parse import prepare_record
from bf.storage import Store, memory_file, source_lock, valid_memory_sources

__all__ = ["Mode", "forgotten_ids", "ingest", "iter_jsonl", "memory_file", "valid_memory_sources"]
Mode = Literal["upsert", "snapshot"]
MAX_EVENT_REFS = 64
MAX_EVENT_REFS_BYTES = 32_768


@dataclass
class _MergeStats:
    next_lines: dict[str, bytes]
    changed_by_ref: dict[str, dict[str, Any]]
    added_refs: list[str]
    updated_refs: list[str]
    removed_ids: list[str]
    added: int
    updated: int
    unchanged: int
    skipped_forgotten: int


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


def iter_jsonl(store: Store, path: str, *, check_duplicates: bool = False) -> Generator[tuple[bytes, dict[str, Any]]]:
    """Stream `(raw_line_bytes, parsed_dict)` for each non-empty line in JSONL file `path`."""
    with closing(store.iter_lines(path, models.MAX_FILE)) as lines:
        for idx, raw_line in enumerate(lines, 1):
            if not (stripped := raw_line.strip()):
                continue
            parsed = decode(stripped, f"{path}:{idx}", check_duplicates=check_duplicates)
            if not isinstance(parsed, dict):
                raise Error(f"{path}:{idx}: expected a JSON object")
            yield stripped, parsed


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
    for ln in text.splitlines():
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
    if source in models.RESERVED_SOURCES:
        raise InputError(f"source {source!r} is reserved; choose a sensor name")
    if mode not in {"upsert", "snapshot"}:
        raise InputError("mode must be upsert or snapshot")
    if allow_removal and mode != "snapshot":
        raise InputError("--allow-removal applies only to --mode snapshot")
    if schema_name:
        if not models.NAME_RE.fullmatch(schema_name):
            raise InputError("schema name must use lowercase letters, digits, or '-'")
        if schema_name in models.RESERVED_SOURCES:
            raise InputError(f"schema name {schema_name!r} is reserved")


def _prepare_and_validate_batch(
    raw_items: list[dict[str, Any]],
    source: str,
    brain_name: str,
    note_dirs: Iterable[str],
    stamp: str,
    user_validator: Any,
) -> tuple[list[dict[str, Any]], set[str]]:
    prepared: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for idx, item in enumerate(raw_items):
        rec = prepare_record(item, source, idx, brain_name, note_dirs)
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


def _load_existing_records(
    store: Store, target_file: str, seen_ids: set[str]
) -> tuple[tuple[int, int, int] | None, dict[str, tuple[bytes, dict[str, Any] | None]]]:
    pre_stat: tuple[int, int, int] | None = None
    existing: dict[str, tuple[bytes, dict[str, Any] | None]] = {}
    with suppress(FileNotFoundError):
        st_pre = store.stat(target_file)
        pre_stat = (st_pre.st_mtime_ns, st_pre.st_size, st_pre.st_ino)
        with closing(iter_jsonl(store, target_file, check_duplicates=False)) as existing_rows:
            for raw_ln, parsed in existing_rows:
                if isinstance(eid := parsed.get("id"), str) and eid:
                    existing[eid] = (raw_ln, parsed if eid in seen_ids else None)
    return pre_stat, existing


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
    added = updated = unchanged = skipped_forgotten = 0
    for rec in prepared:
        rec_id = str(rec["id"])
        if rec_id in forgotten:
            skipped_forgotten += 1
            continue
        stamped = {**rec, "ingested_at": stamp}
        ref = f"{source}:{rec_id}"
        if rec_id not in existing:
            next_lines[rec_id] = encode(stamped).rstrip(b"\n")
            changed_by_ref[ref] = stamped
            added_refs.append(ref)
            added += 1
            continue
        old_raw, old_rec = existing[rec_id]
        cmp_old = {k: v for k, v in (old_rec or {}).items() if k != "ingested_at"}
        if old_rec is not None and encode(cmp_old) == encode(rec):
            next_lines[rec_id] = old_raw
            unchanged += 1
        else:
            next_lines[rec_id] = encode(stamped).rstrip(b"\n")
            changed_by_ref[ref] = stamped
            updated_refs.append(ref)
            updated += 1
    if not snap_complete:
        for eid, (old_raw, _) in existing.items():
            if eid not in forgotten and eid not in next_lines:
                next_lines[eid] = old_raw
    removed_ids = [eid for eid in existing if eid not in next_lines]
    existing_n, surviving, removed = len(existing), len(next_lines), len(removed_ids)
    too_many = surviving == 0 or (existing_n >= 10 and removed * 2 > existing_n)
    if snap_complete and existing and not allow_removal and too_many:
        raise Error(f"{source}: snapshot would remove {removed} of {existing_n} records; pass --allow-removal")
    return _MergeStats(
        next_lines, changed_by_ref, added_refs, updated_refs, removed_ids, added, updated, unchanged, skipped_forgotten
    )


def _write_and_sync_source(
    store: Store,
    brain_name: str,
    reserved: frozenset[str],
    source: str,
    target_file: str,
    pre_stat: tuple[int, int, int] | None,
    stats: _MergeStats,
    *,
    incomplete: bool,
    incomplete_missed: int = 0,
) -> tuple[str, dict[str, Any]]:
    row_offsets: dict[str, tuple[int, int]] = {}
    surviving = len(stats.next_lines)
    if surviving > 0:
        chunks: list[bytes] = []
        pos = 0
        for key in sorted(stats.next_lines):
            line_b = stats.next_lines[key]
            line_len = len(line_b) + 1
            row_offsets[f"{source}:{key}"] = (pos, line_len)
            chunks.append(line_b)
            chunks.append(b"\n")
            pos += line_len
        if pos > models.MAX_FILE:
            raise Error(f"{target_file}: file exceeds {models.MAX_FILE} bytes")
        store.write(target_file, b"".join(chunks), mode=0o600, dir_mode=0o700)
    else:
        with suppress(FileNotFoundError):
            store.delete(target_file)

    changed_rows = [
        (row_offsets[ref][0], row_offsets[ref][1], rec_obj)
        for ref, rec_obj in stats.changed_by_ref.items()
        if ref in row_offsets
    ]
    index_warning = ""
    try:
        index.sync_source_delta(
            store,
            brain_name,
            source,
            target_file,
            pre_stat=pre_stat,
            changed_rows=changed_rows,
            row_offsets=row_offsets,
            removed_refs=[f"{source}:{eid}" for eid in stats.removed_ids],
            total_count=surviving,
            reserved=reserved,
            locked=False,
        )
    except (Error, OSError) as err:
        index_warning = redact_secrets(printable(failure(err)))
    added_out, added_trunc = _bound_refs(sorted(stats.added_refs))
    updated_out, updated_trunc = _bound_refs(sorted(stats.updated_refs))
    event_data = {
        "records": surviving,
        "added": stats.added,
        "updated": stats.updated,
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
    from bf import config

    validate_ingest_args(source, mode=mode, schema_name=schema_name, allow_removal=allow_removal)
    cfg = config.load(store)
    if source in cfg.reserved_sources:
        raise InputError(f"source {source!r} is reserved; choose a sensor name")

    configured_schema = cfg.source_schemas.get(source, "")
    eff_schema = schema_name or configured_schema or source
    user_validator = schemas.load_validator(store, f"schemas/{eff_schema}.json")
    if (schema_name or source in cfg.explicit_source_schemas) and user_validator is None:
        raise Error(f"schemas/{eff_schema}.json: explicitly requested schema not found")

    raw_items, incomplete, incomplete_missed = parse_batch(data)
    stamp = now_utc(now)
    prepared, seen_ids = _prepare_and_validate_batch(raw_items, source, cfg.name, cfg.notes, stamp, user_validator)

    target_file = memory_file(source)
    emitted_event_data: dict[str, Any] | None = None
    index_warning = ""
    with nullcontext() if dry_run else source_lock(store, source):
        forgotten = forgotten_ids(store, source)
        pre_stat, existing = _load_existing_records(store, target_file, seen_ids)
        stats = _merge_records(
            prepared,
            existing,
            forgotten,
            source,
            stamp,
            snap_complete=(mode == "snapshot" and not incomplete),
            allow_removal=allow_removal,
        )
        if not dry_run and (stats.added or stats.updated or stats.removed_ids):
            index_warning, emitted_event_data = _write_and_sync_source(
                store,
                cfg.name,
                cfg.reserved_sources,
                source,
                target_file,
                pre_stat,
                stats,
                incomplete=incomplete,
                incomplete_missed=incomplete_missed,
            )

    if emitted_event_data is not None:
        events.append_event(store, "records.ingested", source, emitted_event_data, now=now)

    out_doc: dict[str, Any] = {
        "ok": True,
        "brain": cfg.name,
        "source": source,
        "mode": mode,
        "records": len(stats.next_lines),
        "added": stats.added,
        "updated": stats.updated,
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
