"""UNIX supervisor (`bf watch`): zero-dep stdlib polling watcher, live/text/jsonl output, daemon loops, note rebuilds, and cycle loops."""

from __future__ import annotations

import signal
import threading
import time
from collections import Counter
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from datetime import UTC, datetime
from typing import Any, Literal

from bf import config, engine, loops, models, render, state
from bf.config import LoopSpec
from bf.cron import ScheduleSpec
from bf.daemon import DaemonStream
from bf.models import BusyError, failure, printable, redact_secrets
from bf.storage import Store, writer
from bf.watch_poll import (
    EventRateLimiter,
    PauseCache,
    classify_change,
    daemon_sig,
    next_due_delay,
)
from bf.watch_poll import poll_changes as _poll_changes
from bf.watch_poll import scan_watch_snapshot as _scan_watch_snapshot
from bf.watch_ui import WatchOutput

__all__ = ["_poll_changes", "_scan_watch_snapshot", "next_due_delay", "serve"]

_BUSY_COOLDOWN = 5.0
_LIVE_REFRESH_SECS = 5.0
_WAKE_JUMP_SECS = 30.0
_WAKE_SETTLE_SECS = 15.0
_RECOVERY_COOLDOWN = 300.0

type _DueItem = tuple[LoopSpec, str, list[dict[str, Any]], int | None, tuple[ScheduleSpec, ...], int]


class _WatchSupervisor:
    def __init__(
        self,
        store: Store,
        cfg: config.Config,
        *,
        fmt: Literal["auto", "live", "text", "jsonl"],
        stop_event: threading.Event | None,
        color: bool | None,
    ) -> None:
        self.store = store
        self.cfg = cfg
        self.stop_ev = stop_event if stop_event is not None else threading.Event()
        self.term_ev = threading.Event()
        self.wake_event = threading.Event()
        self.note_dirty = threading.Event()
        self.cfg_dirty = threading.Event()
        self.render_dirty = threading.Event()
        self.reconcile_lock = threading.Lock()
        self.flight_lock = threading.Lock()
        self.daemons: dict[str, tuple[object, threading.Event, DaemonStream]] = {}
        self.terminating_daemons: set[DaemonStream] = set()
        self.in_flight: dict[str, str] = {}
        self.busy_until: dict[str, float] = {}
        self.wake_retry_names: set[str] = set()
        self.rate_limiter = EventRateLimiter()
        self.pause_cache = PauseCache(store)
        self.pool_closed = False
        self.pool: ThreadPoolExecutor | None = None
        self.init_snap: dict[str, tuple[int, int, int]] | None = None
        self.term_hit = False
        self.recover_hit = False
        self.recovered_loop: str | None = None
        self.last_recover_mono: float | None = None
        self.out = WatchOutput(
            store,
            cfg,
            fmt=fmt,
            color=color,
            render_dirty=self.render_dirty,
            on_broken_pipe=self._stop_all,
        )

    def _stop_all(self) -> None:
        self.stop_ev.set()
        self.wake_event.set()
        self.render_dirty.set()

    def _emit_event(self, kind: str, payload: dict[str, Any]) -> None:
        self.out.emit_event(self.cfg.name, kind, payload)

    def _wake_daemons(self) -> None:
        with self.reconcile_lock:
            active_daemons = [d for _, _, d in self.daemons.values()]
        for d_stream in active_daemons:
            d_stream.wake_backoff()

    def _has_backoff_daemons(self) -> bool:
        with self.reconcile_lock:
            return any(d.in_backoff for _, _, d in self.daemons.values())

    def _trigger_signal_recovery(self) -> None:
        with self.flight_lock:
            self.busy_until.clear()
        self._wake_daemons()
        self._emit_event("watch.recover", {"ok": True, "reason": "signal"})

    def _was_loop_failed(self, name: str) -> bool:
        with suppress(models.Error, OSError):
            raw = state.read_unit_state(self.store, name)
            return raw is not None and (
                state.int_field(raw, "consecutive_failures") >= 1 or raw.get("status") == "failed"
            )
        return False

    def reconcile_config(self) -> bool:
        prev_key = (self.cfg.name, self.cfg.notes)
        try:
            new_cfg = config.load(self.store)
            dotenv = config.load_dotenv(self.store)
        except models.FAILURES as err:
            self._emit_event("watch.error", {"ok": False, "error": redact_secrets(printable(failure(err)))})
            return False
        notes_changed = (new_cfg.name, new_cfg.notes) != prev_key
        now_dt = datetime.now(UTC)
        desired = {
            u.name: (daemon_sig(self.store, u, new_cfg.env, dotenv), u, new_cfg.env)
            for u in new_cfg.loops.values()
            if u.enabled and u.mode == "daemon" and not self.pause_cache.is_paused(u.name, now_dt)
        }
        with self.reconcile_lock:
            self.cfg = new_cfg
            stale = (
                []
                if self.stop_ev.is_set()
                else [
                    self.daemons.pop(k)
                    for k in list(self.daemons)
                    if k not in desired or desired[k][0] != self.daemons[k][0]
                ]
            )
            for _, _, d_stream in stale:
                self.terminating_daemons.add(d_stream)
        if notes_changed:
            self.note_dirty.set()
            self.out.invalidate_corpus()
        self._stop_stale_daemons(stale)
        self._start_missing_daemons(desired)
        if self.out.use_live:
            self.render_dirty.set()
        return True

    def _stop_stale_daemons(self, stale: list[tuple[object, threading.Event, DaemonStream]]) -> None:
        for _, u_stop, d_stream in stale:
            u_stop.set()
            d_stream.signal_stop()
        for _, _, d_stream in stale:
            try:
                d_stream.terminate()
            finally:
                with self.reconcile_lock:
                    self.terminating_daemons.discard(d_stream)

    def _start_missing_daemons(self, desired: dict[str, tuple[object, LoopSpec, dict[str, str]]]) -> None:
        with self.reconcile_lock:
            for key, (sig, unit, base_env) in () if self.stop_ev.is_set() else desired.items():
                if key not in self.daemons:
                    u_stop = threading.Event()
                    stream = DaemonStream(
                        self.store,
                        unit,
                        u_stop,
                        self.wake_event,
                        base_env=base_env,
                        on_event=self._emit_event,
                    )
                    self.daemons[key] = (sig, u_stop, stream)
                    stream.start()

    def _handle_changes(self, changes: set[str]) -> None:
        if kinds := {classify_change(self.store, self.cfg.notes, p) for p in changes} - {""}:
            for k, ev in (("note", self.note_dirty), ("config", self.cfg_dirty)):
                if k in kinds:
                    ev.set()
            self.wake_event.set()
            if self.out.use_live:
                self.render_dirty.set()

    def watch_files(self) -> None:
        snap, self.init_snap = self.init_snap, None
        while not self.stop_ev.is_set():
            try:
                for changes in _poll_changes(
                    self.store,
                    lambda: self.cfg.notes,
                    self.stop_ev,
                    get_state_names=lambda: self.pause_cache.watched_state_names(self.cfg),
                    initial_snap=snap,
                ):
                    self._handle_changes(changes)
                break
            except (*models.FAILURES, RuntimeError) as err:
                snap = None
                self._emit_event(
                    "watch.error", {"ok": False, "error": f"filesystem watcher unavailable ({type(err).__name__})"}
                )
                if self.stop_ev.wait(1.0):
                    break
                self.cfg_dirty.set()
                self.wake_event.set()

    def _run_bg(self, item: _DueItem, base_env: Mapping[str, str]) -> None:
        loop, trig, evs, seq_target, scheds, missed = item
        recovered = False
        try:
            was_failed = self._was_loop_failed(loop.name)
            try:
                res = loops.execute_one_loop(
                    self.store,
                    loop,
                    trigger=trig,
                    events=evs,
                    events_missed=missed,
                    cursor_target_seq=seq_target,
                    schedules=scheds,
                    stop_event=self.stop_ev,
                    term_event=self.term_ev,
                    base_env=base_env,
                )
            except BusyError:
                with self.flight_lock:
                    self.busy_until[loop.name] = time.monotonic() + _BUSY_COOLDOWN
                return
            except models.FAILURES as err:
                res = loops.record_failure(self.store, loop.name, trig, err)
            ok_r = res["status"] in {"ok", "dry_run", "stopped"}
            recovered = was_failed and res["status"] == "ok"
            self.out.record_summary(self.cfg.name, loops_ran=1, ok=ok_r)
            self._emit_event("watch.loop", {**res, "ok": ok_r, "trigger": trig})
        finally:
            with self.flight_lock:
                if recovered and self.recovered_loop is None:
                    self.recovered_loop = loop.name
                self.in_flight.pop(loop.name, None)
            self.wake_event.set()

    def _submit_due_items(
        self, cur_cfg: config.Config, due_items: list[_DueItem]
    ) -> tuple[frozenset[str], set[str], list[str], set[str]]:
        rate_limited: set[str] = set()
        pool_skipped: set[str] = set()
        rl_msgs: list[str] = []
        pools_map, total_cap = cur_cfg.effective_pools(), cur_cfg.total_concurrency()
        with self.flight_lock:
            pool_counts = Counter(self.in_flight.values())
            for it in due_items:
                if it[0].name in self.in_flight:
                    continue
                p_name = it[0].pool
                p_cap = pools_map.get(p_name, cur_cfg.concurrency)
                if pool_counts[p_name] >= p_cap or len(self.in_flight) >= total_cap:
                    pool_skipped.add(it[0].name)
                    continue
                if it[1] == "event" and not self.rate_limiter.allow(it[0].name):
                    rate_limited.add(it[0].name)
                    rl_msgs.append(it[0].name)
                    continue
                if self.stop_ev.is_set() or self.pool_closed or self.pool is None:
                    break
                self.in_flight[it[0].name] = p_name
                pool_counts[p_name] += 1
                try:
                    self.pool.submit(self._run_bg, it, cur_cfg.env)
                except BaseException:
                    self.in_flight.pop(it[0].name, None)
                    pool_counts[p_name] -= 1
                    raise
            busy_after = frozenset(self.in_flight) | frozenset(self.busy_until) | rate_limited | pool_skipped
        return busy_after, rate_limited, rl_msgs, pool_skipped

    def _append_wake_retries(
        self,
        cur_cfg: config.Config,
        sched_now: datetime,
        busy: frozenset[str],
        due_items: list[_DueItem],
        pre_fails: list[dict[str, Any]],
        *,
        wake_retry: bool,
        in_flight: frozenset[str] = frozenset(),
        recovered_by: str | None = None,
        now_m: float = 0.0,
    ) -> None:
        allow_loop_recover = (
            bool(recovered_by)
            and not wake_retry
            and (self.last_recover_mono is None or (now_m - self.last_recover_mono) >= _RECOVERY_COOLDOWN)
        )
        if not wake_retry and not self.wake_retry_names and not allow_loop_recover:
            return
        failed_items, failed_pre = loops.select_failed_loops(
            self.store, cur_cfg, sched_now=sched_now, dry_run=False, now=None, scheduled_only=True
        )
        pre_fails.extend(failed_pre)
        failed_names = {it[0].name for it in failed_items}
        due_names = {it[0].name for it in due_items}
        if wake_retry:
            self.last_recover_mono = now_m
            self.wake_retry_names |= failed_names
        else:
            self.wake_retry_names &= failed_names
            if allow_loop_recover and recovered_by:
                new_targets = failed_names - self.wake_retry_names - in_flight - due_names
                if new_targets or self._has_backoff_daemons():
                    self.last_recover_mono = now_m
                    self.wake_retry_names |= new_targets
                    self._wake_daemons()
                    self._emit_event("watch.recover", {"ok": True, "reason": "loop_recovered", "loop": recovered_by})
        already = busy | due_names
        due_items.extend(it for it in failed_items if it[0].name in self.wake_retry_names and it[0].name not in already)

    def _run_one_tick(self, *, first: bool, dirty: bool, wake_retry: bool = False) -> float | None:
        cur_cfg = self.cfg
        built = engine.build(self.store) if (first or dirty) else None
        if self.stop_ev.is_set():
            return None
        now_m = time.monotonic()
        with self.flight_lock:
            for k in [k for k, exp in self.busy_until.items() if exp <= now_m]:
                self.busy_until.pop(k, None)
            in_flight_snap = frozenset(self.in_flight)
            busy = in_flight_snap | frozenset(self.busy_until)
            soonest_busy = min((exp - now_m for exp in self.busy_until.values()), default=None)
            recovered_by = self.recovered_loop
        sched_now = datetime.now(UTC)
        due_items, pre_fails, due_snap = loops.select_due_with_snapshot(
            self.store, cur_cfg, sched_now=sched_now, exclude=busy
        )
        self._append_wake_retries(
            cur_cfg,
            sched_now,
            busy,
            due_items,
            pre_fails,
            wake_retry=wake_retry,
            in_flight=in_flight_snap,
            recovered_by=recovered_by,
            now_m=now_m,
        )
        if recovered_by is not None:
            with self.flight_lock:
                if self.recovered_loop == recovered_by:
                    self.recovered_loop = None
        for pf in pre_fails:
            self._emit_event("watch.loop", {**pf, "ok": False})
        busy_after, rate_limited, rl_msgs, pool_skipped = self._submit_due_items(cur_cfg, due_items)
        if self.wake_retry_names:
            self.wake_retry_names &= pool_skipped | busy
        for rl_name in rl_msgs:
            self._emit_event(
                "watch.error", {"ok": False, "loop": rl_name, "error": "event rate limit reached; pausing triggers"}
            )
        nxt = next_due_delay(self.store, cur_cfg, datetime.now(UTC), exclude=busy_after, snapshot=due_snap)
        if soonest_busy is not None:
            nxt = min(nxt, max(0.5, soonest_busy))
        if (rl_wait := self.rate_limiter.next_delay(rate_limited)) is not None:
            nxt = min(nxt, rl_wait)
        b_cnt = built["written"] if built else 0
        r_cnt = built["removed"] if built else 0
        ok_t = (built is None or bool(built["ok"])) and not pre_fails
        self.out.record_summary(cur_cfg.name, built=b_cnt, loops_ran=len(pre_fails), ok=ok_t)
        idx_warn = str(built.get("index_warning") or "") if built else ""
        if built is not None and (b_cnt or r_cnt or not built["ok"] or idx_warn):
            self._emit_event(
                "watch.build",
                {
                    "ok": built["ok"],
                    "notes": built["notes"],
                    "written": b_cnt,
                    "removed": r_cnt,
                    "problems": built["problems"],
                    **({"index_warning": idx_warn} if idx_warn else {}),
                },
            )
        return nxt

    def _wait_after_tick(self, wait_secs: float, last_wall: float, last_mono: float) -> tuple[bool, float, float]:
        self.wake_event.wait(timeout=wait_secs)
        now_wall, now_mono = time.time(), time.monotonic()
        jump = (now_wall - last_wall) - (now_mono - last_mono)
        if self.stop_ev.is_set() or jump < _WAKE_JUMP_SECS:
            return False, now_wall, now_mono
        self._emit_event(
            "watch.wake",
            {"ok": True, "slept_seconds": round(jump, 1), "settle_seconds": _WAKE_SETTLE_SECS},
        )
        with self.flight_lock:
            self.busy_until.clear()
        self._wake_daemons()
        if _WAKE_SETTLE_SECS > 0 and self.stop_ev.wait(_WAKE_SETTLE_SECS):
            return False, time.time(), time.monotonic()
        return True, time.time(), time.monotonic()

    def run_ticks(self) -> None:
        first, wake_retry = True, False
        last_wall, last_mono = time.time(), time.monotonic()
        while not self.stop_ev.is_set():
            self.wake_event.clear()
            tick_now = datetime.now(UTC)
            with self.reconcile_lock:
                running_daemons = frozenset(self.daemons)
                cur_loops = tuple(self.cfg.loops.values())
            daemon_drift = any(
                (u.name in running_daemons) == self.pause_cache.is_paused(u.name, tick_now)
                for u in cur_loops
                if u.enabled and u.mode == "daemon"
            )
            if self.cfg_dirty.is_set() or daemon_drift:
                self.cfg_dirty.clear()
                if not self.reconcile_config():
                    self.cfg_dirty.set()
            if self.stop_ev.is_set():
                break
            if self.recover_hit:
                self.recover_hit = False
                self._trigger_signal_recovery()
                wake_retry = True
            if dirty := self.note_dirty.is_set():
                self.note_dirty.clear()
            tick_ok, wait_secs = True, 5.0
            try:
                nxt = self._run_one_tick(first=first, dirty=dirty, wake_retry=wake_retry)
                if nxt is None:
                    break
                wait_secs = nxt
            except (*models.FAILURES, RuntimeError, ValueError, KeyError, TypeError) as err:
                tick_ok = False
                msg = (
                    redact_secrets(printable(failure(err))) if isinstance(err, models.FAILURES) else type(err).__name__
                )
                self.out.record_summary(self.out.current_brain(), ok=False)
                self._emit_event("watch.error", {"ok": False, "error": msg})
            if not tick_ok and dirty:
                self.note_dirty.set()
            first = False if tick_ok else first
            wake_retry = False if tick_ok else wake_retry
            if not self.stop_ev.is_set():
                next_wake, last_wall, last_mono = self._wait_after_tick(wait_secs, last_wall, last_mono)
                wake_retry = wake_retry or next_wake

    def _shutdown(self, tick_thread: threading.Thread | None, files_thread: threading.Thread | None) -> None:
        alt_exited = False
        try:
            with self.flight_lock:
                self.pool_closed = True
            if self.term_hit:
                self.term_ev.set()
            self._stop_all()
            with self.reconcile_lock:
                active_daemons = list(self.daemons.values())
                self.daemons.clear()
                extra_daemons = list(self.terminating_daemons)
            for _, u_stop, daemon in active_daemons:
                u_stop.set()
                daemon.signal_stop()
            for daemon in extra_daemons:
                daemon.signal_stop()
            if self.pool is not None:
                self.pool.shutdown(wait=True, cancel_futures=True)
            if tick_thread is not None and tick_thread.is_alive():
                tick_thread.join(timeout=12)
            for _, _, daemon in active_daemons:
                daemon.terminate()
            for daemon in extra_daemons:
                daemon.terminate()
            if files_thread is not None and files_thread.is_alive():
                files_thread.join(timeout=2)
            if self.out.use_alt:
                self.out.write_out(render.ALT_EXIT)
                alt_exited = True
            self.out.paint_stopped(self.cfg.name)
        finally:
            if self.out.use_alt and not alt_exited:
                self.out.write_out(render.ALT_EXIT)

    def run(self) -> dict[str, Any]:
        tick_thread: threading.Thread | None = None
        files_thread: threading.Thread | None = None
        on_main = threading.current_thread() is threading.main_thread()

        def _on_term_sig(*_a: object) -> None:
            self.term_hit = True

        def _on_recover_sig(*_a: object) -> None:
            self.recover_hit = True

        usr1_sig = getattr(signal, "SIGUSR1", None)
        prev_term = signal.signal(signal.SIGTERM, _on_term_sig) if on_main else None
        prev_usr1 = signal.signal(usr1_sig, _on_recover_sig) if (on_main and usr1_sig is not None) else None
        try:
            self.pool = ThreadPoolExecutor(
                max_workers=max(64, self.cfg.total_concurrency()), thread_name_prefix="bf-worker"
            )
            self.out.paint_startup(self.cfg)
            self.init_snap = _scan_watch_snapshot(
                self.store, self.cfg.notes, self.pause_cache.watched_state_names(self.cfg)
            )
            self.reconcile_config()
            files_thread = threading.Thread(target=self.watch_files, name="bf-watch-poll", daemon=True)
            files_thread.start()
            tick_thread = threading.Thread(target=self.run_ticks, name="bf-tick", daemon=True)
            tick_thread.start()
            last_paint = time.monotonic()
            while not self.stop_ev.is_set() and not self.term_hit:
                if self.recover_hit:
                    self.wake_event.set()
                if self.out.use_live:
                    self.render_dirty.wait(timeout=0.2)
                    if self.stop_ev.is_set() or self.term_hit:
                        break
                    if self.recover_hit:
                        self.wake_event.set()
                    if self.render_dirty.is_set() or (time.monotonic() - last_paint) >= _LIVE_REFRESH_SECS:
                        self.render_dirty.clear()
                        self.out.paint_live(self.cfg)
                        last_paint = time.monotonic()
                else:
                    self.stop_ev.wait(0.2)
        finally:
            try:
                self._shutdown(tick_thread, files_thread)
            finally:
                with suppress(OSError, ValueError):
                    if on_main and prev_term is not None:
                        signal.signal(signal.SIGTERM, prev_term)
                with suppress(OSError, ValueError):
                    if on_main and usr1_sig is not None and prev_usr1 is not None:
                        signal.signal(usr1_sig, prev_usr1)
        self.out.last_summary["exit_code"] = 143 if self.term_hit else 0
        return self.out.last_summary


def serve(
    store: Store,
    *,
    fmt: Literal["auto", "live", "text", "jsonl"] = "auto",
    stop_event: threading.Event | None = None,
    color: bool | None = None,
) -> dict[str, Any]:
    """Supervise notes, events, daemon loops, and concurrent cycle loops (`live`, `text`, or `jsonl`)."""
    cfg = config.load(store)
    busy = "another bf watch is already running for this brain; stop it before starting a new one"
    with writer(store, wait=0.0, busy=busy, name="watch.lock"):
        return _WatchSupervisor(store, cfg, fmt=fmt, stop_event=stop_event, color=color).run()
