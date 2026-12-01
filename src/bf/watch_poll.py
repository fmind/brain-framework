"""Polling watcher, due-delay calculator, pause cache, event rate limiter, and change classifier for `bf watch`."""

from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Callable, Generator, Mapping
from contextlib import suppress
from datetime import UTC, datetime
from typing import Any

from bf import config, cron, events, loops, markdown, models, state
from bf.config import Config, LoopSpec
from bf.models import Error
from bf.storage import Store, private_dir

POLL_INTERVAL = 2.0
EVENT_RATE_WINDOW = 60.0
EVENT_RATE_MAX = 10


def _collect_due_candidates(
    store: Store,
    cfg: Config,
    now: datetime,
    exclude: frozenset[str],
    snapshot: loops.DueSnapshot | None,
    soonest: float,
) -> tuple[list[tuple[str, LoopSpec, dict[str, Any]]], int | None, float]:
    latest_seq: int | None = snapshot.latest_seq if snapshot is not None else None
    active_loops: list[tuple[str, LoopSpec, dict[str, Any]]] = []
    for name, loop in cfg.loops.items():
        if not loop.enabled or name in exclude:
            continue
        if loop.events and latest_seq is None:
            _, latest_seq = events.event_bounds(store)
        if snapshot is not None and name in snapshot.states:
            state_doc = snapshot.states[name]
        else:
            try:
                state_doc = state.load_unit_state(store, name, default_event_seq=latest_seq if loop.events else 0)
            except Error:
                continue
        if state.is_paused(state_doc, now):
            if (p_rem := state.pause_remaining(state_doc, now)) is not None:
                soonest = min(soonest, p_rem)
            continue
        if loop.mode == "daemon" or not (loop.schedules or loop.events):
            continue
        active_loops.append((name, loop, state_doc))
    return active_loops, latest_seq, soonest


def _event_delay_for_loop(
    store: Store,
    name: str,
    loop: LoopSpec,
    state_doc: dict[str, Any],
    now: datetime,
    latest_seq: int,
    cached_events: tuple[list[dict[str, Any]], int, int] | None,
) -> float | None:
    cur_seq = state.int_field(state_doc, "event_seq")
    if cur_seq == latest_seq or latest_seq <= 0:
        return None
    matched_evs, _ = loops.pending_events(store, cur_seq, loop.events, self_name=name, events_data=cached_events)
    if not matched_evs:
        return None
    if (ev_bo := cron.event_backoff_remaining(state_doc, now)) > 0:
        return ev_bo
    if (deb := loops.event_debounce_remaining(matched_evs, loop.events, now, self_name=name)) > 0:
        return deb
    return 0.5


def next_due_delay(
    store: Store,
    cfg: Config,
    now: datetime,
    *,
    exclude: frozenset[str] = frozenset(),
    max_wait: float = 60.0,
    snapshot: loops.DueSnapshot | None = None,
) -> float:
    """Compute seconds until the earliest next schedule, delayed timer, debounce, event backoff, or pause expiry."""
    soonest = max_wait
    if (tmr_rem := events.next_timer_delay(store, now)) is not None:
        soonest = min(soonest, tmr_rem)
    active_loops, latest_seq, soonest = _collect_due_candidates(store, cfg, now, exclude, snapshot, soonest)

    cached_events: tuple[list[dict[str, Any]], int, int] | None = snapshot.events if snapshot is not None else None
    if latest_seq is not None and latest_seq > 0:
        lag_floors = [
            0 if cur_seq > latest_seq else cur_seq
            for _, lp, doc in active_loops
            if lp.events and (cur_seq := state.int_field(doc, "event_seq")) != latest_seq
        ]
        if lag_floors:
            need_floor = min(lag_floors)
            if cached_events is None or (snapshot is not None and need_floor < snapshot.cached_floor):
                cached_events = events.read_events_meta(store, after_seq=need_floor)

    for name, loop, state_doc in active_loops:
        if (rem := cron.next_schedule_delay(loop, state_doc, now, tz_name=cfg.timezone)) is not None:
            soonest = min(soonest, rem)
        if loop.events:
            assert latest_seq is not None  # noqa: S101
            if (
                ev_rem := _event_delay_for_loop(store, name, loop, state_doc, now, latest_seq, cached_events)
            ) is not None:
                soonest = min(soonest, ev_rem)
    return max(0.5, min(soonest, max_wait))


def scan_watch_snapshot(
    store: Store, note_dirs: tuple[str, ...], state_names: tuple[str, ...] = ()
) -> dict[str, tuple[int, int, int]]:
    """Bounded `O_NOFOLLOW` snapshot of config, authored notes, schemas, loop scripts, events, timers, and pause states."""
    snap: dict[str, tuple[int, int, int]] = {}
    for top in ("bf.yaml", ".env"):
        with suppress(FileNotFoundError, Error, OSError):
            st = store.stat(top)
            snap[top] = (st.st_mtime_ns, st.st_size, st.st_ino)
    for note_path in markdown.authored_notes(store, note_dirs, skipped=[]):
        with suppress(FileNotFoundError, Error, OSError):
            st = store.stat(note_path)
            snap[note_path] = (st.st_mtime_ns, st.st_size, st.st_ino)
    for folder, ext in (("schemas", ".json"), ("sensors", ""), ("routines", ""), ("agents", "")):
        with suppress(Error, OSError):
            _, files = store.subdirs(folder, skipped=[])
            for rel in files:
                if ext and not rel.endswith(ext):
                    continue
                with suppress(FileNotFoundError, Error, OSError):
                    st = store.stat(rel)
                    snap[rel] = (st.st_mtime_ns, st.st_size, st.st_ino)
    with suppress(FileNotFoundError, Error, OSError):
        st_dir = private_dir(store, ".bf", "state", create=False)
        for state_file in (events.EVENTS_FILE, events.TIMERS_FILE, *(f"{dn}.json" for dn in state_names)):
            with suppress(FileNotFoundError, Error, OSError):
                st_ev = st_dir.stat(state_file)
                snap[f".bf/state/{state_file}"] = (st_ev.st_mtime_ns, st_ev.st_size, st_ev.st_ino)
    return snap


def poll_changes(
    store: Store,
    get_notes: Callable[[], tuple[str, ...]],
    stop_ev: threading.Event,
    *,
    get_state_names: Callable[[], tuple[str, ...]] | None = None,
    initial_snap: dict[str, tuple[int, int, int]] | None = None,
    interval: float | None = None,
) -> Generator[set[str]]:
    """Zero-dependency stdlib polling watcher yielding changed brain-relative paths without recursive OS watchers."""
    wait_s = POLL_INTERVAL if interval is None else interval
    states_fn = get_state_names or (lambda: ())
    prev = scan_watch_snapshot(store, get_notes(), states_fn()) if initial_snap is None else dict(initial_snap)
    while not stop_ev.wait(wait_s):
        cur = scan_watch_snapshot(store, get_notes(), states_fn())
        changed = {rel for rel, sig in cur.items() if prev.get(rel) != sig} | {rel for rel in prev if rel not in cur}
        prev = cur
        if changed:
            yield changed


def daemon_sig(store: Store, unit: LoopSpec, base_env: Mapping[str, str], dotenv: Mapping[str, str]) -> object:
    """Compute a restart fingerprint covering loop config, scoped env, resolved argv, and brain-local script contents."""
    resolved_argv: tuple[str, ...] = ()
    scripts: list[tuple[str, str]] = []
    with suppress(Error, OSError):
        resolved_argv, _, _, _, _ = config.resolve_loop(store, unit)
        for tok in resolved_argv:
            if rel := config.normalize_brain_script(tok, store.root):
                sig = models.digest(store.read(rel, models.MAX_NOTE)) if store.exists(rel) else "invalid"
                scripts.append((rel, sig))
    scoped_dotenv = {k: dotenv[k] for k in unit.env_from if k in dotenv}
    return (
        unit,
        models.digest(models.encode(dict(base_env))),
        models.digest(models.encode(scoped_dotenv)),
        resolved_argv,
        tuple(scripts),
    )


def classify_change(store: Store, note_dirs: tuple[str, ...], rel: str) -> str:
    """Map a changed brain-relative path into `'note'`, `'config'`, `'wake'`, or `''`."""
    parts = rel.split("/") if rel else []
    if not parts or any(p.startswith((".write-", ".#")) for p in parts):
        return ""
    if parts[0] in note_dirs:
        return "note" if rel.endswith(".md") and markdown.is_authored_note(store, rel, note_dirs) else ""
    if parts[0] == "schemas" and rel.endswith(".json"):
        return "note"
    if rel in {"bf.yaml", ".env"} or parts[0] in {"sensors", "routines", "agents"}:
        return "config"
    if rel in {f".bf/state/{events.EVENTS_FILE}", f".bf/state/{events.TIMERS_FILE}"}:
        return "wake"
    if rel.startswith(".bf/state/") and rel.endswith(".json"):
        return "wake"
    return ""


class PauseCache:
    """Stat-keyed cache of loop pause status to avoid re-reading JSON state files on every poll tick."""

    def __init__(self, store: Store) -> None:
        self._store = store
        self._lock = threading.Lock()
        self._entries: dict[str, tuple[tuple[int, int, int], bool, str]] = {}

    def is_paused(self, name: str, now_dt: datetime, st_dir: Store | None = None) -> bool:
        try:
            sdir = private_dir(self._store, ".bf", "state", create=False) if st_dir is None else st_dir
            info = sdir.stat(f"{name}.json")
            sig = (info.st_mtime_ns, info.st_size, info.st_ino)
        except (FileNotFoundError, Error, OSError):
            with self._lock:
                self._entries.pop(name, None)
            return False
        with self._lock:
            cached = self._entries.get(name)
        if cached is not None and cached[0] == sig:
            return state.is_paused({"paused": cached[1], "paused_until": cached[2]}, now_dt)
        with suppress(Error, OSError):
            doc = state.load_unit_state(self._store, name, default_event_seq=0)
            paused_f, until_s = bool(doc.get("paused")), str(doc.get("paused_until") or "")
            with self._lock:
                if len(self._entries) >= 256 and name not in self._entries:
                    self._entries.clear()
                self._entries[name] = (sig, paused_f, until_s)
            return state.is_paused(doc, now_dt)
        with self._lock:
            self._entries.pop(name, None)
        return False

    def watched_state_names(self, cfg: Config) -> tuple[str, ...]:
        now_dt = datetime.now(UTC)
        try:
            st_dir: Store | None = private_dir(self._store, ".bf", "state", create=False)
        except (FileNotFoundError, Error, OSError):
            st_dir = None
        names: list[str] = []
        for n, lp in cfg.loops.items():
            if not lp.enabled:
                continue
            if lp.mode == "daemon" or (st_dir is not None and self.is_paused(n, now_dt, st_dir)):
                names.append(n)
        return tuple(names)


class EventRateLimiter:
    """Sliding-window per-loop event trigger rate limiter (`EVENT_RATE_MAX` triggers per `EVENT_RATE_WINDOW` seconds)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._rates: dict[str, deque[float]] = {}

    def allow(self, name: str) -> bool:
        now_m = time.monotonic()
        with self._lock:
            q = self._rates.setdefault(name, deque())
            while q and now_m - q[0] > EVENT_RATE_WINDOW:
                q.popleft()
            if len(q) >= EVENT_RATE_MAX:
                return False
            q.append(now_m)
            return True

    def next_delay(self, names: set[str]) -> float | None:
        if not names:
            return None
        now_m = time.monotonic()
        with self._lock:
            waits = [max(0.5, EVENT_RATE_WINDOW - (now_m - q[0])) for n in names if (q := self._rates.get(n))]
        return min(waits) if waits else None
