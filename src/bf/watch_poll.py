"""Polling watcher, pause cache, event rate limiter, and change classifier for `bf watch`."""

from __future__ import annotations

import stat
import threading
import time
from collections import deque
from collections.abc import Callable, Collection, Generator, Mapping
from contextlib import suppress
from datetime import UTC, datetime

from bf import config, events, markdown, models, state, timers
from bf.config import Config, LoopSpec
from bf.models import NOTE_DIRS, Error
from bf.storage import Store, private_dir

POLL_INTERVAL = 2.0
EVENT_RATE_WINDOW = 60.0
EVENT_RATE_MAX = 10
_UNWATCHED_SCRIPT_ROOTS = frozenset({".bf", ".git", "logs", "memories"})


def _normalize_watched_script(store: Store, raw: str, *, loop_name: str = "") -> str:
    if not (rel := config.normalize_brain_script(raw, store.root, loop_name=loop_name)):
        return ""
    parts = rel.split("/")
    if parts[0] in _UNWATCHED_SCRIPT_ROOTS or any(p.startswith((".write-", ".#")) for p in parts):
        return ""
    return rel


def declared_loop_scripts(store: Store, cfg: Config) -> tuple[str, ...]:
    """Return sorted unique brain-confined script paths declared in enabled loops' `run:`, `gate:`, and `watch.network_probe`."""
    paths = {
        rel
        for loop in cfg.loops.values()
        if loop.enabled
        for tok in (*loop.run, *loop.gate)
        if (rel := _normalize_watched_script(store, tok, loop_name=loop.name))
    }
    paths.update(
        rel for tok in cfg.watch.network_probe if (rel := _normalize_watched_script(store, tok, loop_name="watch"))
    )
    return tuple(sorted(paths))


def _stat_into(
    store: Store, rel: str, snap: dict[str, tuple[int, int, int]], *, key: str = "", regular_only: bool = False
) -> None:
    with suppress(FileNotFoundError, Error, OSError):
        st = store.stat(rel)
        if not regular_only or stat.S_ISREG(st.st_mode):
            snap[key or rel] = (st.st_mtime_ns, st.st_size, st.st_ino)


def scan_watch_snapshot(
    store: Store,
    state_names: tuple[str, ...] = (),
    script_paths: tuple[str, ...] = (),
) -> dict[str, tuple[int, int, int]]:
    """Bounded `O_NOFOLLOW` snapshot of config, authored notes, schemas, loop scripts, events, and pause states."""
    snap: dict[str, tuple[int, int, int]] = {}
    for top in ("bf.yaml", ".env"):
        _stat_into(store, top, snap)
    for note_path in markdown.authored_notes(store, skipped=[]):
        _stat_into(store, note_path, snap)
    for folder, ext in (("schemas", ".json"), ("sensors", ""), ("routines", ""), ("agents", "")):
        with suppress(Error, OSError):
            for rel in store.subdirs(folder, skipped=[])[1]:
                if not ext or rel.endswith(ext):
                    _stat_into(store, rel, snap)
    for raw_rel in script_paths:
        if (rel := _normalize_watched_script(store, raw_rel)) and rel not in snap:
            _stat_into(store, rel, snap, regular_only=True)
    with suppress(FileNotFoundError, Error, OSError):
        st_dir = private_dir(store, ".bf", "state", create=False)
        for state_file in (events.EVENTS_FILE, timers.TIMERS_FILE, *(f"{dn}.json" for dn in state_names)):
            _stat_into(st_dir, state_file, snap, key=f".bf/state/{state_file}")
    return snap


def poll_changes(
    store: Store,
    stop_ev: threading.Event,
    *,
    get_state_names: Callable[[], tuple[str, ...]] | None = None,
    get_script_paths: Callable[[], tuple[str, ...]] | None = None,
    initial_snap: dict[str, tuple[int, int, int]] | None = None,
    interval: float | None = None,
) -> Generator[set[str]]:
    """Zero-dependency stdlib polling watcher yielding changed brain-relative paths without recursive OS watchers."""
    wait_s = POLL_INTERVAL if interval is None else interval
    states_fn = get_state_names or (lambda: ())
    scripts_fn = get_script_paths or (lambda: ())
    prev = scan_watch_snapshot(store, states_fn(), scripts_fn()) if initial_snap is None else dict(initial_snap)
    while not stop_ev.wait(wait_s):
        cur = scan_watch_snapshot(store, states_fn(), scripts_fn())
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
            if rel := config.normalize_brain_script(tok, store.root, loop_name=unit.name):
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


def classify_change(
    store: Store,
    rel: str,
    *,
    script_paths: Collection[str] = (),
) -> str:
    """Map a changed brain-relative path into `'note'`, `'config'`, `'wake'`, or `''`."""
    parts = rel.split("/") if rel else []
    if not parts or any(p.startswith((".write-", ".#")) for p in parts):
        return ""
    if parts[0] in NOTE_DIRS:
        if rel.endswith(".md") and markdown.is_authored_note(store, rel):
            return "note"
        return "config" if rel in script_paths else ""
    if parts[0] == "schemas" and rel.endswith(".json"):
        return "note"
    if rel in {"bf.yaml", ".env"} or parts[0] in {"sensors", "routines", "agents"}:
        return "config"
    if rel in {f".bf/state/{events.EVENTS_FILE}", f".bf/state/{timers.TIMERS_FILE}"} or (
        rel.startswith(".bf/state/") and rel.endswith(".json")
    ):
        return "wake"
    if parts[0] not in _UNWATCHED_SCRIPT_ROOTS and rel in script_paths:
        return "config"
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
