"""Strictly read-only freshness review (`bf review`): staleness, newer linked evidence, and open tasks."""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping, Sequence
from contextlib import closing
from datetime import UTC, datetime, timedelta
from typing import Any

from bf import config, engine, index, index_db, models, records
from bf import refs as bf_refs
from bf.models import NOTES_FILE, Error, InputError, now_utc
from bf.storage import Store

_TERMINAL_STATUSES = frozenset(("deprecated", "done", "archived", "cancelled"))


def _review_alias_ids(entry: Mapping[str, Any], brain_name: str) -> list[str]:
    """Return non-identity entity/alias identifiers eligible for incoming `newer_evidence` checks."""
    if entry.get("review_aliases") is False:
        return []
    aliases = entry["aliases"] if isinstance(entry.get("aliases"), list) else ()
    out: list[str] = []
    for raw_id in (entry.get("entity"), *aliases):
        if isinstance(raw_id, str) and raw_id:
            norm_id = bf_refs.strip_local_uri(raw_id, brain_name)
            if norm_id and not bf_refs.is_identity_alias(norm_id):
                out.append(norm_id)
    return out


def _is_related_link(lk: Mapping[str, Any]) -> bool:
    meta = lk.get("meta")
    return isinstance(meta, Mapping) and str(meta.get("rel") or "") == "related-to"


def _is_future_ts(raw: str, today_iso: str, now_key: str) -> bool:
    if not raw:
        return False
    return raw > today_iso if len(raw) == 10 else models.ts_key(raw) > now_key


def _effective_record_time(obj: Mapping[str, Any], today_iso: str, now_key: str) -> str:
    """Return comparison timestamp, falling back to `ingested_at` when `updated`/`created` is in the future."""
    raw = str(obj.get("updated") or obj.get("created") or "")
    if not raw:
        return ""
    if not _is_future_ts(raw, today_iso, now_key):
        return models.ts_key(raw)
    ing = str(obj.get("ingested_at") or "")
    return models.ts_key(ing) if (ing and not _is_future_ts(ing, today_iso, now_key)) else ""


def _record_indexed_ts(
    r_ref: str,
    r_src: str,
    r_ts: object,
    r_off: int,
    r_len: int,
    now_key: str,
    idx_rec_time: dict[str, str],
    future_rows: dict[str, tuple[str, str, str, int, int]],
) -> None:
    if not (ts := str(r_ts or "")):
        return
    if ts > now_key:
        future_rows.setdefault(r_ref, (r_ref, r_src, "memory", r_off, r_len))
    else:
        idx_rec_time[r_ref] = max(idx_rec_time.get(r_ref, ""), ts)


def _load_note_review_data(
    store: Store, brain_name: str, problems: list[str]
) -> tuple[list[dict[str, Any]], dict[str, str], dict[str, set[str]]]:
    note_entries: list[dict[str, Any]] = []
    note_time: dict[str, str] = {}
    incoming: dict[str, set[str]] = {}
    if not store.exists(NOTES_FILE):
        return note_entries, note_time, incoming
    try:
        with closing(records.iter_jsonl(store, NOTES_FILE, check_duplicates=False)) as note_rows:
            for _, obj in note_rows:
                if obj.get("kind") != "note" or not isinstance(obj.get("ref"), str):
                    continue
                ref_val = str(obj["ref"])
                note_entries.append(obj)
                if upd := str(obj.get("updated") or obj.get("created") or ""):
                    note_time[ref_val] = models.ts_key(upd)
                for lk in obj.get("links") or ():
                    if isinstance(lk, dict) and isinstance(lk.get("to"), str) and not _is_related_link(lk):
                        tgt = bf_refs.strip_local_uri(str(lk["to"]), brain_name)
                        if tgt and tgt != ref_val:
                            incoming.setdefault(tgt, set()).add(ref_val)
    except Error as err:
        problems.append(str(err))
    return note_entries, note_time, incoming


def _collect_wanted_targets(
    note_entries: Sequence[dict[str, Any]],
    note_time: Mapping[str, str],
    brain_name: str,
    *,
    link_kind: str = "record",
) -> tuple[set[str], set[str]]:
    wanted_refs: set[str] = set()
    wanted_incoming: set[str] = set()
    for entry in note_entries:
        if str(entry.get("status") or "stable") in _TERMINAL_STATUSES:
            continue
        n_ref = str(entry["ref"])
        if n_ref not in note_time:
            continue
        wanted_incoming.add(n_ref)
        for lk in entry.get("links") or ():
            if (
                isinstance(lk, dict)
                and lk.get("kind") == link_kind
                and isinstance(lk.get("to"), str)
                and not _is_related_link(lk)
            ):
                tgt = bf_refs.strip_local_uri(str(lk["to"]), brain_name)
                if tgt and tgt != n_ref:
                    wanted_refs.add(tgt)
        for norm_id in _review_alias_ids(entry, brain_name):
            wanted_incoming.update(bf_refs.alias_variants(norm_id))
    return wanted_refs, wanted_incoming


def _query_indexed_refs(
    con: sqlite3.Connection,
    fresh_set: set[str],
    wanted_refs: set[str],
    now_key: str,
    idx_rec_time: dict[str, str],
    future_rows: dict[str, tuple[str, str, str, int, int]],
) -> None:
    sql_ref = "SELECT ref, source, sort_ts, file_offset, byte_len FROM records WHERE kind = 'memory' AND ref IN "
    for r_ref, r_src, r_ts, r_off, r_len in index_db.iter_sql_chunks(con, sql_ref, sorted(wanted_refs)):
        if str(r_src) in fresh_set:
            _record_indexed_ts(str(r_ref), str(r_src), r_ts, int(r_off), int(r_len), now_key, idx_rec_time, future_rows)


def _query_indexed_incoming(
    con: sqlite3.Connection,
    fresh_set: set[str],
    excluded_sources: frozenset[str],
    wanted_incoming: set[str],
    now_key: str,
    idx_rec_time: dict[str, str],
    idx_incoming: dict[str, set[str]],
    future_rows: dict[str, tuple[str, str, str, int, int]],
) -> None:
    sql_inc = (
        "SELECT l.src_ref, r.source, l.to_ref, r.sort_ts, r.file_offset, r.byte_len "
        "FROM links l JOIN records r ON r.ref = l.src_ref "
        "WHERE r.kind = 'memory' AND l.rel <> 'related-to' AND l.to_ref IN "
    )
    for src_ref, r_src, to_ref, r_ts, r_off, r_len in index_db.iter_sql_chunks(con, sql_inc, sorted(wanted_incoming)):
        src_s = str(r_src)
        if src_s in fresh_set and src_s not in excluded_sources:
            idx_incoming.setdefault(str(to_ref), set()).add(str(src_ref))
            _record_indexed_ts(str(src_ref), src_s, r_ts, int(r_off), int(r_len), now_key, idx_rec_time, future_rows)


def _load_indexed_memory_times(
    store: Store,
    con: sqlite3.Connection,
    fresh_set: set[str],
    excluded_sources: frozenset[str],
    wanted_refs: set[str],
    wanted_incoming: set[str],
    today_iso: str,
    now_key: str,
    rec_time: dict[str, str],
    incoming: dict[str, set[str]],
) -> None:
    if not fresh_set:
        return
    idx_rec_time: dict[str, str] = {}
    idx_incoming: dict[str, set[str]] = {}
    future_rows: dict[str, tuple[str, str, str, int, int]] = {}
    if wanted_refs:
        _query_indexed_refs(con, fresh_set, wanted_refs, now_key, idx_rec_time, future_rows)
    if wanted_incoming:
        _query_indexed_incoming(
            con, fresh_set, excluded_sources, wanted_incoming, now_key, idx_rec_time, idx_incoming, future_rows
        )
    if future_rows:
        for r_ref, obj in index.hydrate_rows(con, store, list(future_rows.values())).items():
            if eff := _effective_record_time(obj, today_iso, now_key):
                idx_rec_time[r_ref] = max(idx_rec_time.get(r_ref, ""), eff)
    for rk, rt in idx_rec_time.items():
        rec_time[rk] = max(rec_time.get(rk, ""), rt)
    for ik, ivs in idx_incoming.items():
        incoming.setdefault(ik, set()).update(ivs)


def _process_memory_review_obj(
    obj: dict[str, Any],
    src: str,
    brain_name: str,
    wanted_refs: set[str],
    wanted_incoming: set[str],
    today_iso: str,
    now_key: str,
    rec_time: dict[str, str],
    incoming: dict[str, set[str]],
) -> None:
    rec_id = str(obj.get("id") or "")
    ref_val = str(obj.get("ref") or (f"{src}:{rec_id}" if rec_id else ""))
    if not ref_val:
        return
    matched_incoming = False
    if isinstance(lks := obj.get("links"), list) and wanted_incoming:
        for lk in lks:
            if (
                isinstance(lk, dict)
                and isinstance(lk.get("to"), str)
                and not _is_related_link(lk)
                and (tgt := bf_refs.strip_local_uri(str(lk["to"]), brain_name)) in wanted_incoming
            ):
                incoming.setdefault(tgt, set()).add(ref_val)
                matched_incoming = True
    if (matched_incoming or ref_val in wanted_refs) and (eff := _effective_record_time(obj, today_iso, now_key)):
        rec_time[ref_val] = max(rec_time.get(ref_val, ""), eff)


def _scan_one_memory_source(
    store: Store,
    src: str,
    brain_name: str,
    wanted_refs: set[str],
    wanted_incoming: set[str],
    today_iso: str,
    now_key: str,
    rec_time: dict[str, str],
    incoming: dict[str, set[str]],
    problems: list[str],
    scanned_records: int,
) -> int:
    mem_path = records.memory_file(src)
    try:
        with closing(store.iter_lines(mem_path, models.MAX_FILE)) as lines:
            for idx_ln, raw_ln in enumerate(lines, 1):
                if not (stripped := raw_ln.strip()):
                    continue
                if (scanned_records := scanned_records + 1) > models.MAX_TOTAL_FILES:
                    raise Error(f"memories exceeds the {models.MAX_TOTAL_FILES:,}-record total scan limit")
                try:
                    obj = models.decode(stripped, f"{mem_path}:{idx_ln}", check_duplicates=False)
                except Error as err:
                    problems.append(str(err))
                    continue
                if isinstance(obj, dict):
                    _process_memory_review_obj(
                        obj, src, brain_name, wanted_refs, wanted_incoming, today_iso, now_key, rec_time, incoming
                    )
    except (Error, OSError) as err:
        if isinstance(err, Error) and "total scan limit" in str(err):
            raise
        problems.append(str(err) if isinstance(err, Error) else f"{mem_path}: unreadable file")
    return scanned_records


def _is_note_due(sa: object, upd: str, instant: datetime, now_iso: str) -> bool:
    if not isinstance(sa, str) or not sa:
        return False
    is_dur = bool(models.DURATION_RE.fullmatch(sa))
    ref_date = upd if is_dur else sa
    if not ref_date:
        return True
    try:
        dt = datetime.fromisoformat(f"{ref_date}T00:00:00Z" if len(ref_date) == 10 else ref_date).astimezone(UTC)
        return instant >= (dt + timedelta(seconds=models.parse_duration(sa)) if is_dur else dt)
    except (Error, OverflowError, ValueError):
        return now_iso >= sa


def _find_newer_evidence(
    entry: dict[str, Any],
    ref: str,
    brain_name: str,
    note_time: dict[str, str],
    rec_time: dict[str, str],
    incoming: dict[str, set[str]],
) -> list[str]:
    if ref not in note_time:
        return []
    outs = {
        bf_refs.strip_local_uri(str(lk["to"]), brain_name)
        for lk in (entry.get("links") or ())
        if isinstance(lk, dict)
        and lk.get("kind") in {"note", "record"}
        and lk.get("to") != ref
        and not _is_related_link(lk)
    }
    linked = outs | incoming.get(ref, set())
    for norm_id in _review_alias_ids(entry, brain_name):
        linked.update(*(incoming.get(k, ()) for k in bf_refs.alias_variants(norm_id)))
    linked.discard(ref)
    return [t for t in sorted(linked) if (rec_time.get(t) or note_time.get(t) or "") > note_time[ref]]


def _evaluate_note(
    entry: dict[str, Any],
    brain_name: str,
    instant: datetime,
    today_iso: str,
    now_iso: str,
    note_time: dict[str, str],
    rec_time: dict[str, str],
    incoming: dict[str, set[str]],
) -> tuple[int, dict[str, Any] | None]:
    ref, status = str(entry["ref"]), str(entry.get("status") or "stable")
    if status in _TERMINAL_STATUSES:
        return 0, None
    open_tasks = sum(1 for t in (entry.get("tasks") or ()) if isinstance(t, dict) and not t.get("done"))
    reasons: list[str] = []
    upd = str(entry.get("updated") or entry.get("created") or "")
    if _is_future_ts(upd, today_iso, models.ts_key(now_iso)):
        reasons.append("future_updated")
    if _is_note_due(entry.get("stale_after"), upd, instant, now_iso):
        reasons.append("due")
    newer = _find_newer_evidence(entry, ref, brain_name, note_time, rec_time, incoming)
    if newer:
        reasons.append("newer_evidence")
    if not reasons:
        return open_tasks, None
    newer_d: dict[str, Any] = (
        {"newer": newer[:5], **({"newer_count": len(newer), "newer_truncated": True} if len(newer) > 5 else {})}
        if newer
        else {}
    )
    return open_tasks, {"ref": ref, "title": str(entry.get("title") or ""), "reasons": reasons, **newer_d}


def validate_review_refs(raw_refs: Sequence[str]) -> list[str]:
    """Validate brain-independent `bf review --ref` arguments and return stripped, control-free refs."""
    out: list[str] = []
    for raw in raw_refs:
        if not (val := raw.strip()):
            raise InputError("--ref must be nonempty")
        val = models.as_input(models.clean, val, "--ref")
        if val.startswith("#"):
            raise InputError("--ref cannot be a bare #anchor fragment; pass a note path or local bf:/// URI")
        out.append(val)
    return out


def _parse_review_ref(cfg: config.Config, raw: str) -> tuple[str, tuple[str, ...]]:
    parsed = models.as_input(bf_refs.parse_link, "--ref", raw, cfg.name, note_dirs=cfg.notes, relative_base=False)
    to = str(parsed["to"])
    if parsed["kind"] != "note" or not bf_refs.is_allowed_note_path(to, cfg.notes):
        raise InputError(f"--ref {raw!r}: must target a configured note directory")
    if parsed["anchor"]:
        raise InputError(f"--ref {raw!r}: does not accept #anchor fragments; pass the note path")
    if to.endswith(".md"):
        return to, (to,)
    cands = tuple(c for c in (to, f"{to}.md", f"{to}/index.md") if bf_refs.is_allowed_note_path(c, cfg.notes))
    return to, cands


def _resolve_target_entries(
    parsed_targets: Sequence[tuple[str, tuple[str, ...]]], by_ref: Mapping[str, dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[str]]:
    entries: list[dict[str, Any]] = []
    resolved: list[str] = []
    seen: set[str] = set()
    for req_to, cands in parsed_targets:
        matched = next((c for c in cands if c in by_ref), "")
        if not matched:
            raise Error(f"note {req_to} not found in compiled notes (run bf build if newly created)")
        if matched not in seen:
            seen.add(matched)
            resolved.append(matched)
            entries.append(by_ref[matched])
    return entries, resolved


def _query_indexed_note_evidence(
    con: sqlite3.Connection,
    target_entries: Sequence[dict[str, Any]],
    note_time: dict[str, str],
    incoming: dict[str, set[str]],
    brain_name: str,
) -> None:
    wanted_notes, wanted_incoming = _collect_wanted_targets(target_entries, note_time, brain_name, link_kind="note")
    sql_out = "SELECT ref, sort_ts FROM records WHERE kind = 'note' AND ref IN "
    for r_ref, r_ts in index_db.iter_sql_chunks(con, sql_out, sorted(wanted_notes - set(note_time))):
        if ts := str(r_ts or ""):
            note_time[str(r_ref)] = ts
    sql_inc = (
        "SELECT l.src_ref, l.to_ref, r.sort_ts "
        "FROM links l JOIN records r ON r.ref = l.src_ref "
        "WHERE r.kind = 'note' AND l.rel <> 'related-to' AND l.to_ref IN "
    )
    for src_ref, to_ref, r_ts in index_db.iter_sql_chunks(con, sql_inc, sorted(wanted_incoming)):
        src_s, to_s = str(src_ref), str(to_ref)
        if src_s != to_s:
            incoming.setdefault(to_s, set()).add(src_s)
            if ts := str(r_ts or ""):
                note_time[src_s] = ts


def _load_targeted_notes_indexed(
    store: Store,
    cfg: config.Config,
    parsed_targets: Sequence[tuple[str, tuple[str, ...]]],
) -> tuple[list[dict[str, Any]], list[str], dict[str, str], dict[str, set[str]]] | None:
    con = index.open_readonly(store)
    if con is None:
        return None
    try:
        brain_row = con.execute("SELECT value FROM meta WHERE key = 'brain'").fetchone()
        if (
            brain_row is None
            or str(brain_row[0]) != cfg.name
            or not index.is_source_fresh(con, store, "_notes", NOTES_FILE)
        ):
            return None
        all_cands = list(dict.fromkeys(c for _, cs in parsed_targets for c in cs))
        sql = "SELECT ref, source, kind, file_offset, byte_len FROM records WHERE kind = 'note' AND ref IN "
        rows = [
            (str(r[0]), str(r[1]), str(r[2]), int(r[3]), int(r[4]))
            for r in index_db.iter_sql_chunks(con, sql, all_cands)
        ]
        hydrated = index.hydrate_rows(con, store, rows) if rows else {}
        target_entries, resolved = _resolve_target_entries(parsed_targets, hydrated)
        note_time: dict[str, str] = {}
        for entry in target_entries:
            if upd := str(entry.get("updated") or entry.get("created") or ""):
                note_time[str(entry["ref"])] = models.ts_key(upd)
        incoming: dict[str, set[str]] = {}
        _query_indexed_note_evidence(con, target_entries, note_time, incoming, cfg.name)
        return target_entries, resolved, note_time, incoming
    except (sqlite3.Error, index.IndexStaleError):
        return None
    finally:
        con.close()


def _load_review_scope(
    store: Store, cfg: config.Config, clean_refs: Sequence[str], problems: list[str]
) -> tuple[list[dict[str, Any]], list[str], dict[str, str], dict[str, set[str]], bool]:
    if not clean_refs:
        entries, note_time, incoming = _load_note_review_data(store, cfg.name, problems)
        return entries, [], note_time, incoming, False
    parsed_targets = [_parse_review_ref(cfg, r) for r in clean_refs]
    if indexed := _load_targeted_notes_indexed(store, cfg, parsed_targets):
        entries, resolved, note_time, incoming = indexed
        return entries, resolved, note_time, incoming, False
    all_entries, note_time, incoming = _load_note_review_data(store, cfg.name, problems)
    by_ref = {str(e["ref"]): e for e in all_entries}
    entries, resolved = _resolve_target_entries(parsed_targets, by_ref)
    return entries, resolved, note_time, incoming, True


def review(
    store: Store,
    *,
    now: datetime | None = None,
    limit: int = 20,
    all_items: bool = False,
    refs: Sequence[str] = (),
) -> dict[str, Any]:
    """Read-only staleness (`newer_evidence`, `due`, `future_updated`) and open task summary (indexed with JSONL fallback)."""
    if not all_items and (limit < 1 or limit > 5000):
        raise InputError("limit must be between 1 and 5000")
    clean_refs = validate_review_refs(refs)
    cfg = config.load(store)
    instant = datetime.now(UTC) if now is None else now.astimezone(UTC)
    today_iso, now_iso = instant.date().isoformat(), now_utc(instant)
    now_key = models.ts_key(now_iso)
    problems: list[str] = []

    note_entries, resolved_refs, note_time, incoming, notes_stale = _load_review_scope(store, cfg, clean_refs, problems)
    wanted_refs, wanted_incoming = _collect_wanted_targets(note_entries, note_time, cfg.name)
    rec_time: dict[str, str] = {}

    excluded_sources = frozenset(cfg.search_exclude)
    wanted_ref_sources = {r.partition(":")[0] for r in wanted_refs if ":" in r}
    skipped_excluded = excluded_sources - wanted_ref_sources
    mem_sources = records.valid_memory_sources(store, reserved=cfg.reserved_sources, skipped=problems)
    active_sources = [s for s in mem_sources if s not in skipped_excluded]
    con, fresh_meta, stale_buckets, stale_idx = index.open_with_freshness(
        store, mem_sources, include_notes=False, exact_sources=True, ignore_sources=skipped_excluded
    )
    stale_idx = stale_idx or notes_stale
    scan_sources = list(active_sources)
    if con is not None:
        try:
            if wanted_refs or wanted_incoming:
                _load_indexed_memory_times(
                    store,
                    con,
                    set(fresh_meta),
                    excluded_sources,
                    wanted_refs,
                    wanted_incoming,
                    today_iso,
                    now_key,
                    rec_time,
                    incoming,
                )
                scan_sources = [s for s in active_sources if s in stale_buckets]
        except (sqlite3.Error, index.IndexStaleError, Error):
            scan_sources = list(active_sources)
            stale_idx = True
        finally:
            con.close()

    if scan_sources and (wanted_refs or wanted_incoming):
        scanned_records = 0
        for src in scan_sources:
            scanned_records = _scan_one_memory_source(
                store,
                src,
                cfg.name,
                wanted_refs,
                set() if src in excluded_sources else wanted_incoming,
                today_iso,
                now_key,
                rec_time,
                incoming,
                problems,
                scanned_records,
            )

    stale: list[dict[str, Any]] = []
    tasks_open = 0
    for entry in sorted(note_entries, key=lambda x: str(x["ref"])):
        open_n, stale_item = _evaluate_note(entry, cfg.name, instant, today_iso, now_iso, note_time, rec_time, incoming)
        tasks_open += open_n
        if stale_item is not None:
            stale.append(stale_item)

    stale.sort(key=lambda x: (-len(x["reasons"]), -int(x.get("newer_count") or len(x.get("newer", ()))), x["ref"]))
    stale_out, truncated = (stale if all_items else stale[:limit]), (not all_items) and len(stale) > limit
    unbuilt = engine.unbuilt_note_dirs(store, cfg.notes, fast=True, cfg=cfg)
    return {
        "ok": not problems,
        "brain": cfg.name,
        **({"refs": resolved_refs} if resolved_refs else {}),
        "total_stale": len(stale),
        "total_tasks_open": tasks_open,
        "stale": stale_out,
        "truncated": truncated,
        **({"unbuilt_notes": unbuilt} if unbuilt else {}),
        **({"index_stale": True} if stale_idx else {}),
        "problems": list(dict.fromkeys(problems)),
    }
