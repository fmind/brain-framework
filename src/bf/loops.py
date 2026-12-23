"""Orchestration of unified `loops:` with pure-Python event matching, due selection, due delays, and pooled execution."""

from __future__ import annotations

import threading
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor
from concurrent.futures import wait as wait_futures
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from bf import config, cron, events, models, state, timers
from bf.config import Config, EventMatch, LoopSpec
from bf.cron import due_schedules
from bf.loop_exec import DueItem, execute_one_loop, merge_cursor, record_failure
from bf.models import BusyError, Error, InputError
from bf.proc import StopFlag
from bf.state import load_unit_state, save_unit_state
from bf.storage import Store, writer

type EventsTuple = tuple[list[dict[str, Any]], int, int]
type _LoadedLoop = tuple[str, LoopSpec, bool, dict[str, Any]]
type _EventSizes = tuple[int, ...]

_CURSOR_FLUSH_STRIDE = 2000
_CURSOR_FLUSH_BYTES = events.COMPACT_BYTES // 4


@dataclass(frozen=True, slots=True)
class DueSnapshot:
    """Reusable state/event snapshot loaded during `select_due_with_snapshot` to avoid duplicate `bf watch` disk scans."""

    states: dict[str, dict[str, Any]]
    latest_seq: int | None
    events: EventsTuple | None
    cached_floor: int = 0


def has_pool_capacity(
    pool_name: str,
    pool_counts: Mapping[str, int],
    pools_map: Mapping[str, int],
    default_cap: int,
    active_total: int,
    total_cap: int,
) -> bool:
    """Return True when both `pool_name` and the aggregate worker pool have a free slot."""
    return pool_counts.get(pool_name, 0) < pools_map.get(pool_name, default_cap) and active_total < total_cap


def _resolve_dot_path(obj: Mapping[str, Any], path: str) -> tuple[bool, Any]:
    cur: Any = obj
    for part in path.split("."):
        if isinstance(cur, Mapping) and part in cur:
            cur = cur[part]
        else:
            return False, None
    return True, cur


def _scalar_eq(actual: Any, expected: Any) -> bool:
    if isinstance(actual, bool) or isinstance(expected, bool):
        return bool(type(actual) is type(expected) and actual == expected)
    return bool(actual == expected)


def match_event_where(ev: Mapping[str, Any], where: Mapping[str, Any]) -> bool:
    """Evaluate declarative dot-path predicates (`exact`, `{in}`, `{exists}`, `{prefix}`) against one event."""
    for path_key, pred in where.items():
        found, val = _resolve_dot_path(ev, path_key)
        if isinstance(pred, Mapping):
            if "exists" in pred:
                if bool(pred["exists"]) != found:
                    return False
            elif "in" in pred:
                if not found or not any(_scalar_eq(val, cand) for cand in pred["in"]):
                    return False
            elif "prefix" in pred and (
                not found or not isinstance(val, str) or not val.startswith(str(pred["prefix"]))
            ):
                return False
        elif not found or not _scalar_eq(val, pred):
            return False
    return True


def rule_matches(ev: Mapping[str, Any], rule: EventMatch, *, self_name: str = "") -> bool:
    """Return True if event `ev` matches subscription `rule`, skipping self-loop lifecycle echo."""
    if (
        self_name
        and not rule.source
        and ev.get("source") == self_name
        and ev.get("kind") in {"loop.succeeded", "loop.failed"}
    ):
        return False
    if rule.kind and ev.get("kind") != rule.kind:
        return False
    if rule.source and ev.get("source") != rule.source:
        return False
    return not rule.where or match_event_where(ev, rule.where)


def _rule_active_wait(rule: EventMatch, now: datetime, tz_name: str) -> float:
    if rule.active_hours is None:
        return 0.0
    with suppress(ValueError, KeyError, TypeError):
        return cron.active_hours_delay(rule.active_hours, now, cron.resolve_tz(tz_name))
    return 0.0


def _rule_cooldown_wait(rule: EventMatch, utc_now: datetime, last_ok_dt: datetime | None) -> float:
    if rule.cooldown <= 0 or last_ok_dt is None:
        return 0.0
    return max(0.0, rule.cooldown - (utc_now - last_ok_dt).total_seconds())


def event_debounce_remaining(
    matched_evs: Sequence[Mapping[str, Any]],
    rules: Sequence[EventMatch],
    now: datetime,
    *,
    self_name: str = "",
    tz_name: str = "UTC",
    last_event_ok: str = "",
) -> float:
    """Return earliest remaining debounce, cooldown, or active-hours deferral seconds across matched rules (`0.0` when ready)."""
    if not matched_evs or not rules:
        return 0.0
    by_group: dict[tuple[int, float], list[datetime]] = {}
    utc_now = now.astimezone(UTC)
    last_ok_dt = models.parse_iso_utc(last_event_ok) if last_event_ok else None
    for ev in matched_evs:
        matching_rules = [r for r in rules if rule_matches(ev, r, self_name=self_name)]
        if not matching_rules:
            continue
        # Pick the soonest matching rule (e.g. an urgent 24/7 rule beats a quiet-hours or cooled-down rule).
        best_win, best_deb = min(
            (max(_rule_active_wait(r, now, tz_name), _rule_cooldown_wait(r, utc_now, last_ok_dt)), r.debounce)
            for r in matching_rules
        )
        if best_win <= 0.0 and best_deb <= 0:
            return 0.0
        dt = models.parse_iso_utc(str(ev.get("time") or "")) or utc_now
        by_group.setdefault((best_deb, best_win), []).append(dt.astimezone(UTC))
    if not by_group:
        return 0.0
    waits: list[float] = []
    for (deb, win_wait), times in by_group.items():
        deb_wait = 0.0
        if deb > 0:
            first_dt, last_dt = min(times), max(times)
            ready_at = min(last_dt + timedelta(seconds=deb), first_dt + timedelta(seconds=min(deb * 4, 3600)))
            deb_wait = min(float(deb), max(0.0, (ready_at - utc_now).total_seconds()))
        waits.append(max(deb_wait, win_wait))
    return min(waits)


def min_lag_floor(cursors: Iterable[int], latest_seq: int) -> int | None:
    """Return lowest `after_seq` needed to cover all lagging event cursors, or `None` when none lag."""
    if latest_seq <= 0:
        return None
    floors = [0 if cur > latest_seq else cur for cur in cursors if cur != latest_seq]
    return min(floors) if floors else None


def pending_events(
    store: Store,
    last_seq: int,
    rules: Sequence[EventMatch],
    *,
    self_name: str = "",
    events_data: EventsTuple | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Return `(matching_events, latest_seq)` since `last_seq` from `.bf/state/events.jsonl` in pure Python."""
    if not rules:
        return [], 0
    if events_data is not None:
        all_evs, latest, _ = events_data
        floor = 0 if (latest and last_seq > latest) else last_seq
        cands = [ev for ev in all_evs if int(ev["seq"]) > floor]
    else:
        cands, latest = events.read_events(store, after_seq=last_seq)
    if not cands:
        return [], latest
    return [ev for ev in cands if any(rule_matches(ev, rule, self_name=self_name) for rule in rules)], latest


def _read_candidate_state(
    store: Store,
    name: str,
    loop: LoopSpec,
    latest_disk_seq: int | None,
    snapshot: DueSnapshot | None,
    *,
    dry_run: bool,
    record_errors: bool,
    now: datetime | None,
    failures: list[dict[str, Any]],
) -> tuple[bool, dict[str, Any]] | None:
    if snapshot is not None and name in snapshot.states:
        return True, snapshot.states[name]
    try:
        raw_doc = state.read_unit_state(store, name)
    except Error as err:
        if not record_errors or loop.mode == "daemon" or not (loop.schedules or loop.events):
            return None
        if dry_run:
            raise
        failures.append(record_failure(store, name, "state", err, now=now))
        return None
    default_seq = latest_disk_seq if (loop.events and latest_disk_seq is not None) else 0
    return raw_doc is not None, (
        raw_doc if raw_doc is not None else state.default_unit_state(name, event_seq=default_seq)
    )


def _load_due_candidates(
    store: Store,
    cfg: Config,
    sched_now: datetime,
    exclude: frozenset[str],
    *,
    dry_run: bool = False,
    now: datetime | None = None,
    snapshot: DueSnapshot | None = None,
    record_errors: bool = True,
) -> tuple[list[_LoadedLoop], dict[str, dict[str, Any]], list[dict[str, Any]], int, int | None, float | None]:
    latest_disk_seq: int | None = snapshot.latest_seq if snapshot is not None else None
    first_disk_seq = 0
    failures: list[dict[str, Any]] = []
    loaded_states: dict[str, dict[str, Any]] = {}
    loaded_loops: list[_LoadedLoop] = []
    min_pause: float | None = None
    for name, loop in cfg.loops.items():
        if not loop.enabled or name in exclude:
            continue
        if loop.events and latest_disk_seq is None:
            first_disk_seq, latest_disk_seq = events.event_bounds(store)
        loaded = _read_candidate_state(
            store,
            name,
            loop,
            latest_disk_seq,
            snapshot,
            dry_run=dry_run,
            record_errors=record_errors,
            now=now,
            failures=failures,
        )
        if loaded is None:
            continue
        has_state, state_doc = loaded
        loaded_states[name] = state_doc
        if state.is_paused(state_doc, sched_now):
            if (p_rem := state.pause_remaining(state_doc, sched_now)) is not None:
                min_pause = p_rem if min_pause is None else min(min_pause, p_rem)
            continue
        if loop.mode == "daemon" or not (loop.schedules or loop.events):
            continue
        loaded_loops.append((name, loop, has_state, state_doc))
    return loaded_loops, loaded_states, failures, first_disk_seq, latest_disk_seq, min_pause


def _prefetch_lag_events(
    store: Store, loaded_loops: list[_LoadedLoop], first_disk_seq: int, latest_disk_seq: int | None
) -> tuple[int, int | None, EventsTuple | None, _EventSizes, int]:
    if latest_disk_seq is None:
        return first_disk_seq, None, None, (), 0
    max_cur = max((state.int_field(sd, "event_seq") for _, lp, _, sd in loaded_loops if lp.events), default=0)
    if max_cur > latest_disk_seq:
        fresh_first, fresh_seq = events.event_bounds(store)
        if fresh_seq > latest_disk_seq:
            first_disk_seq, latest_disk_seq = fresh_first, fresh_seq
    if (
        cached_floor := min_lag_floor(
            (state.int_field(sd, "event_seq") for _, lp, _, sd in loaded_loops if lp.events), latest_disk_seq
        )
    ) is None:
        return first_disk_seq, latest_disk_seq, None, (), 0
    evs, latest, first, sizes = events.read_events_window(store, after_seq=cached_floor)
    return first_disk_seq, latest_disk_seq, (evs, latest, first), tuple(sizes), cached_floor


def _skipped_event_bytes(cached_events: EventsTuple | None, cached_sizes: _EventSizes, cur_seq: int) -> int:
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
    cached_events: EventsTuple | None,
    *,
    tz_name: str = "UTC",
) -> tuple[list[dict[str, Any]], int | None, float, int]:
    if not loop.events or latest_disk_seq is None:
        return [], None, 0.0, 0
    cur_seq = state.int_field(state_doc, "event_seq")
    matched_evs: list[dict[str, Any]] = []
    target_seq: int | None = latest_disk_seq
    if cur_seq != latest_disk_seq and latest_disk_seq > 0:
        matched_evs, target_seq = pending_events(store, cur_seq, loop.events, self_name=name, events_data=cached_events)
    eff_first = cached_events[2] if cached_events is not None else first_disk_seq
    live_missed = (eff_first - 1) - cur_seq if (has_state and eff_first > 1 and cur_seq < eff_first - 1) else 0
    if not matched_evs:
        return matched_evs, target_seq, 0.0, live_missed
    ev_wait = cron.event_backoff_remaining(state_doc, sched_now)
    if ev_wait <= 0:
        ev_wait = event_debounce_remaining(
            matched_evs,
            loop.events,
            sched_now,
            self_name=name,
            tz_name=tz_name,
            last_event_ok=str(state_doc.get("last_event_ok") or ""),
        )
    return matched_evs, target_seq, ev_wait, live_missed


def _commit_cursor_updates(
    store: Store,
    init_cursors: list[tuple[str, int]],
    advance_cursors: list[tuple[str, int]],
    loaded_states: dict[str, dict[str, Any]],
) -> None:
    missed_logs: list[tuple[str, int]] = []
    with writer(store):
        first_seq, disk_seq = events.event_bounds(store)
        wrote_any = False
        for init_name, init_seq in init_cursors:
            if not state.has_unit_state(store, init_name):
                new_doc = state.default_unit_state(init_name, event_seq=min(init_seq, disk_seq))
                save_unit_state(store, new_doc, locked=True, durable=True, sync_dir=False)
                loaded_states[init_name] = new_doc
                wrote_any = True
        for cursor_name, cursor_seq in advance_cursors:
            with suppress(Error):
                latest = load_unit_state(store, cursor_name)
                stored = state.int_field(latest, "event_seq")
                if (nxt := merge_cursor(stored, cursor_seq, disk_seq)) != stored:
                    actual_missed = max(0, min(nxt, first_seq - 1) - stored) if (first_seq > 1 and nxt > stored) else 0
                    next_pending = state.int_field(latest, "pending_events_missed") + actual_missed
                    upd_doc = {**latest, "event_seq": nxt, "pending_events_missed": next_pending}
                    save_unit_state(store, upd_doc, locked=True, durable=True, sync_dir=False)
                    loaded_states[cursor_name] = upd_doc
                    wrote_any = True
                    if actual_missed > 0:
                        missed_logs.append((cursor_name, actual_missed))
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
    group: str = "",
) -> tuple[list[DueItem], list[dict[str, Any]], DueSnapshot]:
    """Select enabled due/event cycle loops and return the loaded state/event snapshot."""
    if not dry_run:
        timers.flush_due(store, now=sched_now)
    loaded_loops, loaded_states, failures, first_disk_seq, latest_disk_seq, _ = _load_due_candidates(
        store, cfg, sched_now, exclude, dry_run=dry_run, now=now
    )
    if group:
        loaded_loops = [entry for entry in loaded_loops if entry[1].group == group]
    first_disk_seq, latest_disk_seq, cached_events, cached_sizes, cached_floor = _prefetch_lag_events(
        store, loaded_loops, first_disk_seq, latest_disk_seq
    )

    selected_events: list[DueItem] = []
    selected_scheds: list[DueItem] = []
    advance_cursors: list[tuple[str, int]] = []
    init_cursors: list[tuple[str, int]] = []
    for name, loop, has_state, state_doc in loaded_loops:
        cur_seq = state.int_field(state_doc, "event_seq")
        pending_missed = state.int_field(state_doc, "pending_events_missed")
        matched_evs, target_seq, ev_wait, live_missed = _evaluate_loop_events(
            store,
            name,
            loop,
            has_state,
            state_doc,
            sched_now,
            first_disk_seq,
            latest_disk_seq,
            cached_events,
            tz_name=cfg.timezone,
        )
        deferred = ev_wait > 0
        total_missed = pending_missed + live_missed
        if loop.events and not has_state and target_seq is not None:
            init_cursors.append((name, target_seq))
        if matched_evs and not deferred:
            selected_events.append(DueItem(loop, "event", matched_evs, target_seq, (), total_missed))
        elif matched_scheds := due_schedules(loop, state_doc, sched_now, tz_name=cfg.timezone):
            sched_cursor = None if deferred else target_seq
            selected_scheds.append(
                DueItem(
                    loop, "schedule", (), sched_cursor, matched_scheds, total_missed if sched_cursor is not None else 0
                )
            )
        elif (
            has_state
            and target_seq is not None
            and target_seq != cur_seq
            and not deferred
            and (
                live_missed > 0
                or cur_seq > target_seq
                or (target_seq - cur_seq) >= _CURSOR_FLUSH_STRIDE
                or _skipped_event_bytes(cached_events, cached_sizes, cur_seq) >= _CURSOR_FLUSH_BYTES
            )
        ):
            advance_cursors.append((name, target_seq))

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
    group: str = "",
) -> tuple[list[DueItem], list[dict[str, Any]]]:
    """Select enabled unpaused due/event cycle loops, prioritizing events ahead of schedules."""
    selected, failures, _ = select_due_with_snapshot(
        store, cfg, sched_now=sched_now, exclude=exclude, dry_run=dry_run, now=now, group=group
    )
    return selected, failures


def next_due_delay(
    store: Store,
    cfg: Config,
    now: datetime,
    *,
    exclude: frozenset[str] = frozenset(),
    max_wait: float = 60.0,
    snapshot: DueSnapshot | None = None,
) -> float:
    """Compute seconds until the earliest next schedule, debounce, event backoff, or pause expiry."""
    active_loops, _, _, first_seq, latest_seq, min_pause = _load_due_candidates(
        store, cfg, now, exclude, snapshot=snapshot, record_errors=False
    )
    soonest = max_wait if min_pause is None else min(max_wait, min_pause)
    if (timer_wait := timers.next_fire_delay(store, now)) is not None:
        soonest = min(soonest, timer_wait)
    cached_events: EventsTuple | None = snapshot.events if snapshot is not None else None
    if (
        latest_seq is not None
        and (
            need_floor := min_lag_floor(
                (state.int_field(doc, "event_seq") for _, lp, _, doc in active_loops if lp.events), latest_seq
            )
        )
        is not None
        and (cached_events is None or (snapshot is not None and need_floor < snapshot.cached_floor))
    ):
        cached_events = events.read_events_meta(store, after_seq=need_floor)

    for name, loop, has_state, state_doc in active_loops:
        if (rem := cron.next_schedule_delay(loop, state_doc, now, tz_name=cfg.timezone)) is not None:
            soonest = min(soonest, rem)
        if loop.events and latest_seq is not None:
            matched_evs, _, ev_wait, _ = _evaluate_loop_events(
                store, name, loop, has_state, state_doc, now, first_seq, latest_seq, cached_events, tz_name=cfg.timezone
            )
            if matched_evs:
                soonest = min(soonest, max(0.5, ev_wait))
    return max(0.5, min(soonest, max_wait))


def select_failed_loops(
    store: Store,
    cfg: Config,
    *,
    sched_now: datetime,
    dry_run: bool,
    now: datetime | None,
    scheduled_only: bool = False,
    group: str = "",
    snapshot: DueSnapshot | None = None,
) -> tuple[list[DueItem], list[dict[str, Any]]]:
    selected: list[DueItem] = []
    failures: list[dict[str, Any]] = []
    for name, loop in cfg.loops.items():
        if not loop.enabled or loop.mode == "daemon" or (group and loop.group != group):
            continue
        if scheduled_only and not loop.schedules:
            continue
        if snapshot is not None:
            raw_doc = snapshot.states.get(name)
        else:
            try:
                raw_doc = state.read_unit_state(store, name)
            except Error as err:
                if dry_run:
                    raise
                failures.append(record_failure(store, name, "state", err, now=now))
                continue
        if raw_doc is None or state.is_paused(raw_doc, sched_now):
            continue
        st_val = raw_doc.get("status")
        if st_val == "failed" and loop.events and not loop.schedules:
            continue
        if st_val in {"failed", "deferred"}:
            if loop.schedules:
                matched_scheds = due_schedules(
                    loop, raw_doc, sched_now, tz_name=cfg.timezone, ignore_backoff=True
                ) or tuple(loop.schedules)
                selected.append(DueItem(loop, "schedule", schedules=matched_scheds))
            else:
                selected.append(DueItem(loop))
    return selected, failures


def _select_run_targets(
    store: Store,
    cfg: Config,
    names: Sequence[str],
    *,
    group: str,
    due_only: bool,
    all_loops: bool,
    failed_only: bool,
    dry_run: bool,
    sched_now: datetime,
    now: datetime | None,
) -> tuple[list[DueItem], list[dict[str, Any]]]:
    if group:
        config.loops_in_group(cfg, group)
    if due_only:
        return select_due_loops(store, cfg, sched_now=sched_now, dry_run=dry_run, now=now, group=group)
    if failed_only:
        return select_failed_loops(store, cfg, sched_now=sched_now, dry_run=dry_run, now=now, group=group)
    if all_loops:
        return [DueItem(lp) for lp in cfg.loops.values() if lp.enabled and lp.mode != "daemon"], []
    if group:
        return [DueItem(cfg.loops[n]) for n in config.loops_in_group(cfg, group)], []
    return [DueItem(cfg.loops[n]) for n in config.expand_loop_selectors(cfg, names)], []


def _run_pooled_items(
    selected: list[DueItem],
    cfg: Config,
    run_item: Callable[..., dict[str, Any]],
    stop_event: StopFlag | None,
) -> list[dict[str, Any]]:
    pools_map, total_cap = cfg.effective_pools(), cfg.total_concurrency()
    local_stop: StopFlag = stop_event or threading.Event()
    pool = ThreadPoolExecutor(max_workers=min(total_cap, len(selected)))
    pending_items: list[tuple[int, DueItem]] = list(enumerate(selected))
    active_futs: dict[Future[dict[str, Any]], tuple[int, str]] = {}
    pool_counts: Counter[str] = Counter()
    ordered_out: dict[int, dict[str, Any]] = {}
    try:
        while pending_items or active_futs:
            next_pending: list[tuple[int, DueItem]] = []
            for idx_i, item in pending_items:
                if local_stop.is_set():
                    ordered_out[idx_i] = run_item(item, stop=local_stop)
                    continue
                p_name = item.loop.pool
                if has_pool_capacity(p_name, pool_counts, pools_map, cfg.concurrency, len(active_futs), total_cap):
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
    item: DueItem,
    *,
    due_only: bool,
    multi_batch: bool,
    extra_args: Sequence[str],
    dry_run: bool,
    now: datetime | None,
    stop: StopFlag | None,
    term_event: StopFlag | None,
) -> dict[str, Any]:
    if stop is not None and stop.is_set():
        stop_code = 143 if (term_event is not None and term_event.is_set()) else 130
        return {"loop": item.loop.name, "status": "stopped", "exit_code": stop_code, "duration_ms": 0}
    try:
        return execute_one_loop(
            store,
            item,
            extra_args=extra_args,
            dry_run=dry_run,
            now=now,
            stop_event=stop,
            term_event=term_event,
            cfg=cfg,
        )
    except BusyError as err:
        if due_only:
            return {"loop": item.loop.name, "status": "busy", "exit_code": 0, "duration_ms": 0, "error": str(err)}
        if multi_batch and not dry_run:
            return {"loop": item.loop.name, "status": "failed", "exit_code": 1, "duration_ms": 0, "error": str(err)}
        raise
    except models.FAILURES as err:
        if not multi_batch or dry_run:
            raise
        return record_failure(store, item.loop.name, item.trigger, err, now=now)


def validate_run_selectors(
    names: Sequence[str], *, group: str = "", due_only: bool = False, all_loops: bool = False, failed_only: bool = False
) -> None:
    """Validate mutually exclusive `bf run` selector combinations."""
    if group and (names or all_loops):
        raise InputError("--group cannot be combined with loop names or --all")
    if bool(names) + bool(all_loops) + bool(due_only) + bool(failed_only) == 0 and not group:
        raise InputError("specify loop names/patterns, --group, --due, --all, or --failed (mutually exclusive)")
    if bool(names) + bool(all_loops) + bool(due_only) + bool(failed_only) > 1:
        raise InputError("specify loop names/patterns, --due, --all, or --failed (mutually exclusive)")
    if group and not models.NAME_RE.fullmatch(group):
        raise InputError("--group must use lowercase letters, digits, and hyphens")


def run_loops(
    store: Store,
    names: Sequence[str] = (),
    *,
    group: str = "",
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
    """Run selected, glob-matched, `--group`, `--all`, `--due`, or `--failed` cycle loops (never mutates notes implicitly)."""
    validate_run_selectors(names, group=group, due_only=due_only, all_loops=all_loops, failed_only=failed_only)
    if (extra_args or has_passthrough) and (due_only or all_loops or failed_only or group):
        raise InputError("passthrough -- arguments require a single loop")
    cfg, sched_now = config.load(store), datetime.now(UTC) if now is None else now.astimezone(UTC)
    selected, pre_fails = _select_run_targets(
        store,
        cfg,
        names,
        group=group,
        due_only=due_only,
        all_loops=all_loops,
        failed_only=failed_only,
        dry_run=dry_run,
        sched_now=sched_now,
        now=now,
    )
    if (extra_args or has_passthrough) and len(selected) > 1:
        raise InputError("passthrough -- arguments require a single loop")
    results: list[dict[str, Any]] = list(pre_fails)
    multi_batch = due_only or all_loops or failed_only or bool(group) or len(selected) > 1

    def run_item(item: DueItem, *, stop: StopFlag | None = stop_event) -> dict[str, Any]:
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
    ok_all = (not interrupted) and all(r["status"] in {"ok", "dry_run", "busy", "skipped", "deferred"} for r in results)
    return {"brain": cfg.name, "ok": ok_all, "dry_run": dry_run, "ran": len(results), "results": results}
