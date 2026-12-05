"""Single-loop execution, watermark/state recording, and pre-flight failure handling."""

from __future__ import annotations

import os
import time
from collections.abc import Mapping, Sequence
from contextlib import nullcontext, suppress
from datetime import UTC, datetime
from typing import Any, Literal

from bf import config, cron, events, models, proc, records, state
from bf.config import Config, LoopSpec, resolve_loop
from bf.cron import ScheduleSpec
from bf.events import emit_output_events, latest_event_seq
from bf.models import Error, decode, now_utc
from bf.proc import StopFlag, prepare_unit
from bf.state import load_unit_state, mark_unit_state, save_unit_state
from bf.storage import Store, loop_lock, writer

MAX_EVENT_RETRIES = 3
_MAX_SUMMARY_BYTES = 4096
_SUMMARY_KEEP_KEYS = (
    "ok",
    "records",
    "added",
    "updated",
    "removed",
    "unchanged",
    "emitted",
    "written",
    "notes",
    "incomplete",
    "incomplete_missed",
    "ran",
    "forgotten",
)


def _has_loop_succeeded_subscriber(cfg: Config, source_name: str) -> bool:
    """Return True iff an enabled loop subscribes to `loop.succeeded` from `source_name`."""
    for lp_name, lp in cfg.loops.items():
        if not lp.enabled or not lp.events:
            continue
        for rule in lp.events:
            if rule.kind and rule.kind != "loop.succeeded":
                continue
            if rule.source:
                if rule.source == source_name:
                    return True
            elif lp_name != source_name:
                return True
    return False


def _compact_summary(summary: Mapping[str, Any] | None, secrets: Sequence[str]) -> dict[str, Any]:
    if not isinstance(summary, Mapping) or not summary:
        return {}
    safe = models.redact_value(dict(summary), secrets=secrets)
    if not isinstance(safe, dict):
        return {}
    if len(models.encode(safe)) <= _MAX_SUMMARY_BYTES:
        return safe
    compact: dict[str, Any] = {k: safe[k] for k in _SUMMARY_KEEP_KEYS if k in safe}
    compact["truncated"] = True
    return compact if len(models.encode(compact)) <= _MAX_SUMMARY_BYTES else {"truncated": True}


def merge_cursor(stored: int, target: int, disk: int) -> int:
    """Advance an event cursor monotonically without overshooting `disk` or regressing on compaction."""
    return stored if target > disk else (target if disk < stored else max(stored, target))


def _compute_failure_counters(
    latest: Mapping[str, Any], *, ok: bool, is_incomplete: bool, trigger: str, cursor_seq: int | None
) -> tuple[int, int, int, int, int, int, bool, bool]:
    consec = 0 if ok else state.int_field(latest, "consecutive_failures") + 1
    prev_sf = (
        state.int_field(latest, "schedule_failures")
        if type(latest.get("schedule_failures")) is int
        else state.int_field(latest, "consecutive_failures")
    )
    prev_ef = state.int_field(latest, "event_failures")
    prev_incomp = state.int_field(latest, "incomplete_runs")
    if ok:
        sched_fails = prev_sf if trigger == "event" else 0
        ev_fails = prev_ef if trigger == "schedule" else 0
        incomp_runs = prev_incomp if trigger == "event" else ((prev_incomp + 1) if is_incomplete else 0)
    else:
        sched_fails = prev_sf if trigger == "event" else prev_sf + 1
        ev_fails = prev_ef + 1 if trigger == "event" else prev_ef
        incomp_runs = prev_incomp if trigger == "event" else 0
    dead_lettered = state.int_field(latest, "dead_lettered")
    last_dl_seq = state.int_field(latest, "last_dead_letter_seq")
    advance_cursor = ok and cursor_seq is not None
    dead_letter = False
    if not ok and trigger == "event" and cursor_seq is not None and ev_fails >= MAX_EVENT_RETRIES:
        advance_cursor, dead_letter, ev_fails = True, True, 0
        dead_lettered += 1
        last_dl_seq = cursor_seq
    return consec, sched_fails, ev_fails, incomp_runs, dead_lettered, last_dl_seq, advance_cursor, dead_letter


def _compute_trigger_ends(
    latest: Mapping[str, Any], ended_iso: str, *, ok: bool, is_incomplete: bool, dead_letter: bool, trigger: str
) -> tuple[str, str]:
    prev_sched_end = str(latest.get("last_schedule_end") or "")
    prev_ev_end = str(latest.get("last_event_end") or "")
    if trigger == "event":
        return prev_sched_end, "" if (ok or dead_letter) else ended_iso
    if trigger == "schedule":
        return "" if (ok and not is_incomplete) else ended_iso, prev_ev_end
    return "" if (ok and not is_incomplete) else ended_iso, "" if ok else prev_ev_end


def _build_state_doc(
    store: Store,
    latest: Mapping[str, Any],
    name: str,
    started_iso: str,
    ended: datetime,
    ended_iso: str,
    dur_ms: int,
    *,
    ok: bool,
    is_incomplete: bool,
    trigger: str,
    schedule_keys: Sequence[str],
    cursor_seq: int | None,
    events_missed: int,
    err_clean: str,
    safe_sum: Any,
    loop: LoopSpec | None = None,
) -> tuple[dict[str, Any], bool]:
    advance_watermark = ok and not is_incomplete
    last_ok = started_iso if advance_watermark else str(latest.get("last_success") or "")
    has_change = (
        ok
        and isinstance(safe_sum, Mapping)
        and any(
            type(val := safe_sum.get(k)) is int and val > 0
            for k in ("added", "updated", "removed", "emitted", "written")
        )
    )
    last_change = ended_iso if has_change else str(latest.get("last_change") or "")
    last_sched = started_iso if advance_watermark and trigger == "schedule" else str(latest.get("last_scheduled") or "")
    sched_last = dict(latest.get("schedule_last") or {}) if isinstance(latest.get("schedule_last"), dict) else {}
    if advance_watermark and schedule_keys:
        for sk in schedule_keys:
            sched_last[sk] = started_iso
    if loop is not None:
        active_sched_keys = {s.raw for s in loop.schedules} | set(schedule_keys)
        sched_last = {k: v for k, v in sched_last.items() if k in active_sched_keys}
    consec, sched_fails, ev_fails, incomp_runs, dead_lettered, last_dl_seq, advance_cursor, dead_letter = (
        _compute_failure_counters(latest, ok=ok, is_incomplete=is_incomplete, trigger=trigger, cursor_seq=cursor_seq)
    )
    last_sched_end, last_ev_end = _compute_trigger_ends(
        latest, ended_iso, ok=ok, is_incomplete=is_incomplete, dead_letter=dead_letter, trigger=trigger
    )
    stored_seq = state.int_field(latest, "event_seq")
    disk_seq = latest_event_seq(store) if advance_cursor else 0
    seq = merge_cursor(stored_seq, cursor_seq, disk_seq) if advance_cursor and cursor_seq is not None else stored_seq
    if loop is not None and not loop.events:
        pending_missed = 0
    else:
        pending_missed = (
            0 if (advance_cursor or (ok and events_missed > 0)) else state.int_field(latest, "pending_events_missed")
        )
    paused_active = state.is_paused(latest, ended)
    doc = {
        "name": name,
        "status": "ok" if ok else "failed",
        "updated": ended_iso,
        "last_start": started_iso,
        "last_end": ended_iso,
        "last_schedule_end": last_sched_end,
        "last_event_end": last_ev_end,
        "last_success": last_ok,
        "last_change": last_change,
        "last_scheduled": last_sched,
        "schedule_last": sched_last,
        "event_seq": seq,
        "runs": state.int_field(latest, "runs") + 1,
        "failures": state.int_field(latest, "failures") + int(not ok),
        "consecutive_failures": consec,
        "schedule_failures": sched_fails,
        "incomplete_runs": incomp_runs,
        "event_failures": ev_fails,
        "dead_lettered": dead_lettered,
        "last_dead_letter_seq": last_dl_seq,
        "pending_events_missed": pending_missed,
        "paused": paused_active,
        "paused_until": str(latest.get("paused_until") or "") if paused_active else "",
        "duration_ms": dur_ms,
        "last_run": safe_sum,
        "error": err_clean,
    }
    return doc, dead_letter


def record_run(
    store: Store,
    name: str,
    run_id: str,
    started_iso: str,
    *,
    ended: datetime,
    dur_ms: int,
    code: int,
    err_msg: str = "",
    stderr: str = "",
    summary: Mapping[str, Any] | None = None,
    cursor_seq: int | None = None,
    events_missed: int = 0,
    trigger: str = "",
    schedule_keys: Sequence[str] = (),
    secrets: Sequence[str] = (),
) -> dict[str, Any]:
    """Update `.bf/state/<name>.json`, hold watermarks on `incomplete`, append `logs/<name>.jsonl`, and emit `loop.*`."""
    cfg = config.load(store)
    cfg_name, ended_iso, ok = cfg.name, now_utc(ended), code == 0
    is_incomplete = isinstance(summary, Mapping) and summary.get("incomplete") is True
    raw_err = err_msg if ok else (err_msg.strip() or stderr.strip() or f"exit code {code}")
    err_clean = models.redact_secrets(raw_err, secrets=secrets)[-4096:]
    err_clean = err_clean if (ok or err_clean.strip()) else f"exit code {code}"
    stderr_clean = models.redact_secrets(stderr, secrets=secrets)[-8192:]
    safe_sum = _compact_summary(summary, secrets)
    lp = cfg.loops.get(name)

    with writer(store):
        try:
            latest = load_unit_state(store, name)
        except Error:
            latest = {"name": name, "schedule_last": {}, "last_run": {}, "event_seq": latest_event_seq(store)}
        doc, dead_letter = _build_state_doc(
            store,
            latest,
            name,
            started_iso,
            ended,
            ended_iso,
            dur_ms,
            ok=ok,
            is_incomplete=is_incomplete,
            trigger=trigger,
            schedule_keys=schedule_keys,
            cursor_seq=cursor_seq,
            events_missed=events_missed,
            err_clean=err_clean,
            safe_sum=safe_sum,
            loop=lp,
        )
        save_unit_state(store, doc, locked=True)

    extras: dict[str, Any] = {
        k: v for k, v in (("summary", safe_sum), ("error", err_clean), ("stderr", stderr_clean)) if v
    }
    if dead_letter:
        extras["dead_letter_seq"] = cursor_seq
    if events_missed > 0:
        extras["events_missed"] = events_missed
    msg, sev = f"loop.{'succeeded' if ok else 'failed'}", "INFO" if ok else "ERROR"
    if not ok or _has_loop_succeeded_subscriber(cfg, name):
        with suppress(Error, OSError):
            events.append_event(store, msg, name, {"run": run_id, "exit_code": code, "duration_ms": dur_ms}, now=ended)
    log_meta = {
        "brain": cfg_name,
        "loop": name,
        "run": run_id,
        "trigger": trigger or "loop",
        "started": started_iso,
        "ended": ended_iso,
        "duration_ms": dur_ms,
        "exit_code": code,
        **extras,
    }
    with suppress(Error, OSError):
        store.append_log(name, models.log_line(msg, severity=sev, time_iso=ended_iso, **log_meta))
    return safe_sum


def _bf_error_summary(run_argv: Sequence[str], out_bytes: bytes) -> str:
    if len(run_argv) < 2 or run_argv[0] != "bf" or not out_bytes.strip():
        return ""
    with suppress(Error):
        if (
            isinstance(res := decode(out_bytes, "bf output", check_duplicates=False), dict)
            and not res.get("ok")
            and isinstance(probs := res.get("problems"), list)
            and probs
        ):
            errs = [str(p) for p in probs if ": warning: " not in str(p)] or [str(p) for p in probs]
            return "; ".join(errs[:3])
    return ""


def _last_error_line(err_txt: str) -> str:
    for line in reversed(err_txt.splitlines()):
        if not (stripped := line.strip()):
            continue
        if stripped.startswith("{"):
            with suppress(Error):
                parsed = decode(stripped, "stderr", check_duplicates=False)
                if isinstance(parsed, dict) and (
                    msg := parsed.get("message") or parsed.get("event") or parsed.get("error")
                ):
                    return str(msg)
        return stripped
    return ""


def _handle_loop_stdout(
    store: Store,
    loop: LoopSpec,
    out_bytes: bytes,
    *,
    ingest_src: str,
    ingest_mode: Literal["upsert", "snapshot"],
    now: datetime | None,
    secret_vals: Sequence[str],
) -> tuple[int, dict[str, Any], str]:
    try:
        if ingest_src:
            return (
                0,
                records.ingest(store, ingest_src, out_bytes, mode=ingest_mode, schema_name=loop.schema_name, now=now),
                "",
            )
        if loop.emit and out_bytes.strip():
            emitted = emit_output_events(store, loop.name, loop.emit, out_bytes, now=now, secrets=secret_vals)
            return 0, {"emitted": emitted}, ""
        if len(out_bytes) <= 65536 and out_bytes.decode("utf-8", "replace").strip().startswith("{"):
            with suppress(Error):
                if isinstance(dec := decode(out_bytes, f"loops.{loop.name}"), dict):
                    return 0, dict(dec), ""
        return 0, {}, ""
    except models.FAILURES as error:
        err_msg = models.redact_secrets(models.failure(error) or "failed", secrets=secret_vals)[-1024:] or "failed"
        return 1, {}, err_msg


def execute_one_loop(
    store: Store,
    loop: LoopSpec,
    *,
    trigger: str,
    events: Sequence[dict[str, Any]] = (),
    events_missed: int = 0,
    cursor_target_seq: int | None = None,
    schedules: Sequence[ScheduleSpec] = (),
    extra_args: Sequence[str] = (),
    dry_run: bool = False,
    now: datetime | None = None,
    stop_event: StopFlag | None = None,
    term_event: StopFlag | None = None,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Execute one `LoopSpec` under `.bf/locks/loop-<name>.lock`."""
    cfg = config.load(store)
    instant = datetime.now(UTC) if now is None else now.astimezone(UTC)
    started_iso, run_id = now_utc(instant), f"{loop.name}-{int(instant.timestamp())}-{os.urandom(3).hex()}"
    with nullcontext() if dry_run else loop_lock(store, loop.name, wait=0.05):
        try:
            state_doc = load_unit_state(store, loop.name)
        except Error:
            state_doc = {"schedule_last": {}, "last_run": {}}
        win_start = cron.schedule_window_start(loop, state_doc, instant, trigger=trigger, schedules=schedules)
        eff_missed = events_missed or (
            state.int_field(state_doc, "pending_events_missed") if trigger == "manual" else 0
        )
        resolved_run, ingest_src, ingest_mode, ingest_schema, timeout = resolve_loop(store, loop, cfg.reserved_sources)

        win_start_iso = now_utc(win_start)
        argv, env, stdin_bytes, secret_vals = prepare_unit(
            store,
            loop.name,
            resolved_run,
            run_id,
            win_start_iso,
            end_iso=started_iso,
            trigger=trigger,
            events=events,
            events_missed=eff_missed,
            base_env=cfg.env if base_env is None else base_env,
            unit_env=loop.env,
            unit_env_from=loop.env_from,
            extra_args=extra_args,
            create_state=not dry_run,
        )
        if dry_run:
            ing = {"ingest": {"source": ingest_src, "mode": ingest_mode, "schema": ingest_schema}} if ingest_src else {}
            missing_env = proc.find_missing_env_from(store, loop.env_from)
            return {
                "loop": loop.name,
                "run": run_id,
                "status": "dry_run",
                "trigger": trigger,
                "argv": argv,
                "window": {"start": win_start_iso, "end": started_iso},
                "env_keys": sorted(env),
                **({"missing_env_from": missing_env} if missing_env else {}),
                **ing,
            }

        t0, summary, err_msg, err_txt, recorded = time.monotonic(), {}, "", "", False
        init_seq = cursor_target_seq if trigger != "event" else None
        mark_unit_state(
            store,
            loop.name,
            default_event_seq=init_seq,
            status="running",
            updated=started_iso,
            last_start=started_iso,
        )
        try:
            err_cb = state.make_stderr_logger(store, loop.name, run_id, secrets=secret_vals)
            code, out_bytes, err_txt = proc.exec_argv(
                argv,
                cwd=store.root,
                env=env,
                timeout=timeout,
                stdin_data=stdin_bytes,
                stop_event=stop_event,
                on_stderr_line=err_cb,
                secrets=secret_vals,
            )
            if stop_event is not None and stop_event.is_set() and code == 130:
                stop_code = 143 if (term_event is not None and term_event.is_set()) else 130
                dur_ms = max(0, int((time.monotonic() - t0) * 1000))
                return {
                    "loop": loop.name,
                    "run": run_id,
                    "status": "stopped",
                    "exit_code": stop_code,
                    "duration_ms": dur_ms,
                }
            if code != 0:
                safe_err = models.redact_secrets(err_txt, secrets=secret_vals)
                raw_fail = (
                    _last_error_line(safe_err) or _bf_error_summary(resolved_run, out_bytes) or f"exit code {code}"
                )
                err_msg = (models.redact_secrets(raw_fail, secrets=secret_vals).strip() or f"exit code {code}")[-1024:]
            else:
                code, summary, err_msg = _handle_loop_stdout(
                    store,
                    loop,
                    out_bytes,
                    ingest_src=ingest_src,
                    ingest_mode=ingest_mode,
                    now=now,
                    secret_vals=secret_vals,
                )
            ended = datetime.now(UTC) if now is None else instant
            dur_ms = max(0, int((time.monotonic() - t0) * 1000))
            summary = record_run(
                store,
                loop.name,
                run_id,
                started_iso,
                ended=ended,
                dur_ms=dur_ms,
                code=code,
                err_msg=err_msg,
                stderr=err_txt,
                summary=summary,
                cursor_seq=cursor_target_seq,
                events_missed=eff_missed,
                trigger=trigger,
                schedule_keys=tuple(s.raw for s in schedules),
                secrets=secret_vals,
            )
            recorded = True
        finally:
            if not recorded:
                with suppress(Error, OSError):
                    t_end = now_utc(None if now is None else instant)
                    mark_unit_state(store, loop.name, status="stopped", updated=t_end, last_end=t_end)
    res: dict[str, Any] = {
        "loop": loop.name,
        "run": run_id,
        "status": "ok" if code == 0 else "failed",
        "exit_code": code,
        "duration_ms": dur_ms,
    }
    if eff_missed > 0:
        res["events_missed"] = eff_missed
    return {**res, **({"error": err_msg} if err_msg else {}), **({"summary": summary} if summary else {})}


def record_failure(
    store: Store, name: str, trigger: str, err: BaseException, *, now: datetime | None = None
) -> dict[str, Any]:
    """Record a pre-flight failure for loop `name` and return its result row."""
    msg = (models.redact_secrets(models.failure(err)) or "failed")[-1024:]
    end_dt = datetime.now(UTC) if now is None else now.astimezone(UTC)
    pre_id = f"{name}-{int(end_dt.timestamp())}-{os.urandom(3).hex()}"
    with suppress(Error, OSError):
        record_run(
            store,
            name,
            pre_id,
            now_utc(end_dt),
            ended=end_dt,
            dur_ms=0,
            code=1,
            err_msg=msg,
            trigger=trigger,
        )
    return {"loop": name, "run": pre_id, "status": "failed", "exit_code": 1, "duration_ms": 0, "error": msg}
