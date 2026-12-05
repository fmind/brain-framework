"""Strictly read-only brain status summary with O(sources) indexed counts and failed/degraded/overdue/crashed attention."""

from __future__ import annotations

import math
import os
import shutil
import signal
import sys
import threading
from contextlib import closing, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from bf import config, cron, engine, events, index, markdown, models, records, render, render_text, state
from bf.config import LoopSpec
from bf.models import Error, InputError, decode
from bf.storage import Store, is_loop_locked, private_dir


def _log_error_fallback(store: Store, name: str) -> str:
    with suppress(Error, OSError, FileNotFoundError):
        tail, _ = private_dir(store, "logs", create=False).read_tail(f"{name}.jsonl", 65536)
        for raw_ln in reversed(tail.splitlines()):
            if stripped := raw_ln.strip():
                with suppress(Error):
                    if isinstance(entry := decode(stripped, f"logs/{name}.jsonl", check_duplicates=False), dict):
                        if raw := str(entry.get("error") or "").strip() or str(entry.get("stderr") or "").strip():
                            return models.redact_secrets(raw)[-1024:]
                        if type(ec := entry.get("exit_code")) is int and ec != 0:
                            return f"exit code {ec}"
                break
    return "last run failed"


def _loop_trigger_label(loop: LoopSpec) -> str:
    if loop.mode == "daemon":
        return f"daemon ({loop.emit})" if loop.emit else "daemon"
    parts: list[str] = []
    if loop.schedules:
        sc0 = loop.schedules[0].raw.replace("every:", "every ").replace("cron:", "cron ")
        parts.append(sc0 if len(loop.schedules) == 1 else f"{len(loop.schedules)} schedules")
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


def corpus_counts(
    store: Store,
    cfg: config.Config,
    *,
    scale_warnings: list[str] | None = None,
    problems: list[str] | None = None,
) -> tuple[dict[str, int], list[str], bool]:
    """Compute corpus counts, out-of-sync note folders, and index staleness without mutating disk."""
    authored_list = markdown.authored_notes(store, cfg.notes, skipped=problems)
    mem_sources = records.valid_memory_sources(store, reserved=cfg.reserved_sources, skipped=problems)
    fresh_meta: dict[str, tuple[int, int]] = {}
    try:
        con, fresh_meta, _, stale_idx = index.open_with_freshness(store, mem_sources)
        if con is not None:
            con.close()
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
        rec_path = records.memory_file(src)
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
            scanned_total += cnt
            if scanned_total > models.MAX_TOTAL_FILES:
                raise Error(f"memories exceeds the {models.MAX_TOTAL_FILES:,}-record total scan limit")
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
        "loops": len(cfg.loops),
    }
    return counts, engine.unbuilt_note_dirs(store, cfg.notes, authored_list, cfg=cfg, fast=True), stale_idx


def _is_inside(store: Store, check_inside: bool) -> bool:
    if not check_inside:
        return False
    with suppress(Error, OSError):
        return (enclosing := config.inside_brain()) is not None and enclosing.root == store.root
    return False


def _read_loop_snapshot(
    store: Store, name: str, instant: datetime
) -> tuple[dict[str, Any], str, bool, bool, str, bool]:
    try:
        raw_doc = state.read_unit_state(store, name)
    except Error as err:
        return {"status": "failed", "consecutive_failures": 1, "error": str(err)}, "failed", True, False, "", False
    has_state = raw_doc is not None
    doc = raw_doc if raw_doc is not None else state.default_unit_state(name, event_seq=0)
    st = str(doc.get("status") or "idle")
    paused_now = state.is_paused(doc, instant)
    paused_until = str(doc.get("paused_until") or "") if paused_now else ""
    crashed = not paused_now and st == "running" and _is_crashed_running(store, name)
    if crashed:
        try:
            re_doc = state.load_unit_state(store, name, default_event_seq=0)
        except Error as err:
            return (
                {"status": "failed", "consecutive_failures": 1, "error": str(err)},
                "failed",
                has_state,
                False,
                "",
                False,
            )
        re_st = str(re_doc.get("status") or "idle")
        if re_st != "running" or re_doc.get("last_start") != doc.get("last_start"):
            doc, st = re_doc, re_st
            paused_now = state.is_paused(doc, instant)
            paused_until = str(doc.get("paused_until") or "") if paused_now else ""
            crashed = False
    return doc, st, has_state, paused_now, paused_until, crashed


@dataclass(frozen=True, slots=True)
class _LoopView:
    name: str
    loop: LoopSpec
    doc: dict[str, Any]
    mode: str
    st: str
    consec: int
    ev_seq: int
    ev_missed: int
    err_s: str
    err_preview: str
    lr: dict[str, Any] | None
    paused_now: bool
    paused_until: str
    crashed: bool
    reasons: tuple[str, ...]


def _compute_reasons(
    st: str, consec: int, ev_missed: int, *, paused_now: bool, crashed: bool, degraded: bool, overdue: bool
) -> tuple[str, ...]:
    if paused_now:
        return ()
    reasons: list[str] = []
    if st == "failed" or consec > 0:
        reasons.append("failed")
    if crashed:
        reasons.append("crashed")
    if ev_missed > 0:
        reasons.append("events_missed")
    if degraded:
        reasons.append("degraded")
    if overdue:
        reasons.append("overdue")
    return tuple(reasons)


def _inspect_loop(
    store: Store, name: str, loop: LoopSpec, first_seq: int, instant: datetime, tz_name: str
) -> _LoopView:
    doc, st, has_state, paused_now, paused_until, raw_crashed = _read_loop_snapshot(store, name, instant)
    consec = state.int_field(doc, "consecutive_failures")
    ev_seq = state.int_field(doc, "event_seq")
    live_missed = (
        (first_seq - 1) - ev_seq
        if (loop.enabled and loop.events and has_state and first_seq > 1 and ev_seq < first_seq - 1)
        else 0
    )
    ev_missed = (state.int_field(doc, "pending_events_missed") + live_missed) if loop.events else 0
    err_s = str(doc.get("error") or "").strip() or (_log_error_fallback(store, name) if st == "failed" else "")
    err_preview = " ".join(err_s.split())[:256] if err_s else ""
    lr = doc.get("last_run") if isinstance(doc.get("last_run"), dict) and doc.get("last_run") else None
    crashed = loop.enabled and raw_crashed
    degraded = bool(isinstance(lr, dict) and lr.get("incomplete") is True)
    overdue = not paused_now and cron.is_schedule_overdue(loop, doc, instant, tz_name=tz_name)
    reasons = (
        _compute_reasons(
            st, consec, ev_missed, paused_now=paused_now, crashed=crashed, degraded=degraded, overdue=overdue
        )
        if loop.enabled
        else ()
    )
    return _LoopView(
        name=name,
        loop=loop,
        doc=doc,
        mode=loop.mode,
        st=st,
        consec=consec,
        ev_seq=ev_seq,
        ev_missed=ev_missed,
        err_s=err_s,
        err_preview=err_preview,
        lr=lr,
        paused_now=paused_now,
        paused_until=paused_until,
        crashed=crashed,
        reasons=reasons,
    )


def _collect_loop_attention(
    v: _LoopView, problems: list[str], attention: list[dict[str, Any]], paused_names: list[str]
) -> None:
    if v.paused_now:
        paused_names.append(v.name)
        return
    if not v.reasons:
        return
    primary = v.reasons[0]
    if primary == "failed":
        why = "last run failed" if v.st == "failed" else f"{v.consec} consecutive failure(s)"
        problems.append(f"loops.{v.name}: {why}")
        if v.ev_missed > 0:
            problems.append(f"loops.{v.name}: missed {v.ev_missed} compacted event(s)")
        att: dict[str, Any] = {
            "name": v.name,
            "mode": v.mode,
            "reason": "failed",
            "status": v.st,
            "consecutive_failures": v.consec,
        }
        if v.ev_missed > 0:
            att["events_missed"] = v.ev_missed
        if v.err_preview:
            att["error"] = v.err_preview
        attention.append(att)
    elif primary == "crashed":
        problems.append(f"loops.{v.name}: process exited unexpectedly (lock not held)")
        if v.ev_missed > 0:
            problems.append(f"loops.{v.name}: missed {v.ev_missed} compacted event(s)")
        attention.append(
            {
                "name": v.name,
                "mode": v.mode,
                "reason": "crashed",
                "status": "stopped",
                "error": "process exited unexpectedly (lock not held)",
                **({"events_missed": v.ev_missed} if v.ev_missed > 0 else {}),
            }
        )
    elif primary == "events_missed":
        problems.append(f"loops.{v.name}: missed {v.ev_missed} compacted event(s)")
        attention.append(
            {"name": v.name, "mode": v.mode, "reason": "events_missed", "status": v.st, "events_missed": v.ev_missed}
        )
    elif primary == "degraded":
        missed = v.lr.get("incomplete_missed") if isinstance(v.lr, dict) else None
        has_missed = type(missed) is int and missed > 0
        problems.append(
            f"loops.{v.name}: degraded (incomplete: {missed} missed)"
            if has_missed
            else f"loops.{v.name}: degraded (incomplete collection)"
        )
        attention.append(
            {
                "name": v.name,
                "mode": v.mode,
                "reason": "degraded",
                "status": v.st,
                **({"incomplete_missed": missed} if has_missed else {}),
            }
        )
    elif primary == "overdue":
        problems.append(f"loops.{v.name}: overdue schedule")
        attention.append({"name": v.name, "mode": v.mode, "reason": "overdue", "status": v.st})


def _build_loop_entry(v: _LoopView) -> dict[str, Any]:
    optional: dict[str, Any] = {
        "description": v.loop.description,
        "trigger": _loop_trigger_label(v.loop),
        "pool": v.loop.pool if (v.loop.mode != "daemon" and v.loop.pool != "default") else None,
        "paused": v.paused_now or None,
        "paused_until": v.paused_until,
        "last_start": v.doc.get("last_start", ""),
        "last_end": v.doc.get("last_end", ""),
        "last_change": v.doc.get("last_change", ""),
        "duration_ms": state.int_field(v.doc, "duration_ms") or None,
        "last_run": v.lr,
        "error": v.err_s,
        "dead_lettered": state.int_field(v.doc, "dead_lettered") or None,
        "events_missed": v.ev_missed or None,
        "reasons": list(v.reasons) or None,
        "ingest_mode": v.loop.ingest_mode if v.loop.ingest else None,
    }
    return {
        "enabled": v.loop.enabled,
        "mode": v.mode,
        "status": "paused" if v.paused_now else ("stopped" if v.crashed else v.st),
        "last_success": v.doc.get("last_success", ""),
        "event_seq": v.ev_seq,
        "runs": state.int_field(v.doc, "runs"),
        "failures": state.int_field(v.doc, "failures"),
        "consecutive_failures": v.consec,
        **{key: val for key, val in optional.items() if val},
    }


def _config_error_status(store: Store, err: Error, *, check_inside: bool) -> dict[str, Any]:
    fallback_probs = [str(err)]
    try:
        ev_seq = events.latest_event_seq(store)
    except Error as seq_err:
        ev_seq = 0
        fallback_probs.append(str(seq_err))
    return {
        "brain": store.root.name,
        "ok": False,
        "inside_brain": _is_inside(store, check_inside),
        "events_seq": ev_seq,
        "counts": {"notes": 0, "memories": 0, "sources": 0, "loops": 0},
        "attention": [],
        "orphans": {"states": [], "dirs": [], "logs": []},
        "unbuilt_notes": [],
        "problems": fallback_probs,
    }


def status_summary(
    store: Store,
    *,
    include_loops: bool = False,
    cfg: config.Config | None = None,
    check_inside: bool = True,
    now: datetime | None = None,
    cached_corpus: tuple[dict[str, int], list[str], bool, list[str], list[str]] | None = None,
) -> dict[str, Any]:
    """Strictly read-only brain counts, failing/degraded/overdue/crashed attention loops, orphans, and optional `loops`."""
    try:
        active_cfg = config.load(store) if cfg is None else cfg
    except Error as err:
        return _config_error_status(store, err, check_inside=check_inside)

    instant = datetime.now(UTC) if now is None else now.astimezone(UTC)
    first_seq, latest_seq = events.event_bounds(store)
    pending_timers = len(events.read_timers(store))
    problems: list[str] = []
    attention: list[dict[str, Any]] = []
    paused_names: list[str] = []
    loops_out: dict[str, Any] = {}

    for name, loop in active_cfg.loops.items():
        if not loop.enabled and not include_loops:
            continue
        view = _inspect_loop(store, name, loop, first_seq, instant, active_cfg.timezone)
        if loop.enabled:
            _collect_loop_attention(view, problems, attention, paused_names)
        if include_loops:
            loops_out[name] = _build_loop_entry(view)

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
        **({"pending_timers": pending_timers} if pending_timers else {}),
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
    is_tty = sys.stdout.isatty()
    term_dumb = os.environ.get("TERM", "") in {"", "dumb"}
    use_alt = is_tty and not term_dumb
    use_color = render_text.stdout_color() if color is None else color
    stop_ev = stop_event if stop_event is not None else threading.Event()
    term_hit = False
    on_main = threading.current_thread() is threading.main_thread()

    def _on_term(*_a: object) -> None:
        nonlocal term_hit
        term_hit = True

    prev_term = signal.signal(signal.SIGTERM, _on_term) if on_main else None
    footer = f"Refreshing every {interval:g}s · Ctrl+C to stop"
    try:
        if use_alt:
            sys.stdout.buffer.write(render.ALT_ENTER)
            sys.stdout.buffer.flush()
        while True:
            cols, rows = shutil.get_terminal_size((100, 30)) if use_alt else (None, None)
            frame = render.format_live_screen(
                status_summary(store, include_loops=True),
                footer=footer,
                color=use_color,
                cols=cols,
                rows=rows,
            )
            sys.stdout.buffer.write(render.paint_frame(frame, tty=use_alt))
            sys.stdout.buffer.flush()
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
                sys.stdout.buffer.write(render.ALT_EXIT)
                sys.stdout.buffer.flush()
        if on_main and prev_term is not None:
            with suppress(OSError, ValueError):
                signal.signal(signal.SIGTERM, prev_term)
    return 143 if term_hit else 0
