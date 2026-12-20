"""Strictly read-only freshness review (`bf review`): staleness, newer linked evidence, and open tasks."""

from __future__ import annotations

import sqlite3
from collections.abc import Collection, Iterator, Mapping, Sequence
from contextlib import closing, nullcontext
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

from bf import config, engine, index, markdown, models
from bf import refs as bf_refs
from bf.models import NOTES_FILE, Error, InputError, ScanLimitError, now_utc
from bf.storage import Store, iter_jsonl, memory_file, valid_memory_sources

_TERMINAL_STATUSES = frozenset(("deprecated", "done", "archived", "cancelled"))
_STRUCTURAL_RELS = frozenset(("owner", "part-of", "depends-on", "superseded-by", "resource"))
_SQL_REC_BY_REF = "SELECT ref, source, sort_ts, file_offset, byte_len FROM records WHERE kind = ? AND ref IN "
_SQL_INC_BY_TO = (
    "SELECT l.src_ref, r.source, l.to_ref, r.sort_ts, r.file_offset, r.byte_len "
    "FROM links l JOIN records r ON r.ref = l.src_ref "
    "WHERE r.kind = ? AND l.rel NOT IN ('depends-on', 'owner', 'part-of', 'related-to', 'resource', 'superseded-by') AND l.to_ref IN "
)


@dataclass(slots=True)
class _ReviewState:
    brain_name: str
    instant: datetime
    today_iso: str
    now_iso: str
    now_key: str
    note_time: dict[str, str] = field(default_factory=dict)
    rec_time: dict[str, str] = field(default_factory=dict)
    incoming: dict[str, set[str]] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)
    wanted_refs: set[str] = field(default_factory=set)
    wanted_incoming: set[str] = field(default_factory=set)


def _review_alias_ids(entry: Mapping[str, Any], brain_name: str) -> list[str]:
    """Return opt-in entity/alias identifiers eligible for incoming `newer_evidence` checks (`review_aliases: true`)."""
    if entry.get("review_aliases") is not True:
        return []
    return [
        norm
        for raw_id in bf_refs.record_aliases(entry)
        if (norm := bf_refs.strip_local_uri(raw_id, brain_name, strip_anchor=False))
    ]


def _link_rel(lk: Mapping[str, Any]) -> str:
    meta = lk.get("meta")
    return str(meta.get("rel") or "") if isinstance(meta, Mapping) else ""


def _is_related_link(lk: Mapping[str, Any]) -> bool:
    rel = _link_rel(lk)
    if rel == "related-to":
        return True
    return not rel and bool(lk.get("section")) and lk.get("kind") != "record"


def _skips_review(lk: Mapping[str, Any], *, incoming: bool = False) -> bool:
    return _is_related_link(lk) or (incoming and _link_rel(lk) in _STRUCTURAL_RELS)


def _evidence_link_targets(
    obj: Mapping[str, Any],
    brain_name: str,
    *,
    kinds: Collection[str] | None = None,
    skip_ref: str = "",
    incoming: bool = False,
) -> Iterator[str]:
    if not isinstance(lks := obj.get("links"), list):
        return
    for lk in lks:
        if not isinstance(lk, dict) or not isinstance(to_v := lk.get("to"), str):
            continue
        if kinds is not None and lk.get("kind") not in kinds:
            continue
        if _skips_review(lk, incoming=incoming):
            continue
        for tgt in bf_refs.link_match_targets(str(lk.get("kind") or ""), to_v, brain_name):
            if tgt != skip_ref:
                yield tgt


def _is_future_ts(raw: str, today_iso: str, now_key: str) -> bool:
    if not raw:
        return False
    return raw > today_iso if len(raw) == 10 else models.ts_key(raw) > now_key


def _effective_record_time(obj: Mapping[str, Any], st: _ReviewState) -> str:
    """Return comparison timestamp, falling back to `ingested_at` when `updated`/`created` is in the future."""
    raw = models.effective_record_ts(obj)
    if not raw:
        return ""
    if not _is_future_ts(raw, st.today_iso, st.now_key):
        return models.ts_key(raw)
    ing = str(obj.get("ingested_at") or "")
    return models.ts_key(ing) if (ing and not _is_future_ts(ing, st.today_iso, st.now_key)) else ""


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
    store: Store, st: _ReviewState, *, view: config.ViewSpec | None = None
) -> list[dict[str, Any]]:
    note_entries: list[dict[str, Any]] = []
    if (view is not None and not view.notes) or not store.exists(NOTES_FILE):
        return note_entries
    try:
        with closing(iter_jsonl(store, NOTES_FILE, check_duplicates=False)) as note_rows:
            for _, obj in note_rows:
                if obj.get("kind") != "note" or not isinstance(obj.get("ref"), str):
                    continue
                ref_val = str(obj["ref"])
                if view is not None and not view.allows_note(ref_val):
                    continue
                note_entries.append(obj)
                if upd := models.effective_record_ts(obj):
                    st.note_time[ref_val] = models.ts_key(upd)
                for tgt in _evidence_link_targets(obj, st.brain_name, skip_ref=ref_val, incoming=True):
                    st.incoming.setdefault(tgt, set()).add(ref_val)
    except Error as err:
        st.problems.append(str(err))
    return note_entries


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
        wanted_refs.update(_evidence_link_targets(entry, brain_name, kinds=(link_kind,), skip_ref=n_ref))
        for norm_id in _review_alias_ids(entry, brain_name):
            wanted_incoming.update(bf_refs.alias_variants(norm_id))
    return wanted_refs, wanted_incoming


def _load_indexed_memory_times(
    store: Store,
    con: sqlite3.Connection,
    fresh_set: set[str],
    excluded_sources: frozenset[str],
    st: _ReviewState,
) -> None:
    if not fresh_set:
        return
    idx_rec_time: dict[str, str] = {}
    idx_incoming: dict[str, set[str]] = {}
    future_rows: dict[str, tuple[str, str, str, int, int]] = {}
    for r_ref, r_src, r_ts, r_off, r_len in index.iter_sql_chunks(
        con, _SQL_REC_BY_REF, sorted(st.wanted_refs), head_params=("memory",)
    ):
        if (src_s := str(r_src)) in fresh_set:
            _record_indexed_ts(str(r_ref), src_s, r_ts, int(r_off), int(r_len), st.now_key, idx_rec_time, future_rows)
    for src_ref, r_src, to_ref, r_ts, r_off, r_len in index.iter_sql_chunks(
        con, _SQL_INC_BY_TO, sorted(st.wanted_incoming), head_params=("memory",)
    ):
        if (src_s := str(r_src)) in fresh_set and src_s not in excluded_sources:
            idx_incoming.setdefault(str(to_ref), set()).add(str(src_ref))
            _record_indexed_ts(str(src_ref), src_s, r_ts, int(r_off), int(r_len), st.now_key, idx_rec_time, future_rows)
    if future_rows:
        for r_ref, obj in index.hydrate_rows(con, store, list(future_rows.values())).items():
            if eff := _effective_record_time(obj, st):
                idx_rec_time[r_ref] = max(idx_rec_time.get(r_ref, ""), eff)
    for rk, rt in idx_rec_time.items():
        st.rec_time[rk] = max(st.rec_time.get(rk, ""), rt)
    for ik, ivs in idx_incoming.items():
        st.incoming.setdefault(ik, set()).update(ivs)


def _process_memory_review_obj(obj: dict[str, Any], src: str, st: _ReviewState, *, include_incoming: bool) -> None:
    rec_id = str(obj.get("id") or "")
    ref_val = str(obj.get("ref") or (f"{src}:{rec_id}" if rec_id else ""))
    if not ref_val:
        return
    matched_incoming = False
    if include_incoming and st.wanted_incoming:
        for tgt in _evidence_link_targets(obj, st.brain_name, incoming=True):
            if tgt in st.wanted_incoming:
                st.incoming.setdefault(tgt, set()).add(ref_val)
                matched_incoming = True
    if (matched_incoming or ref_val in st.wanted_refs) and (eff := _effective_record_time(obj, st)):
        st.rec_time[ref_val] = max(st.rec_time.get(ref_val, ""), eff)


def _scan_one_memory_source(
    store: Store, src: str, st: _ReviewState, scanned_records: int, *, include_incoming: bool
) -> int:
    mem_path = memory_file(src)
    try:
        with closing(store.iter_lines(mem_path, models.MAX_FILE)) as lines:
            for idx_ln, raw_ln in enumerate(lines, 1):
                if not (stripped := raw_ln.strip()):
                    continue
                models.check_scan_limit(scanned_records := scanned_records + 1)
                try:
                    obj = models.decode(stripped, f"{mem_path}:{idx_ln}", check_duplicates=False)
                except Error as err:
                    st.problems.append(str(err))
                    continue
                if isinstance(obj, dict):
                    _process_memory_review_obj(obj, src, st, include_incoming=include_incoming)
    except ScanLimitError:
        raise
    except (Error, OSError) as err:
        st.problems.append(str(err) if isinstance(err, Error) else f"{mem_path}: unreadable file")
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


def _find_newer_evidence(entry: dict[str, Any], ref: str, st: _ReviewState) -> list[str]:
    if ref not in st.note_time:
        return []
    linked = set(_evidence_link_targets(entry, st.brain_name, kinds=("note", "record"), skip_ref=ref))
    linked |= st.incoming.get(ref, set())
    for norm_id in _review_alias_ids(entry, st.brain_name):
        linked.update(*(st.incoming.get(k, ()) for k in bf_refs.alias_variants(norm_id)))
    linked.discard(ref)
    newer = [t for t in sorted(linked) if (st.rec_time.get(t) or st.note_time.get(t) or "") > st.note_time[ref]]
    newer.extend(
        str(src_it.get("id") or src_it.get("resource") or "sources")
        for src_it in (entry.get("sources") or ())
        if (
            isinstance(src_it, Mapping)
            and isinstance(lm := src_it.get("last_modified"), str)
            and lm
            and not _is_future_ts(lm, st.today_iso, st.now_key)
            and models.ts_key(lm) > st.note_time[ref]
        )
    )
    return sorted(set(newer))


def _evaluate_note(entry: dict[str, Any], st: _ReviewState) -> tuple[int, dict[str, Any] | None]:
    ref, status = str(entry["ref"]), str(entry.get("status") or "stable")
    if status in _TERMINAL_STATUSES:
        return 0, None
    open_tasks = sum(1 for t in (entry.get("tasks") or ()) if isinstance(t, dict) and not t.get("done"))
    reasons: list[str] = []
    upd = models.effective_record_ts(entry)
    if _is_future_ts(upd, st.today_iso, st.now_key):
        reasons.append("future_updated")
    if _is_note_due(entry.get("stale_after"), upd, st.instant, st.now_iso):
        reasons.append("due")
    if newer := _find_newer_evidence(entry, ref, st):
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
            raise InputError("--ref cannot be a bare #anchor fragment; pass a note path")
        out.append(val)
    return out


def _parse_review_ref(cfg: config.Config, raw: str) -> tuple[str, tuple[str, ...]]:
    parsed = models.as_input(bf_refs.parse_link, "--ref", raw, cfg.name, relative_base=False)
    to = str(parsed["to"])
    if parsed["kind"] != "note" or not bf_refs.is_allowed_note_path(to):
        raise InputError(f"--ref {raw!r}: must target a note directory (concepts, projects, actions)")
    if parsed["anchor"]:
        raise InputError(f"--ref {raw!r}: does not accept #anchor fragments; pass the note path")
    return to, bf_refs.note_candidates(to)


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
    *,
    view: config.ViewSpec | None = None,
) -> None:
    wanted_notes, wanted_incoming = _collect_wanted_targets(target_entries, note_time, brain_name, link_kind="note")
    for r_ref, _, r_ts, _, _ in index.iter_sql_chunks(
        con, _SQL_REC_BY_REF, sorted(wanted_notes - set(note_time)), head_params=("note",)
    ):
        ref_s = str(r_ref)
        if view is not None and not view.allows_note(ref_s):
            continue
        if ts := str(r_ts or ""):
            note_time[ref_s] = ts
    for src_ref, _, to_ref, r_ts, _, _ in index.iter_sql_chunks(
        con, _SQL_INC_BY_TO, sorted(wanted_incoming), head_params=("note",)
    ):
        src_s, to_s = str(src_ref), str(to_ref)
        if view is not None and not view.allows_note(src_s):
            continue
        if src_s != to_s:
            incoming.setdefault(to_s, set()).add(src_s)
            if ts := str(r_ts or ""):
                note_time[src_s] = ts


def _load_targeted_notes_indexed(
    store: Store,
    con: sqlite3.Connection | None,
    cfg: config.Config,
    parsed_targets: Sequence[tuple[str, tuple[str, ...]]],
    *,
    view: config.ViewSpec | None = None,
) -> tuple[list[dict[str, Any]], list[str], dict[str, str], dict[str, set[str]]] | None:
    if con is None:
        return None
    try:
        if index.read_meta(con, "brain") != cfg.name or not index.is_source_fresh(con, store, "_notes", NOTES_FILE):
            return None
        all_cands = list(dict.fromkeys(c for _, cs in parsed_targets for c in cs))
        sql = "SELECT ref, source, kind, file_offset, byte_len FROM records WHERE kind = 'note' AND ref IN "
        rows = list(index.iter_sql_chunks(con, sql, all_cands))
        hydrated = index.hydrate_rows(con, store, rows) if rows else {}
        target_entries, resolved = _resolve_target_entries(parsed_targets, hydrated)
        note_time = {
            str(e["ref"]): models.ts_key(upd) for e in target_entries if (upd := models.effective_record_ts(e))
        }
        incoming: dict[str, set[str]] = {}
        _query_indexed_note_evidence(con, target_entries, note_time, incoming, cfg.name, view=view)
        return target_entries, resolved, note_time, incoming
    except (sqlite3.Error, index.IndexStaleError):
        return None


def _load_review_scope(
    store: Store,
    con: sqlite3.Connection | None,
    cfg: config.Config,
    clean_refs: Sequence[str],
    st: _ReviewState,
    *,
    view: config.ViewSpec | None = None,
) -> tuple[list[dict[str, Any]], list[str], bool]:
    if not clean_refs:
        return _load_note_review_data(store, st, view=view), [], False
    parsed_targets: list[tuple[str, tuple[str, ...]]] = []
    for raw_r in clean_refs:
        req_to, cands = _parse_review_ref(cfg, raw_r)
        if view is not None:
            allowed_cands = tuple(c for c in cands if view.allows_note(c))
            if not allowed_cands:
                raise InputError(f"--ref {raw_r!r}: target is outside view {view.name!r}")
            cands = allowed_cands
        parsed_targets.append((req_to, cands))
    if indexed := _load_targeted_notes_indexed(store, con, cfg, parsed_targets, view=view):
        entries, resolved, st.note_time, st.incoming = indexed
        return entries, resolved, False
    all_entries = _load_note_review_data(store, st, view=view)
    entries, resolved = _resolve_target_entries(parsed_targets, {str(e["ref"]): e for e in all_entries})
    return entries, resolved, True


def validate_due_window(raw: str | None) -> tuple[str, int | None]:
    """Validate optional `bf review --due [WINDOW]` (`'all'` or `1s..3650d` duration)."""
    if raw is None:
        return "", None
    val = raw.strip()
    if not val:
        raise InputError("--due must be a duration (e.g. 7d, 30d) or 'all'")
    if val == "all":
        return "all", None
    try:
        secs = models.parse_duration(val, "--due", maximum=3650 * 86_400)
    except Error as err:
        raise InputError(f"--due: {err}; expected a duration (e.g. 7d, 30d) or 'all'") from err
    return val, secs


def _extract_due_tasks(entry: Mapping[str, Any], today_iso: str, cutoff_iso: str) -> list[dict[str, Any]]:
    if str(entry.get("status") or "stable") in _TERMINAL_STATUSES:
        return []
    ref = str(entry["ref"])
    out: list[dict[str, Any]] = []
    for task in entry.get("tasks") or ():
        if not isinstance(task, Mapping) or task.get("done"):
            continue
        meta = task.get("meta")
        if not isinstance(meta, Mapping) or not isinstance(raw_due := meta.get("due"), str):
            continue
        try:
            due_iso = date.fromisoformat(raw_due.strip()).isoformat()
        except ValueError:
            continue
        if cutoff_iso and due_iso > cutoff_iso:
            continue
        extra = {k: v for k, v in meta.items() if k != "due"}
        out.append(
            {
                "ref": ref,
                "section": str(task.get("section") or ""),
                "due": due_iso,
                "overdue": due_iso < today_iso,
                "text": str(task.get("text") or ""),
                **({"meta": extra} if extra else {}),
            }
        )
    return out


def _evaluate_entries(
    note_entries: Sequence[dict[str, Any]],
    st: _ReviewState,
    *,
    due_label: str,
    due_secs: int | None,
    limit: int,
    all_items: bool,
) -> tuple[list[dict[str, Any]], int, dict[str, Any]]:
    stale: list[dict[str, Any]] = []
    due_tasks_all: list[dict[str, Any]] = []
    cutoff_iso = (
        ""
        if (due_label in {"", "all"} or due_secs is None)
        else (st.instant + timedelta(seconds=due_secs)).date().isoformat()
    )
    tasks_open = 0
    for entry in sorted(note_entries, key=lambda x: str(x["ref"])):
        open_n, stale_item = _evaluate_note(entry, st)
        tasks_open += open_n
        if stale_item is not None:
            stale.append(stale_item)
        if due_label:
            due_tasks_all.extend(_extract_due_tasks(entry, st.today_iso, cutoff_iso))
    stale.sort(key=lambda x: (-len(x["reasons"]), -int(x.get("newer_count") or len(x.get("newer", ()))), x["ref"]))
    if not due_label:
        return stale, tasks_open, {}
    due_tasks_all.sort(key=lambda t: (t["due"], t["ref"], t["section"], t["text"]))
    return (
        stale,
        tasks_open,
        {
            "due_window": due_label,
            "total_tasks_due": len(due_tasks_all),
            "due_tasks": due_tasks_all if all_items else due_tasks_all[:limit],
            "due_truncated": (not all_items) and len(due_tasks_all) > limit,
        },
    )


def _review_unbuilt(
    store: Store,
    cfg: config.Config,
    build_sig: str,
    notes_count: int | None,
    active_view: config.ViewSpec | None,
) -> list[str]:
    if active_view is None:
        return engine.unbuilt_note_dirs(store, fast=True, cfg=cfg, build_sig=build_sig, notes_count=notes_count)
    if not active_view.notes:
        return []
    v_dirs = active_view.note_folders()
    allowed_authored = [
        p for p in markdown.authored_notes(store, folders=v_dirs, skipped=[]) if active_view.allows_note(p)
    ]
    return engine.unbuilt_note_dirs(
        store,
        folders=v_dirs,
        authored=allowed_authored,
        fast=False,
        cfg=cfg,
        build_sig=build_sig,
        allow_note=active_view.allows_note,
    )


def review(
    store: Store,
    *,
    now: datetime | None = None,
    limit: int = 20,
    all_items: bool = False,
    refs: Sequence[str] = (),
    due: str | None = None,
    view: str = "",
) -> dict[str, Any]:
    """Read-only staleness (`newer_evidence`, `due`, `future_updated`) and open task summary (indexed with JSONL fallback)."""
    models.check_limit(limit, all_items=all_items)
    clean_refs = validate_review_refs(refs)
    due_label, due_secs = validate_due_window(due)
    cfg = config.load(store)
    active_view = config.resolve_view(cfg, view)
    instant = datetime.now(UTC) if now is None else now.astimezone(UTC)
    now_iso = now_utc(instant)
    st = _ReviewState(cfg.name, instant, instant.date().isoformat(), now_iso, models.ts_key(now_iso))
    excluded_sources = frozenset() if active_view is not None else frozenset(cfg.search_exclude)
    mem_sources = (
        valid_memory_sources(store, skipped=st.problems, allow_sources=active_view.sources)
        if active_view is not None
        else valid_memory_sources(store, skipped=st.problems)
    )
    fresh_sources = list(active_view.sources) if active_view is not None else mem_sources

    con = index.open_readonly(store)
    notes_count: int | None = None
    with closing(con) if con is not None else nullcontext():
        build_sig = index.read_meta(con, "build_sig") if con is not None else ""
        if active_view is None:
            notes_count = index.fresh_source_count(con, store, "_notes", NOTES_FILE, brain_name=cfg.name)
        note_entries, resolved_refs, notes_stale = _load_review_scope(store, con, cfg, clean_refs, st, view=active_view)
        st.wanted_refs, st.wanted_incoming = _collect_wanted_targets(note_entries, st.note_time, cfg.name)
        skipped_excluded = excluded_sources - {r.partition(":")[0] for r in st.wanted_refs if ":" in r}
        active_sources = [s for s in mem_sources if s not in skipped_excluded]
        scan_sources = list(active_sources)
        try:
            fresh_meta, stale_buckets, stale_idx = index.partition_freshness(
                con,
                store,
                fresh_sources,
                include_notes=False,
                exact_sources=(active_view is None),
                ignore_sources=skipped_excluded,
                brain_name=cfg.name,
            )
            stale_idx = stale_idx or notes_stale
            if con is not None and (st.wanted_refs or st.wanted_incoming):
                _load_indexed_memory_times(store, con, set(fresh_meta), excluded_sources, st)
                scan_sources = [s for s in active_sources if s in stale_buckets]
        except (sqlite3.Error, index.IndexStaleError, Error):
            scan_sources, stale_idx = list(active_sources), True

    if scan_sources and (st.wanted_refs or st.wanted_incoming):
        scanned_records = 0
        for src in scan_sources:
            scanned_records = _scan_one_memory_source(
                store, src, st, scanned_records, include_incoming=src not in excluded_sources
            )

    stale, tasks_open, due_extra = _evaluate_entries(
        note_entries, st, due_label=due_label, due_secs=due_secs, limit=limit, all_items=all_items
    )
    unbuilt = _review_unbuilt(store, cfg, build_sig, notes_count, active_view)
    return {
        "ok": not st.problems,
        "brain": cfg.name,
        **({"view": active_view.name} if active_view is not None else {}),
        **({"refs": resolved_refs} if resolved_refs else {}),
        "total_stale": len(stale),
        "total_tasks_open": tasks_open,
        "stale": stale if all_items else stale[:limit],
        "truncated": (not all_items) and len(stale) > limit,
        **due_extra,
        **({"unbuilt_notes": unbuilt} if unbuilt else {}),
        **({"index_stale": True} if stale_idx else {}),
        "problems": list(dict.fromkeys(st.problems)),
    }
