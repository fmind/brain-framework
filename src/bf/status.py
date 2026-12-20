"""Strictly read-only brain status summary with O(sources) indexed counts and failed/degraded/overdue/crashed attention."""

from __future__ import annotations

import math
import signal
import sys
import threading
from collections.abc import Mapping
from contextlib import closing, suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from bf import config, cron, engine, events, index, markdown, models, render, render_text, state
from bf.config import LoopSpec
from bf.models import Error, InputError, decode
from bf.storage import Store, is_loop_locked, memory_file, private_dir, valid_memory_sources


def _log_error_fallback(store: Store, name: str) -> str:
    with suppress(Error, OSError, FileNotFoundError):
        tail, _ = private_dir(store, "logs", create=False).read_tail(f"{name}.jsonl", 65536)
        for raw_ln in reversed(tail.split(b"\n")):
            if stripped := raw_ln.strip():
                with suppress(Error):
                    if isinstance(entry := decode(stripped, f"logs/{name}.jsonl", check_duplicates=False), dict):
                        if raw := str(entry.get("error") or "").strip() or str(entry.get("stderr") or "").strip():
                            return models.redact_secrets(raw)[-1024:]
                        if type(ec := entry.get("exit_code")) is int and ec != 0:
                            return f"exit code {ec}"
                break
    return "last run failed"


def _fmt_exact_duration(sec: int) -> str:
    if sec <= 0:
        return "0s"
    rem = sec
    parts: list[str] = []
    for size, unit in ((604800, "w"), (86400, "d"), (3600, "h"), (60, "m"), (1, "s")):
        if rem >= size:
            qty, rem = divmod(rem, size)
            parts.append(f"{qty}{unit}")
    return "".join(parts)


def _loop_trigger_label(loop: LoopSpec) -> str:
    if loop.mode == "daemon":
        return f"daemon ({loop.emit})" if loop.emit else "daemon"
    parts: list[str] = []
    if loop.schedules:
        sc0 = loop.schedules[0]
        sc_lbl = f"every {_fmt_exact_duration(sc0.every)}" if sc0.every else f"cron {sc0.cron}"
        parts.append(sc_lbl if len(loop.schedules) == 1 else f"{len(loop.schedules)} schedules")
    if loop.events:
        ev0 = loop.events[0].kind or loop.events[0].source or "event"
        parts.append(f"on {ev0}" if len(loop.events) == 1 else f"on {len(loop.events)} events")
    return " · ".join(parts) or "manual"


def _is_crashed_running(store: Store, name: str) -> bool:
    """Return True if `.bf/locks/loop-<name>.lock` exists (a process created it) yet is no longer locked."""
    try:
        locks_dir = private_dir(store, ".bf", "locks", create=False)
        if not locks_dir.exists(f"loop-{name}.lock"):
            return False
    except (FileNotFoundError, Error, OSError):
        return False
    return not is_loop_locked(store, name)


def _collect_corpus_inputs(
    store: Store, problems: list[str] | None, view: config.ViewSpec | None
) -> tuple[list[str], list[str], list[str]]:
    if view is None:
        authored = markdown.authored_notes(store, skipped=problems)
        mem_sources = valid_memory_sources(store, skipped=problems)
        return authored, mem_sources, mem_sources
    authored = []
    if view.notes:
        note_skips: list[str] = []
        authored = [
            p
            for p in markdown.authored_notes(store, folders=view.note_folders(), skipped=note_skips)
            if view.allows_note(p)
        ]
        if problems is not None:
            problems.extend(msg for msg in note_skips if view.allows_problem(msg))
    mem_sources = valid_memory_sources(store, skipped=problems, allow_sources=view.sources)
    return authored, mem_sources, list(view.sources)


def corpus_counts(
    store: Store,
    cfg: config.Config,
    *,
    scale_warnings: list[str] | None = None,
    problems: list[str] | None = None,
    view: config.ViewSpec | None = None,
) -> tuple[dict[str, int], list[str], bool]:
    """Compute corpus counts, out-of-sync note folders, and index staleness without mutating disk."""
    authored_list, mem_sources, fresh_sources = _collect_corpus_inputs(store, problems, view)
    fresh_meta: dict[str, tuple[int, int]] = {}
    build_sig = ""
    try:
        fresh_meta, stale_idx, build_sig = index.index_freshness(
            store,
            fresh_sources,
            include_notes=(view is None or bool(view.notes)),
            exact_sources=(view is None),
            brain_name=cfg.name,
            expected_fts_excluded=cfg.search_exclude,
        )
    except (Error, OSError) as err:
        if problems is None:
            raise
        msg = str(err) if isinstance(err, Error) else f"{models.NOTES_FILE}: unreadable file"
        if msg not in problems:
            problems.append(msg)
        stale_idx = True
    mem_total = 0
    active_sources = 0
    scanned_total = 0
    for src in mem_sources:
        rec_path = memory_file(src)
        if (cached := fresh_meta.get(src)) is not None:
            cnt, size_b = cached
        else:
            try:
                with closing(store.iter_lines(rec_path, models.MAX_FILE)) as lines:
                    cnt = sum(1 for ln in lines if ln.strip())
                size_b = store.stat(rec_path).st_size if (cnt and scale_warnings is not None) else 0
            except (Error, OSError) as err:
                if problems is None:
                    raise
                problems.append(str(err) if isinstance(err, Error) else f"{rec_path}: unreadable file")
                continue
            models.check_scan_limit(scanned_total := scanned_total + cnt)
        if cnt:
            mem_total += cnt
            active_sources += 1
            if scale_warnings is not None and (cnt > models.SCALE_WARN_RECORDS or size_b > models.SCALE_WARN_BYTES):
                mb = size_b / (1 << 20)
                scale_warnings.append(f"{rec_path} ({cnt:,} records, {mb:.1f} MiB; consider partitioning)")

    counts = {
        "notes": len(authored_list),
        "memories": mem_total,
        "sources": active_sources,
        "loops": 0 if view is not None else len(cfg.loops),
    }
    if view is not None:
        unbuilt = (
            engine.unbuilt_note_dirs(
                store,
                folders=view.note_folders(),
                authored=authored_list,
                cfg=cfg,
                fast=False,
                build_sig=build_sig,
                allow_note=view.allows_note,
            )
            if view.notes
            else []
        )
    else:
        notes_count = nc[0] if (nc := fresh_meta.get("_notes")) is not None else None
        unbuilt = engine.unbuilt_note_dirs(
            store, authored=authored_list, cfg=cfg, fast=True, build_sig=build_sig, notes_count=notes_count
        )
    return counts, unbuilt, stale_idx


def _is_inside(store: Store, check_inside: bool) -> bool:
    if not check_inside:
        return False
    with suppress(Error, OSError):
        return (enclosing := config.inside_brain()) is not None and enclosing.root == store.root
    return False


def _read_loop_snapshot(store: Store, name: str, instant: datetime) -> tuple[dict[str, Any], bool, bool, bool]:
    has_state = True
    try:
        raw_doc = state.read_unit_state(store, name)
        has_state = raw_doc is not None
        doc = raw_doc if raw_doc is not None else state.default_unit_state(name, event_seq=0)
        st = str(doc.get("status") or "idle")
        paused_now = state.is_paused(doc, instant)
        crashed = not paused_now and st == "running" and _is_crashed_running(store, name)
        if crashed:
            re_doc = state.load_unit_state(store, name, default_event_seq=0)
            if str(re_doc.get("status") or "idle") != "running" or re_doc.get("last_start") != doc.get("last_start"):
                doc, paused_now, crashed = re_doc, state.is_paused(re_doc, instant), False
    except Error as err:
        return {"status": "failed", "consecutive_failures": 1, "error": str(err)}, has_state, False, False
    return doc, has_state, paused_now, crashed


@dataclass(frozen=True, slots=True)
class _LoopView:
    name: str
    loop: LoopSpec
    doc: dict[str, Any]
    st: str
    consec: int
    dead_lettered: int
    ev_seq: int
    ev_missed: int
    err_s: str
    lr: dict[str, Any] | None
    paused_now: bool
    reasons: tuple[str, ...]
    backoff_until: str = ""


def _compute_reasons(
    st: str,
    consec: int,
    dead_lettered: int,
    ev_missed: int,
    *,
    paused_now: bool,
    crashed: bool,
    degraded: bool,
    overdue: bool,
) -> tuple[str, ...]:
    if paused_now:
        return ()
    flags = {
        "failed": st == "failed" or consec > 0,
        "crashed": crashed,
        "dead_lettered": dead_lettered > 0,
        "events_missed": ev_missed > 0,
        "degraded": degraded,
        "overdue": overdue,
    }
    return tuple(rsn for rsn in render.REASON_ORDER if flags[rsn])


_DEFERRED_EVENT_OVERDUE_S = 86_400
_DEFERRED_DAEMON_OVERDUE_S = 21_600


def _is_deferred_overdue(loop: LoopSpec, doc: Mapping[str, Any], instant: datetime) -> bool:
    """Return True when an event-only loop or daemon has stayed `deferred` beyond its grace window."""
    if doc.get("status") != "deferred" or loop.schedules:
        return False
    since = cron.parse_iso_utc(str(doc.get("deferred_since") or ""))
    if since is None:
        return False
    limit_s = _DEFERRED_DAEMON_OVERDUE_S if loop.mode == "daemon" else _DEFERRED_EVENT_OVERDUE_S
    return (instant.astimezone(UTC) - since).total_seconds() >= limit_s


def _inspect_loop(
    store: Store, name: str, loop: LoopSpec, first_seq: int, instant: datetime, tz_name: str
) -> _LoopView:
    doc, has_state, paused_now, raw_crashed = _read_loop_snapshot(store, name, instant)
    st = str(doc.get("status") or "idle")
    consec = state.int_field(doc, "consecutive_failures")
    dead_lettered = state.int_field(doc, "dead_lettered")
    ev_seq = state.int_field(doc, "event_seq")
    live_missed = (
        (first_seq - 1) - ev_seq
        if (loop.enabled and loop.events and has_state and first_seq > 1 and ev_seq < first_seq - 1)
        else 0
    )
    ev_missed = (state.int_field(doc, "pending_events_missed") + live_missed) if loop.events else 0
    raw_err = str(doc.get("error") or "").strip()
    err_s = models.redact_secrets(raw_err) if raw_err else (_log_error_fallback(store, name) if st == "failed" else "")
    raw_lr = doc.get("last_run")
    lr = state.compact_summary(raw_lr) if isinstance(raw_lr, dict) and raw_lr else None
    reasons = (
        _compute_reasons(
            st,
            consec,
            dead_lettered,
            ev_missed,
            paused_now=paused_now,
            crashed=raw_crashed,
            degraded=bool(isinstance(lr, dict) and lr.get("incomplete") is True),
            overdue=not paused_now
            and (
                cron.is_schedule_overdue(loop, doc, instant, tz_name=tz_name)
                or _is_deferred_overdue(loop, doc, instant)
            ),
        )
        if loop.enabled
        else ()
    )
    backoff_until = ""
    if loop.enabled and not paused_now and loop.mode != "daemon":
        sched_rem = cron.backoff_remaining(doc, cron.backoff_cap(loop), instant) if loop.schedules else 0.0
        ev_rem = cron.event_backoff_remaining(doc, instant) if loop.events else 0.0
        if (rem := max(sched_rem, ev_rem)) > 0:
            backoff_until = models.now_utc(instant + timedelta(seconds=math.ceil(rem)))
    return _LoopView(
        name, loop, doc, st, consec, dead_lettered, ev_seq, ev_missed, err_s, lr, paused_now, reasons, backoff_until
    )


def _attention_primary_fields(v: _LoopView, primary: str, att: dict[str, Any]) -> str:
    if primary == "failed":
        att["consecutive_failures"] = v.consec
        if first_f := str(v.doc.get("first_failed_at") or ""):
            att["first_failed_at"] = first_f
        if v.err_s:
            att["error"] = " ".join(v.err_s.split())[:256]
        return "last run failed" if v.st == "failed" else f"{v.consec} consecutive failure(s)"
    if primary == "crashed":
        msg = "process exited unexpectedly (lock not held)"
        att.update(status="stopped", error=msg)
        return msg
    if primary == "dead_lettered":
        att["dead_lettered"] = v.dead_lettered
        return f"{v.dead_lettered} dead-lettered event(s)"
    if primary == "degraded":
        missed = v.lr.get("incomplete_missed") if isinstance(v.lr, dict) else None
        if type(missed) is int and missed > 0:
            att["incomplete_missed"] = missed
        return render.format_degraded_msg(missed, wrap=True)
    if primary == "overdue":
        if v.st == "deferred":
            if v.err_s:
                att["error"] = " ".join(v.err_s.split())[:256]
            return "deferred overdue"
        return "overdue schedule"
    return ""


def _collect_loop_attention(
    v: _LoopView, problems: list[str], attention: list[dict[str, Any]], paused_names: list[str]
) -> None:
    if v.paused_now:
        paused_names.append(v.name)
        return
    if not v.reasons:
        return
    primary = v.reasons[0]
    att: dict[str, Any] = {"name": v.name, "mode": v.loop.mode, "reason": primary, "status": v.st}
    if msg := _attention_primary_fields(v, primary, att):
        problems.append(f"loops.{v.name}: {msg}")
    if v.dead_lettered > 0 and primary in {"failed", "crashed"}:
        att["dead_lettered"] = v.dead_lettered
    if v.ev_missed > 0 and primary in {"failed", "crashed", "dead_lettered", "events_missed"}:
        problems.append(f"loops.{v.name}: missed {v.ev_missed} compacted event(s)")
        att["events_missed"] = v.ev_missed
    attention.append(att)


def _build_loop_entry(v: _LoopView) -> dict[str, Any]:
    optional: dict[str, Any] = {
        "description": v.loop.description,
        "group": v.loop.group,
        "view": v.loop.view,
        "trigger": _loop_trigger_label(v.loop),
        "pool": v.loop.pool if (v.loop.mode != "daemon" and v.loop.pool != "default") else None,
        "paused": v.paused_now or None,
        "paused_until": str(v.doc.get("paused_until") or "") if v.paused_now else "",
        "backoff_until": v.backoff_until,
        "last_start": v.doc.get("last_start", ""),
        "last_end": v.doc.get("last_end", ""),
        "last_change": v.doc.get("last_change", ""),
        "first_failed_at": v.doc.get("first_failed_at", ""),
        "duration_ms": state.int_field(v.doc, "duration_ms") or None,
        "last_run": v.lr,
        "error": v.err_s,
        "dead_lettered": v.dead_lettered or None,
        "events_missed": v.ev_missed or None,
        "skips": state.int_field(v.doc, "skips") or None,
        "reasons": list(v.reasons) or None,
        "ingest_mode": v.loop.ingest_mode if v.loop.ingest else None,
    }
    return {
        "enabled": v.loop.enabled,
        "mode": v.loop.mode,
        "status": "paused" if v.paused_now else ("stopped" if "crashed" in v.reasons else v.st),
        "last_success": v.doc.get("last_success", ""),
        "event_seq": v.ev_seq,
        "runs": state.int_field(v.doc, "runs"),
        "failures": state.int_field(v.doc, "failures"),
        "consecutive_failures": v.consec,
        **{key: val for key, val in optional.items() if val},
    }


def _config_error_status(store: Store, err: Error, *, check_inside: bool, view_name: str = "") -> dict[str, Any]:
    fallback_probs = [str(err)]
    if view_name:
        ev_seq = 0
    else:
        try:
            ev_seq = events.latest_event_seq(store)
        except Error as seq_err:
            ev_seq = 0
            fallback_probs.append(str(seq_err))
    return {
        "brain": store.root.name,
        **({"view": view_name} if view_name else {}),
        "ok": False,
        "inside_brain": _is_inside(store, check_inside),
        "events_seq": ev_seq,
        "counts": {"notes": 0, "memories": 0, "sources": 0, "loops": 0},
        "attention": [],
        "orphans": {"states": [], "dirs": [], "logs": []},
        "unbuilt_notes": [],
        "problems": fallback_probs,
    }


def _validate_status_scope(*, include_loops: bool, group: str, view: str) -> str:
    if group and (not include_loops or not models.NAME_RE.fullmatch(group)):
        raise InputError(
            "--group requires --loops"
            if not include_loops
            else "--group must use lowercase letters, digits, and hyphens"
        )
    requested_view = config.active_view_name(view)
    if requested_view and include_loops:
        raise InputError(f"--loops is not permitted under view {requested_view!r}")
    return requested_view


def status_summary(
    store: Store,
    *,
    include_loops: bool = False,
    group: str = "",
    cfg: config.Config | None = None,
    check_inside: bool = True,
    now: datetime | None = None,
    cached_corpus: tuple[dict[str, int], list[str], bool, list[str], list[str]] | None = None,
    view: str = "",
) -> dict[str, Any]:
    """Strictly read-only brain counts, failing/degraded/overdue/crashed attention loops, orphans, and optional `loops`."""
    requested_view = _validate_status_scope(include_loops=include_loops, group=group, view=view)
    try:
        active_cfg = config.load(store) if cfg is None else cfg
    except Error as err:
        return _config_error_status(store, err, check_inside=check_inside, view_name=requested_view)

    active_view = config.resolve_view(active_cfg, view)
    if active_view is not None:
        problems: list[str] = []
        scale_warnings: list[str] = []
        counts, unbuilt_notes, index_stale = corpus_counts(
            store, active_cfg, scale_warnings=scale_warnings, problems=problems, view=active_view
        )
        desc = active_view.description or active_cfg.description
        out_v: dict[str, Any] = {
            "brain": active_cfg.name,
            "view": active_view.name,
            **({"description": desc} if desc else {}),
            "ok": not problems,
            "inside_brain": _is_inside(store, check_inside),
            "events_seq": 0,
            "counts": counts,
            "attention": [],
            "orphans": {"states": [], "dirs": [], "logs": []},
            "unbuilt_notes": unbuilt_notes,
            **({"index_stale": True} if index_stale else {}),
            "problems": problems,
        }
        if scale_warnings:
            out_v["scale_warnings"] = scale_warnings
        return out_v

    instant = datetime.now(UTC) if now is None else now.astimezone(UTC)
    first_seq, latest_seq = events.event_bounds(store)
    problems: list[str] = []
    attention: list[dict[str, Any]] = []
    paused_names: list[str] = []
    loops_out: dict[str, Any] = {}

    for name, loop in active_cfg.loops.items():
        if not loop.enabled and not include_loops:
            continue
        lv = _inspect_loop(store, name, loop, first_seq, instant, active_cfg.timezone)
        if loop.enabled:
            _collect_loop_attention(lv, problems, attention, paused_names)
        if include_loops and (not group or loop.group == group):
            loops_out[name] = _build_loop_entry(lv)

    if cached_corpus is not None:
        raw_counts, unbuilt_notes, index_stale, scale_warnings, corpus_probs = cached_corpus
        counts = {**raw_counts, "loops": len(active_cfg.loops)}
        problems.extend(corpus_probs)
    else:
        scale_warnings = []
        counts, unbuilt_notes, index_stale = corpus_counts(
            store, active_cfg, scale_warnings=scale_warnings, problems=problems
        )

    raw_orphans = state.find_orphans(store, set(active_cfg.loops))
    out: dict[str, Any] = {
        "brain": active_cfg.name,
        **({"description": active_cfg.description} if active_cfg.description else {}),
        "ok": not problems,
        "inside_brain": _is_inside(store, check_inside),
        "events_seq": latest_seq,
        **({"paused": paused_names} if paused_names else {}),
        "counts": counts,
        "attention": attention,
        "orphans": {k: raw_orphans[k] for k in ("states", "dirs", "logs")},
        "unbuilt_notes": unbuilt_notes,
        **({"index_stale": True} if index_stale else {}),
        "problems": problems,
    }
    if scale_warnings:
        out["scale_warnings"] = scale_warnings
    if include_loops:
        out["loops"] = loops_out
    return out


def validate_watch_interval(interval: float) -> float:
    """Validate `--watch` refresh interval in seconds (`0.5..3600`), raising `InputError` otherwise."""
    if not math.isfinite(interval) or interval < 0.5 or interval > 3600.0:
        raise InputError("--watch interval must be between 0.5 and 3600 seconds")
    return interval


def watch_status(
    store: Store,
    *,
    interval: float = 2.0,
    color: bool | None = None,
    stop_event: threading.Event | None = None,
) -> int:
    """Strictly read-only live failure-first status screen refreshing every `interval` seconds without raw TTY."""
    validate_watch_interval(interval)
    use_alt = render_text.is_interactive_tty()
    use_color = render_text.stdout_color() if color is None else color
    stop_ev = stop_event if stop_event is not None else threading.Event()
    term_hit = False

    def _on_term(*_a: object) -> None:
        nonlocal term_hit
        term_hit = True

    def _write(data: bytes) -> None:
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()

    footer = f"Refreshing every {interval:g}s · Ctrl+C to stop"
    with models.signal_guard(signal.SIGTERM, _on_term):
        try:
            if use_alt:
                _write(render.ALT_ENTER)
            while True:
                _write(
                    render.live_frame_bytes(
                        status_summary(store, include_loops=True), tty=use_alt, footer=footer, color=use_color
                    )
                )
                rem = interval
                while rem > 0 and not term_hit:
                    step = min(0.2, rem)
                    if stop_ev.wait(step) or term_hit:
                        break
                    rem -= step
                if stop_ev.is_set() or term_hit:
                    break
        except KeyboardInterrupt:
            return 130
        except BrokenPipeError:
            models.silence_broken_pipe()
            return 0
        finally:
            if use_alt:
                with suppress(OSError):
                    _write(render.ALT_EXIT)
    return 143 if term_hit else 0
