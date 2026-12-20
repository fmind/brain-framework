"""Single-loop execution, watermark/state recording, and pre-flight failure handling."""

from __future__ import annotations

import os
import time
from collections.abc import Mapping, Sequence
from contextlib import nullcontext, suppress
from datetime import UTC, datetime
from typing import Any, Literal, NamedTuple

from bf import config, cron, events, models, proc, records, state
from bf.config import Config, LoopSpec, resolve_loop
from bf.cron import ScheduleSpec
from bf.events import emit_output_events, latest_event_seq
from bf.models import Error, decode, now_utc
from bf.proc import StopFlag, prepare_unit
from bf.state import load_unit_state, mark_unit_state, save_unit_state
from bf.storage import Store, loop_lock, writer

MAX_EVENT_RETRIES = 3


class DueItem(NamedTuple):
    """One selected cycle loop invocation ready for execution (supports both named and tuple access)."""

    loop: LoopSpec
    trigger: str = "manual"
    events: Sequence[dict[str, Any]] = ()
    cursor_target_seq: int | None = None
    schedules: tuple[ScheduleSpec, ...] = ()
    events_missed: int = 0


def _has_loop_succeeded_subscriber(cfg: Config, source_name: str) -> bool:
    """Return True iff an enabled loop subscribes to `loop.succeeded` from `source_name`."""
    return any(
        (not rule.kind or rule.kind == "loop.succeeded")
        and (rule.source == source_name if rule.source else lp_name != source_name)
        for lp_name, lp in cfg.loops.items()
        if lp.enabled
        for rule in lp.events
    )


def merge_cursor(stored: int, target: int, disk: int) -> int:
    """Advance an event cursor monotonically without overshooting `disk` or regressing on compaction."""
    return stored if target > disk else (target if disk < stored else max(stored, target))


def _compute_failure_counters(
    latest: Mapping[str, Any],
    ended_iso: str,
    *,
    outcome: Literal["ok", "skipped", "deferred", "failed"],
    is_incomplete: bool,
    trigger: str,
    cursor_seq: int | None,
) -> tuple[dict[str, Any], bool, bool]:
    ok = outcome in {"ok", "skipped"}
    deferred = outcome == "deferred"
    prev_consec = state.int_field(latest, "consecutive_failures")
    consec = 0 if ok else (prev_consec if deferred else prev_consec + 1)
    prev_sf = (
        state.int_field(latest, "schedule_failures") if type(latest.get("schedule_failures")) is int else prev_consec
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
        incomp_runs = prev_incomp if (trigger == "event" or deferred) else 0
    dead_lettered = state.int_field(latest, "dead_lettered")
    last_dl_seq = state.int_field(latest, "last_dead_letter_seq")
    advance_cursor = ok and cursor_seq is not None
    dead_letter = False
    if outcome == "failed" and trigger == "event" and cursor_seq is not None and ev_fails >= MAX_EVENT_RETRIES:
        advance_cursor, dead_letter, ev_fails = True, True, 0
        dead_lettered += 1
        last_dl_seq = cursor_seq
    prev_sched_end = str(latest.get("last_schedule_end") or "")
    prev_ev_end = str(latest.get("last_event_end") or "")
    last_sched_end = prev_sched_end if trigger == "event" else ("" if (ok and not is_incomplete) else ended_iso)
    last_ev_end = (
        ("" if (ok or dead_letter) else ended_iso)
        if trigger == "event"
        else (prev_ev_end if trigger == "schedule" else ("" if ok else prev_ev_end))
    )
    counters: dict[str, Any] = {
        "last_schedule_end": last_sched_end,
        "last_event_end": last_ev_end,
        "consecutive_failures": consec,
        "schedule_failures": sched_fails,
        "incomplete_runs": incomp_runs,
        "event_failures": ev_fails,
        "dead_lettered": dead_lettered,
        "last_dead_letter_seq": last_dl_seq,
    }
    return counters, advance_cursor, dead_letter


def _next_schedule_last(
    latest: Mapping[str, Any], started_iso: str, schedule_keys: Sequence[str], loop: LoopSpec | None, *, advance: bool
) -> dict[str, Any]:
    sched_last = dict(latest.get("schedule_last") or {}) if isinstance(latest.get("schedule_last"), dict) else {}
    if advance and schedule_keys:
        sched_last.update(dict.fromkeys(schedule_keys, started_iso))
    if loop is not None:
        active = {s.raw for s in loop.schedules} | set(schedule_keys)
        sched_last = {k: v for k, v in sched_last.items() if k in active}
    return sched_last


def _outcome_for_code(code: int) -> Literal["ok", "skipped", "deferred", "failed"]:
    if code == 0:
        return "ok"
    if code == models.EXIT_SKIPPED:
        return "skipped"
    if code == models.EXIT_TEMPFAIL:
        return "deferred"
    return "failed"


def _outcome_meta(outcome: Literal["ok", "skipped", "deferred", "failed"]) -> tuple[str, str, str]:
    if outcome == "skipped":
        return "ok", "loop.skipped", "INFO"
    if outcome == "deferred":
        return "deferred", "loop.deferred", "WARN"
    if outcome == "ok":
        return "ok", "loop.succeeded", "INFO"
    return "failed", "loop.failed", "ERROR"


def record_run(
    store: Store,
    name: str,
    run_id: str,
    started_iso: str,
    *,
    ended: datetime,
    dur_ms: int,
    code: int,
    outcome: Literal["ok", "skipped", "deferred", "failed"] | None = None,
    err_msg: str = "",
    stderr: str = "",
    summary: Mapping[str, Any] | None = None,
    cursor_seq: int | None = None,
    events_missed: int = 0,
    trigger: str = "",
    schedule_keys: Sequence[str] = (),
    secrets: Sequence[str] = (),
    cfg: config.Config | None = None,
) -> dict[str, Any]:
    """Update `.bf/state/<name>.json`, hold watermarks on `incomplete`/`deferred`, append `logs/<name>.jsonl`, and emit `loop.*`."""
    if cfg is None:
        with suppress(Error):
            cfg = config.load(store)
    eff_outcome = _outcome_for_code(code) if outcome is None else outcome
    ok = eff_outcome in {"ok", "skipped"}
    state_status, msg, sev = _outcome_meta(eff_outcome)
    cfg_name, ended_iso = (cfg.name if cfg is not None else store.root.name), now_utc(ended)
    is_incomplete = eff_outcome == "ok" and isinstance(summary, Mapping) and summary.get("incomplete") is True
    raw_err = err_msg if ok else (err_msg.strip() or stderr.strip() or f"exit code {code}")
    err_clean = models.redact_secrets(raw_err, secrets=secrets)[-4096:]
    err_clean = err_clean if (ok or err_clean.strip()) else f"exit code {code}"
    stderr_clean = models.redact_secrets(stderr, secrets=secrets)[-8192:]
    safe_sum = state.compact_summary(summary, secrets)
    lp = cfg.loops.get(name) if cfg is not None else None
    advance_wm = ok and not is_incomplete
    has_change = (
        eff_outcome == "ok"
        and isinstance(safe_sum, Mapping)
        and any(
            type(val := safe_sum.get(k)) is int and val > 0
            for k in ("added", "updated", "removed", "emitted", "written")
        )
    )

    with writer(store):
        latest = load_unit_state(store, name, recover=True)
        counters, advance_cursor, dead_letter = _compute_failure_counters(
            latest, ended_iso, outcome=eff_outcome, is_incomplete=is_incomplete, trigger=trigger, cursor_seq=cursor_seq
        )
        stored_seq = state.int_field(latest, "event_seq")
        disk_seq = latest_event_seq(store) if advance_cursor else 0
        seq = (
            merge_cursor(stored_seq, cursor_seq, disk_seq) if advance_cursor and cursor_seq is not None else stored_seq
        )
        pending_missed = (
            0
            if (lp is not None and not lp.events) or advance_cursor or (ok and events_missed > 0)
            else state.int_field(latest, "pending_events_missed")
        )
        paused_active = state.is_paused(latest, ended)
        doc = {
            "name": name,
            "status": state_status,
            "updated": ended_iso,
            "last_start": started_iso,
            "last_end": ended_iso,
            "last_success": started_iso if advance_wm else str(latest.get("last_success") or ""),
            "last_change": ended_iso if has_change else str(latest.get("last_change") or ""),
            "deferred_since": (str(latest.get("deferred_since") or "") or ended_iso)
            if eff_outcome == "deferred"
            else "",
            "first_failed_at": (
                (str(latest.get("first_failed_at") or "") or ended_iso)
                if eff_outcome == "failed"
                else ("" if ok else str(latest.get("first_failed_at") or ""))
            ),
            "last_event_ok": (
                ended_iso if (trigger == "event" and eff_outcome == "ok") else str(latest.get("last_event_ok") or "")
            ),
            "last_scheduled": (
                started_iso if advance_wm and trigger == "schedule" else str(latest.get("last_scheduled") or "")
            ),
            "schedule_last": _next_schedule_last(latest, started_iso, schedule_keys, lp, advance=advance_wm),
            "event_seq": seq,
            "runs": state.int_field(latest, "runs") + 1,
            "skips": state.int_field(latest, "skips") + int(eff_outcome == "skipped"),
            "failures": state.int_field(latest, "failures") + int(eff_outcome == "failed"),
            **counters,
            "pending_events_missed": pending_missed,
            "paused": paused_active,
            "paused_until": str(latest.get("paused_until") or "") if paused_active else "",
            "duration_ms": dur_ms,
            "last_run": safe_sum,
            "error": err_clean,
        }
        save_unit_state(store, doc, locked=True)

    if eff_outcome == "failed" or (
        eff_outcome == "ok" and cfg is not None and _has_loop_succeeded_subscriber(cfg, name)
    ):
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
        **{k: v for k, v in (("summary", safe_sum), ("error", err_clean), ("stderr", stderr_clean)) if v},
        **({"dead_letter_seq": cursor_seq} if dead_letter else {}),
        **({"events_missed": events_missed} if events_missed > 0 else {}),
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
    for line in reversed(err_txt.split("\n")):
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


def _resolve_cycle_outcome(
    store: Store,
    loop: LoopSpec,
    resolved_run: Sequence[str],
    code: int,
    out_bytes: bytes,
    err_txt: str,
    *,
    ingest_src: str,
    ingest_mode: Literal["upsert", "snapshot"],
    now: datetime | None,
    secret_vals: Sequence[str],
) -> tuple[int, Literal["ok", "skipped", "deferred", "failed"], dict[str, Any], str]:
    if code == models.EXIT_SKIPPED:
        return code, "skipped", {}, ""
    if code == models.EXIT_TEMPFAIL:
        safe_err = models.redact_secrets(err_txt, secrets=secret_vals)
        raw_fail = _last_error_line(safe_err) or f"deferred (exit code {code})"
        return (
            code,
            "deferred",
            {},
            (models.redact_secrets(raw_fail, secrets=secret_vals).strip() or "deferred")[-1024:],
        )
    if code != 0:
        safe_err = models.redact_secrets(err_txt, secrets=secret_vals)
        raw_fail = _last_error_line(safe_err) or _bf_error_summary(resolved_run, out_bytes) or f"exit code {code}"
        return (
            code,
            "failed",
            {},
            (models.redact_secrets(raw_fail, secrets=secret_vals).strip() or f"exit code {code}")[-1024:],
        )
    new_code, summary, err_msg = _handle_loop_stdout(
        store,
        loop,
        out_bytes,
        ingest_src=ingest_src,
        ingest_mode=ingest_mode,
        now=now,
        secret_vals=secret_vals,
    )
    return new_code, _outcome_for_code(new_code), summary, err_msg


def _run_gate_stage(
    store: Store,
    loop: LoopSpec,
    gate_argv: Sequence[str],
    *,
    env: Mapping[str, str],
    stdin_bytes: bytes | None,
    stop_event: StopFlag | None,
    err_cb: proc.LineHook,
    secret_vals: Sequence[str],
) -> tuple[bool, int, bytes | None, str]:
    """Run optional declarative `gate:` command. Returns `(proceed, code, next_stdin, err_txt)`."""
    if not gate_argv:
        return True, 0, stdin_bytes, ""
    g_code, g_out, g_err = proc.exec_argv(
        gate_argv,
        cwd=store.root,
        env=env,
        timeout=loop.gate_timeout,
        stdin_data=stdin_bytes,
        stop_event=stop_event,
        on_stderr_line=err_cb,
        secrets=secret_vals,
    )
    if g_code == 0:
        return True, 0, (g_out or stdin_bytes), ""
    return False, g_code, None, g_err


def execute_one_loop(
    store: Store,
    item: DueItem,
    *,
    extra_args: Sequence[str] = (),
    dry_run: bool = False,
    now: datetime | None = None,
    stop_event: StopFlag | None = None,
    term_event: StopFlag | None = None,
    cfg: Config | None = None,
) -> dict[str, Any]:
    """Execute one `DueItem` under `.bf/locks/loop-<name>.lock`."""
    loop, trigger, evs, cursor_target_seq, schedules, events_missed = item
    active_cfg = config.load(store) if cfg is None else cfg
    instant = datetime.now(UTC) if now is None else now.astimezone(UTC)
    started_iso, run_id = now_utc(instant), f"{loop.name}-{int(instant.timestamp())}-{os.urandom(3).hex()}"
    with nullcontext() if dry_run else loop_lock(store, loop.name, wait=0.05):
        state_doc = load_unit_state(store, loop.name, default_event_seq=0, recover=True)
        win_start = cron.schedule_window_start(loop, state_doc, instant, trigger=trigger, schedules=schedules)
        eff_missed = events_missed or (
            state.int_field(state_doc, "pending_events_missed") if trigger == "manual" else 0
        )
        resolved_run, ingest_src, ingest_mode, ingest_schema, timeout = resolve_loop(store, loop)

        win_start_iso = now_utc(win_start)
        sched_labels = (
            tuple(dict.fromkeys((s.name or s.raw) for s in schedules)) if (trigger == "schedule" and schedules) else ()
        )
        argv, env, stdin_bytes, secret_vals = prepare_unit(
            store,
            loop.name,
            resolved_run,
            run_id,
            win_start_iso,
            end_iso=started_iso,
            trigger=trigger,
            events=evs,
            events_missed=eff_missed,
            base_env=active_cfg.env,
            unit_env=loop.env,
            unit_env_from=loop.env_from,
            unit_view=loop.view,
            unit_home=loop.home,
            schedule_names=sched_labels,
            extra_args=extra_args,
            create_state=not dry_run,
        )
        tokens = {
            "brain": str(store.root),
            "loop": loop.name,
            "state": env["BF_STATE"],
            "start": win_start_iso,
            "end": started_iso,
        }
        gate_argv = proc.resolve_gate_argv(store, loop.name, loop.gate, tokens) if loop.gate else []
        if dry_run:
            ing = {"ingest": {"source": ingest_src, "mode": ingest_mode, "schema": ingest_schema}} if ingest_src else {}
            missing_env = proc.find_missing_env_from(store, loop.env_from)
            return {
                "loop": loop.name,
                "run": run_id,
                "status": "dry_run",
                "trigger": trigger,
                "argv": argv,
                **({"gate_argv": gate_argv} if gate_argv else {}),
                "window": {"start": win_start_iso, "end": started_iso},
                "env_keys": sorted(env),
                **({"schedule": ",".join(sched_labels)} if sched_labels else {}),
                **({"group": loop.group} if loop.group else {}),
                **({"view": loop.view} if loop.view else {}),
                **({"home": loop.home} if loop.home != "inherit" else {}),
                **({"network": True} if loop.network else {}),
                **({"missing_env_from": missing_env} if missing_env else {}),
                **ing,
            }

        t0, summary, err_msg, err_txt, recorded = time.monotonic(), {}, "", "", False
        init_seq = cursor_target_seq if trigger != "event" else 0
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
            proceed, code, run_stdin, err_txt = _run_gate_stage(
                store,
                loop,
                gate_argv,
                env=env,
                stdin_bytes=stdin_bytes,
                stop_event=stop_event,
                err_cb=err_cb,
                secret_vals=secret_vals,
            )
            out_bytes = b""
            if proceed:
                code, out_bytes, err_txt = proc.exec_argv(
                    argv,
                    cwd=store.root,
                    env=env,
                    timeout=timeout,
                    stdin_data=run_stdin,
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
            code, outcome, summary, err_msg = _resolve_cycle_outcome(
                store,
                loop,
                resolved_run,
                code,
                out_bytes,
                err_txt,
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
                outcome=outcome,
                err_msg=err_msg,
                stderr=err_txt,
                summary=summary,
                cursor_seq=cursor_target_seq,
                events_missed=eff_missed,
                trigger=trigger,
                schedule_keys=tuple(s.raw for s in schedules),
                secrets=secret_vals,
                cfg=active_cfg,
            )
            recorded = True
        finally:
            if not recorded:
                with suppress(Error, OSError):
                    t_end = now_utc(None if now is None else instant)
                    mark_unit_state(store, loop.name, status="stopped", updated=t_end, last_end=t_end)
    return {
        "loop": loop.name,
        "run": run_id,
        "status": outcome,
        "exit_code": code,
        "duration_ms": dur_ms,
        **({"events_missed": eff_missed} if eff_missed > 0 else {}),
        **({"error": err_msg} if err_msg else {}),
        **({"summary": summary} if summary else {}),
    }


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
