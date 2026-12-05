"""Orchestration of unified `loops:` with pure-Python event matching, due selection, and pooled batch execution."""

from __future__ import annotations

import threading
from collections import Counter
from collections.abc import Callable, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor
from concurrent.futures import wait as wait_futures
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from bf import config, cron, events, events_log, models, state
from bf.config import Config, LoopSpec
from bf.cron import ScheduleSpec, due_schedules
from bf.events import latest_event_seq
from bf.loop_exec import MAX_EVENT_RETRIES, execute_one_loop, merge_cursor, record_failure, record_run
from bf.loop_match import (
    EventsTuple as _Events,
)
from bf.loop_match import (
    event_debounce_remaining,
    match_event_where,
    pending_events,
)
from bf.models import BusyError, Error, InputError
from bf.proc import StopFlag
from bf.state import load_unit_state, save_unit_state
from bf.storage import Store, writer

__all__ = [
    "MAX_EVENT_RETRIES",
    "DueSnapshot",
    "event_debounce_remaining",
    "execute_one_loop",
    "match_event_where",
    "pending_events",
    "record_failure",
    "record_run",
    "run_loops",
    "select_due_loops",
    "select_due_with_snapshot",
    "select_failed_loops",
]

_CURSOR_FLUSH_STRIDE = 2000
_CURSOR_FLUSH_BYTES = events_log.COMPACT_BYTES // 4
type _DueItem = tuple[LoopSpec, str, list[dict[str, Any]], int | None, tuple[ScheduleSpec, ...], int]
type _LoadedLoop = tuple[str, LoopSpec, bool, dict[str, Any]]
type _EventSizes = tuple[int, ...]


@dataclass(frozen=True)
class DueSnapshot:
    """Reusable state/event snapshot loaded during `select_due_with_snapshot` to avoid duplicate `bf watch` disk scans."""

    states: dict[str, dict[str, Any]]
    latest_seq: int | None
    events: _Events | None
    cached_floor: int = 0


def _load_due_candidates(
    store: Store,
    cfg: Config,
    sched_now: datetime,
    exclude: frozenset[str],
    *,
    dry_run: bool,
    now: datetime | None,
) -> tuple[list[_LoadedLoop], dict[str, dict[str, Any]], list[dict[str, Any]], int, int | None]:
    latest_disk_seq: int | None = None
    first_disk_seq = 0
    failures: list[dict[str, Any]] = []
    loaded_states: dict[str, dict[str, Any]] = {}
    loaded_loops: list[_LoadedLoop] = []
    for name, loop in cfg.loops.items():
        if not loop.enabled or name in exclude:
            continue
        if loop.events and latest_disk_seq is None:
            first_disk_seq, latest_disk_seq = events.event_bounds(store)
        try:
            raw_doc = state.read_unit_state(store, name)
        except Error as err:
            if loop.mode == "daemon" or not (loop.schedules or loop.events):
                continue
            if dry_run:
                raise
            failures.append(record_failure(store, name, "state", err, now=now))
            continue
        default_seq = latest_disk_seq if (loop.events and latest_disk_seq is not None) else 0
        state_doc = raw_doc if raw_doc is not None else state.default_unit_state(name, event_seq=default_seq)
        loaded_states[name] = state_doc
        if loop.mode == "daemon" or not (loop.schedules or loop.events) or state.is_paused(state_doc, sched_now):
            continue
        loaded_loops.append((name, loop, raw_doc is not None, state_doc))
    return loaded_loops, loaded_states, failures, first_disk_seq, latest_disk_seq


def _prefetch_lag_events(
    store: Store, loaded_loops: list[_LoadedLoop], first_disk_seq: int, latest_disk_seq: int | None
) -> tuple[int, int | None, _Events | None, _EventSizes, int]:
    if latest_disk_seq is None:
        return first_disk_seq, None, None, (), 0
    max_cur = max((state.int_field(sd, "event_seq") for _, lp, _, sd in loaded_loops if lp.events), default=0)
    if max_cur > latest_disk_seq:
        fresh_first, fresh_seq = events.event_bounds(store)
        if fresh_seq > latest_disk_seq:
            first_disk_seq, latest_disk_seq = fresh_first, fresh_seq
    if latest_disk_seq <= 0:
        return first_disk_seq, latest_disk_seq, None, (), 0
    lag_floors = [
        0 if (cur := state.int_field(sd, "event_seq")) > latest_disk_seq else cur
        for _, lp, _, sd in loaded_loops
        if lp.events and state.int_field(sd, "event_seq") != latest_disk_seq
    ]
    if not lag_floors:
        return first_disk_seq, latest_disk_seq, None, (), 0
    cached_floor = min(lag_floors)
    evs, latest, first, sizes = events_log.read_events_window(store, after_seq=cached_floor)
    return first_disk_seq, latest_disk_seq, (evs, latest, first), tuple(sizes), cached_floor


def _skipped_event_bytes(cached_events: _Events | None, cached_sizes: _EventSizes, cur_seq: int) -> int:
    if cached_events is None or not cached_sizes:
        return 0
    return sum(sz for ev, sz in zip(cached_events[0], cached_sizes, strict=False) if int(ev.get("seq") or 0) > cur_seq)


def _evaluate_loop_events(
    store: Store,
    name: str,
    loop: LoopSpec,
    has_state: bool,
    state_doc: dict[str, Any],
    sched_now: datetime,
    first_disk_seq: int,
    latest_disk_seq: int | None,
    cached_events: _Events | None,
    cached_sizes: _EventSizes,
    cached_floor: int,
) -> tuple[list[dict[str, Any]], int | None, bool, bool, int, _Events | None, _EventSizes, int]:
    if not loop.events:
        return [], None, False, False, 0, cached_events, cached_sizes, cached_floor
    assert latest_disk_seq is not None  # noqa: S101
    cur_seq = state.int_field(state_doc, "event_seq")
    matched_evs: list[dict[str, Any]] = []
    target_seq: int | None = latest_disk_seq
    if cur_seq != latest_disk_seq and latest_disk_seq > 0:
        need_floor = 0 if cur_seq > latest_disk_seq else cur_seq
        if cached_events is None or need_floor < cached_floor:
            cached_floor = need_floor
            evs, latest, first, sizes = events_log.read_events_window(store, after_seq=cached_floor)
            cached_events, cached_sizes = (evs, latest, first), tuple(sizes)
        matched_evs, target_seq = pending_events(store, cur_seq, loop.events, self_name=name, events_data=cached_events)
    eff_first = cached_events[2] if cached_events is not None else first_disk_seq
    live_missed = (eff_first - 1) - cur_seq if (has_state and eff_first > 1 and cur_seq < eff_first - 1) else 0
    ev_blocked = bool(matched_evs and cron.event_backoff_remaining(state_doc, sched_now) > 0)
    debounced = bool(
        matched_evs
        and not ev_blocked
        and event_debounce_remaining(matched_evs, loop.events, sched_now, self_name=name) > 0
    )
    return matched_evs, target_seq, debounced, ev_blocked, live_missed, cached_events, cached_sizes, cached_floor


def _commit_cursor_updates(
    store: Store,
    init_cursors: list[tuple[str, int]],
    advance_cursors: list[tuple[str, int, int]],
    loaded_states: dict[str, dict[str, Any]],
) -> None:
    missed_logs: list[tuple[str, int]] = []
    with writer(store):
        disk_seq = latest_event_seq(store)
        wrote_any = False
        for init_name, init_seq in init_cursors:
            if not state.has_unit_state(store, init_name):
                new_doc = state.default_unit_state(init_name, event_seq=min(init_seq, disk_seq))
                save_unit_state(store, new_doc, locked=True, durable=False)
                loaded_states[init_name] = new_doc
                wrote_any = True
        for cursor_name, cursor_seq, gap_missed in advance_cursors:
            with suppress(Error):
                latest = load_unit_state(store, cursor_name)
                stored = state.int_field(latest, "event_seq")
                if (nxt := merge_cursor(stored, cursor_seq, disk_seq)) != stored:
                    next_pending = state.int_field(latest, "pending_events_missed") + gap_missed
                    upd_doc = {**latest, "event_seq": nxt, "pending_events_missed": next_pending}
                    save_unit_state(store, upd_doc, locked=True, durable=False)
                    loaded_states[cursor_name] = upd_doc
                    wrote_any = True
                    if gap_missed > 0:
                        missed_logs.append((cursor_name, gap_missed))
        if wrote_any:
            store.sync_dirs([".bf/state"])
    for log_name, gap_n in missed_logs:
        with suppress(Error, OSError):
            store.append_log(
                log_name, models.log_line("loop.events_missed", severity="WARN", loop=log_name, events_missed=gap_n)
            )


def select_due_with_snapshot(
    store: Store,
    cfg: Config,
    *,
    sched_now: datetime,
    exclude: frozenset[str] = frozenset(),
    dry_run: bool = False,
    now: datetime | None = None,
) -> tuple[list[_DueItem], list[dict[str, Any]], DueSnapshot]:
    """Promote due timers, select enabled due/event cycle loops, and return the loaded state/event snapshot."""
    if not dry_run:
        with suppress(Error, OSError):
            events.promote_due_timers(store, now=sched_now)
    loaded_loops, loaded_states, failures, first_disk_seq, latest_disk_seq = _load_due_candidates(
        store, cfg, sched_now, exclude, dry_run=dry_run, now=now
    )
    first_disk_seq, latest_disk_seq, cached_events, cached_sizes, cached_floor = _prefetch_lag_events(
        store, loaded_loops, first_disk_seq, latest_disk_seq
    )

    selected_events: list[_DueItem] = []
    selected_scheds: list[_DueItem] = []
    advance_cursors: list[tuple[str, int, int]] = []
    init_cursors: list[tuple[str, int]] = []
    for name, loop, has_state, state_doc in loaded_loops:
        cur_seq = state.int_field(state_doc, "event_seq")
        pending_missed = state.int_field(state_doc, "pending_events_missed")
        matched_evs, target_seq, debounced, ev_blocked, live_missed, cached_events, cached_sizes, cached_floor = (
            _evaluate_loop_events(
                store,
                name,
                loop,
                has_state,
                state_doc,
                sched_now,
                first_disk_seq,
                latest_disk_seq,
                cached_events,
                cached_sizes,
                cached_floor,
            )
        )
        total_missed = pending_missed + live_missed
        if loop.events and not has_state and target_seq is not None:
            init_cursors.append((name, target_seq))
        if matched_evs and not ev_blocked and not debounced:
            selected_events.append((loop, "event", matched_evs, target_seq, (), total_missed))
        elif matched_scheds := due_schedules(loop, state_doc, sched_now, tz_name=cfg.timezone):
            sched_cursor = None if (debounced or ev_blocked) else target_seq
            selected_scheds.append(
                (loop, "schedule", [], sched_cursor, matched_scheds, total_missed if sched_cursor is not None else 0)
            )
        elif (
            has_state
            and target_seq is not None
            and target_seq != cur_seq
            and not debounced
            and not ev_blocked
            and (
                live_missed > 0
                or cur_seq > target_seq
                or (target_seq - cur_seq) >= _CURSOR_FLUSH_STRIDE
                or _skipped_event_bytes(cached_events, cached_sizes, cur_seq) >= _CURSOR_FLUSH_BYTES
            )
        ):
            advance_cursors.append((name, target_seq, live_missed))

    if (advance_cursors or init_cursors) and not dry_run:
        _commit_cursor_updates(store, init_cursors, advance_cursors, loaded_states)
    return (
        [*selected_events, *selected_scheds],
        failures,
        DueSnapshot(loaded_states, latest_disk_seq, cached_events, cached_floor),
    )


def select_due_loops(
    store: Store,
    cfg: Config,
    *,
    sched_now: datetime,
    exclude: frozenset[str] = frozenset(),
    dry_run: bool = False,
    now: datetime | None = None,
) -> tuple[list[_DueItem], list[dict[str, Any]]]:
    """Promote due timers and select enabled unpaused due/event cycle loops, prioritizing events ahead of schedules."""
    selected, failures, _ = select_due_with_snapshot(
        store, cfg, sched_now=sched_now, exclude=exclude, dry_run=dry_run, now=now
    )
    return selected, failures


def select_failed_loops(
    store: Store,
    cfg: Config,
    *,
    sched_now: datetime,
    dry_run: bool,
    now: datetime | None,
    scheduled_only: bool = False,
) -> tuple[list[_DueItem], list[dict[str, Any]]]:
    selected: list[_DueItem] = []
    failures: list[dict[str, Any]] = []
    for name, loop in cfg.loops.items():
        if not loop.enabled or loop.mode == "daemon" or (loop.events and not loop.schedules):
            continue
        if scheduled_only and not loop.schedules:
            continue
        try:
            raw_doc = state.read_unit_state(store, name)
        except Error as err:
            if dry_run:
                raise
            failures.append(record_failure(store, name, "state", err, now=now))
            continue
        if raw_doc is None or state.is_paused(raw_doc, sched_now):
            continue
        if raw_doc.get("status") == "failed":
            if loop.schedules:
                matched_scheds = due_schedules(
                    loop, raw_doc, sched_now, tz_name=cfg.timezone, ignore_backoff=True
                ) or tuple(loop.schedules)
                selected.append((loop, "schedule", [], None, matched_scheds, 0))
            else:
                selected.append((loop, "manual", [], None, (), 0))
    return selected, failures


def _select_run_targets(
    store: Store,
    cfg: Config,
    names: Sequence[str],
    *,
    due_only: bool,
    all_loops: bool,
    failed_only: bool,
    extra_args: Sequence[str],
    has_passthrough: bool,
    dry_run: bool,
    sched_now: datetime,
    now: datetime | None,
) -> tuple[list[_DueItem], list[dict[str, Any]]]:
    if due_only:
        return select_due_loops(store, cfg, sched_now=sched_now, dry_run=dry_run, now=now)
    if failed_only:
        return select_failed_loops(store, cfg, sched_now=sched_now, dry_run=dry_run, now=now)
    if all_loops:
        return [(lp, "manual", [], None, (), 0) for lp in cfg.loops.values() if lp.enabled and lp.mode != "daemon"], []
    matched_names = config.expand_loop_selectors(cfg, names)
    if (extra_args or has_passthrough) and len(matched_names) > 1:
        raise InputError("passthrough -- arguments require a single loop")
    return [(cfg.loops[n], "manual", [], None, (), 0) for n in matched_names], []


def _run_pooled_items(
    selected: list[_DueItem],
    cfg: Config,
    run_item: Callable[..., dict[str, Any]],
    stop_event: StopFlag | None,
) -> list[dict[str, Any]]:
    pools_map, total_cap = cfg.effective_pools(), cfg.total_concurrency()
    local_stop: StopFlag = stop_event or threading.Event()
    pool = ThreadPoolExecutor(max_workers=min(total_cap, len(selected)))
    pending_items: list[tuple[int, _DueItem]] = list(enumerate(selected))
    active_futs: dict[Future[dict[str, Any]], tuple[int, str]] = {}
    pool_counts: Counter[str] = Counter()
    ordered_out: dict[int, dict[str, Any]] = {}
    try:
        while pending_items or active_futs:
            next_pending: list[tuple[int, _DueItem]] = []
            for idx_i, item in pending_items:
                if local_stop.is_set():
                    ordered_out[idx_i] = run_item(item, stop=local_stop)
                    continue
                p_name = item[0].pool
                p_cap = pools_map.get(p_name, cfg.concurrency)
                if pool_counts[p_name] < p_cap and len(active_futs) < total_cap:
                    pool_counts[p_name] += 1
                    active_futs[pool.submit(run_item, item, stop=local_stop)] = (idx_i, p_name)
                else:
                    next_pending.append((idx_i, item))
            pending_items = next_pending
            if not active_futs:
                break
            done, _ = wait_futures(active_futs, return_when=FIRST_COMPLETED)
            for fut in done:
                idx_i, p_name = active_futs.pop(fut)
                pool_counts[p_name] -= 1
                ordered_out[idx_i] = fut.result()
    except BaseException:
        local_stop.set()
        pool.shutdown(wait=True, cancel_futures=True)
        raise
    pool.shutdown(wait=True)
    return [ordered_out[i] for i in sorted(ordered_out)]


def _run_selected_item(
    store: Store,
    cfg: Config,
    item: _DueItem,
    *,
    due_only: bool,
    multi_batch: bool,
    extra_args: Sequence[str],
    dry_run: bool,
    now: datetime | None,
    stop: StopFlag | None,
    term_event: StopFlag | None,
) -> dict[str, Any]:
    loop, trig, evs, seq_target, scheds, missed = item
    if stop is not None and stop.is_set():
        stop_code = 143 if (term_event is not None and term_event.is_set()) else 130
        return {"loop": loop.name, "status": "stopped", "exit_code": stop_code, "duration_ms": 0}
    try:
        return execute_one_loop(
            store,
            loop,
            trigger=trig,
            events=evs,
            events_missed=missed,
            cursor_target_seq=seq_target,
            schedules=scheds,
            extra_args=extra_args,
            dry_run=dry_run,
            now=now,
            stop_event=stop,
            term_event=term_event,
            base_env=cfg.env,
        )
    except BusyError as err:
        if due_only:
            return {"loop": loop.name, "status": "busy", "exit_code": 0, "duration_ms": 0, "error": str(err)}
        if multi_batch and not dry_run:
            return {"loop": loop.name, "status": "failed", "exit_code": 1, "duration_ms": 0, "error": str(err)}
        raise
    except models.FAILURES as err:
        if not multi_batch or dry_run:
            raise
        return record_failure(store, loop.name, trig, err, now=now)


def run_loops(
    store: Store,
    names: Sequence[str] = (),
    *,
    due_only: bool = False,
    all_loops: bool = False,
    failed_only: bool = False,
    extra_args: Sequence[str] = (),
    has_passthrough: bool = False,
    dry_run: bool = False,
    now: datetime | None = None,
    stop_event: StopFlag | None = None,
    term_event: StopFlag | None = None,
) -> dict[str, Any]:
    """Run selected, glob-matched, `--all`, `--due`, or `--failed` cycle loops (never mutates notes implicitly)."""
    if bool(names) + bool(due_only) + bool(all_loops) + bool(failed_only) != 1:
        raise InputError("specify loop names/patterns, --due, --all, or --failed (mutually exclusive)")
    if (extra_args or has_passthrough) and (due_only or all_loops or failed_only):
        raise InputError("passthrough -- arguments require a single loop")
    cfg, sched_now = config.load(store), datetime.now(UTC) if now is None else now.astimezone(UTC)
    selected, pre_fails = _select_run_targets(
        store,
        cfg,
        names,
        due_only=due_only,
        all_loops=all_loops,
        failed_only=failed_only,
        extra_args=extra_args,
        has_passthrough=has_passthrough,
        dry_run=dry_run,
        sched_now=sched_now,
        now=now,
    )
    results: list[dict[str, Any]] = list(pre_fails)
    multi_batch = due_only or all_loops or failed_only or len(selected) > 1

    def run_item(item: _DueItem, *, stop: StopFlag | None = stop_event) -> dict[str, Any]:
        return _run_selected_item(
            store,
            cfg,
            item,
            due_only=due_only,
            multi_batch=multi_batch,
            extra_args=extra_args,
            dry_run=dry_run,
            now=now,
            stop=stop,
            term_event=term_event,
        )

    if (due_only or failed_only) and not dry_run and len(selected) > 1 and cfg.total_concurrency() > 1:
        results.extend(_run_pooled_items(selected, cfg, run_item, stop_event))
    else:
        for item in selected:
            if stop_event is not None and stop_event.is_set():
                break
            results.append(run_item(item))

    interrupted = bool(stop_event is not None and stop_event.is_set())
    ok_all = (not interrupted) and all(r["status"] in {"ok", "dry_run", "busy"} for r in results)
    return {"brain": cfg.name, "ok": ok_all, "dry_run": dry_run, "ran": len(results), "results": results}
