"""Private loop unit state (`.bf/state/<loop>.json`), pause/reset/prune administration, and stderr logging."""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from contextlib import nullcontext, suppress
from datetime import UTC, datetime, timedelta
from typing import Any

from bf import config, models
from bf.config import Config
from bf.events import STATE_PARTS, latest_event_seq, parse_iso
from bf.models import Error, InputError, decode, encode, now_utc
from bf.storage import Store, is_loop_locked, private_dir, try_unlink_loop_lock, writer


def _state_dir(store: Store, *, create: bool = True) -> Store:
    return private_dir(store, *STATE_PARTS, create=create)


def int_field(doc: Mapping[str, object], key: str) -> int:
    """Return integer field `key` from a state mapping, defaulting safely to `0` on missing/wrong JSON types."""
    val = doc.get(key)
    return val if type(val) is int else 0


_UNIT_INT_FIELDS = (
    "runs",
    "failures",
    "consecutive_failures",
    "schedule_failures",
    "incomplete_runs",
    "event_failures",
    "dead_lettered",
    "last_dead_letter_seq",
    "pending_events_missed",
    "duration_ms",
)
_UNIT_STR_FIELDS = (
    "last_start",
    "last_end",
    "last_schedule_end",
    "last_event_end",
    "last_success",
    "last_change",
    "last_scheduled",
    "error",
    "paused_until",
)


def default_unit_state(name: str, *, event_seq: int = 0) -> dict[str, Any]:
    zeros = dict.fromkeys(_UNIT_INT_FIELDS, 0)
    empty = dict.fromkeys(_UNIT_STR_FIELDS, "")
    base = {
        "name": name,
        "status": "idle",
        "updated": now_utc(),
        "event_seq": event_seq,
        "paused": False,
        "schedule_last": {},
        "last_run": {},
    }
    return {**base, **empty, **zeros}


def normalize_unit_state(name: str, raw: Mapping[str, Any] | None, *, now: datetime) -> dict[str, Any]:
    """Normalize a raw `.bf/state/<name>.json` dict (or `None`) into the canonical unit state schema."""
    src = raw or {}
    status_val = src.get("status")
    status_str = status_val if isinstance(status_val, str) and status_val else "idle"
    paused_bool = is_paused(src, now) if type(src.get("paused")) is bool else False
    raw_until = src.get("paused_until")
    paused_until = raw_until if paused_bool and isinstance(raw_until, str) else ""
    sched_last = src.get("schedule_last")
    last_run = src.get("last_run")
    updated_val = src.get("updated")
    return {
        "name": name,
        "status": status_str,
        "updated": updated_val if isinstance(updated_val, str) else "",
        "paused": paused_bool,
        "paused_until": paused_until,
        "schedule_last": dict(sched_last) if isinstance(sched_last, dict) else {},
        "last_run": dict(last_run) if isinstance(last_run, dict) else {},
        "event_seq": int_field(src, "event_seq"),
        **{k: v if isinstance(v := src.get(k), str) else "" for k in _UNIT_STR_FIELDS if k != "paused_until"},
        **{k: int_field(src, k) for k in _UNIT_INT_FIELDS},
    }


def is_paused(doc: Mapping[str, object], now: datetime) -> bool:
    """Return True if loop state `doc` is actively paused at `now` (indefinitely or before `paused_until`)."""
    if not doc.get("paused"):
        return False
    until_raw = str(doc.get("paused_until") or "")
    if not until_raw:
        return True
    until_dt = parse_iso(until_raw)
    return until_dt is not None and now.astimezone(UTC) < until_dt


def pause_remaining(doc: Mapping[str, object], now: datetime) -> float | None:
    """Return seconds until temporary `paused_until` expires, or `None` when unpaused or indefinitely paused."""
    if not doc.get("paused"):
        return None
    until_dt = parse_iso(str(doc.get("paused_until") or ""))
    if until_dt is None:
        return None
    rem = (until_dt - now.astimezone(UTC)).total_seconds()
    return rem if rem > 0 else None


def has_unit_state(store: Store, name: str) -> bool:
    """Return True if `.bf/state/<name>.json` exists on disk as a regular file."""
    with suppress(Error, OSError, FileNotFoundError):
        return _state_dir(store, create=False).exists(f"{name}.json")
    return False


def read_unit_state(store: Store, name: str) -> dict[str, Any] | None:
    """Strictly read `.bf/state/<name>.json`, returning `None` when absent and raising `Error` on corrupt/non-object files."""
    try:
        st_dir = _state_dir(store, create=False)
        raw = st_dir.read(f"{name}.json", 1 << 20)
    except FileNotFoundError:
        return None
    parsed = decode(raw, f".bf/state/{name}.json")
    if not isinstance(parsed, dict):
        raise Error(f".bf/state/{name}.json: expected a JSON object")
    return dict(parsed)


def load_unit_state(store: Store, name: str, *, default_event_seq: int | None = None) -> dict[str, Any]:
    """Load `.bf/state/<name>.json`, returning an initialized `idle` state anchored at `default_event_seq` when absent."""
    with suppress(FileNotFoundError):
        st_dir = _state_dir(store, create=False)
        if isinstance(parsed := decode(st_dir.read(f"{name}.json", 1 << 20), f".bf/state/{name}.json"), dict):
            return dict(parsed)
    seq = latest_event_seq(store) if default_event_seq is None else default_event_seq
    return default_unit_state(name, event_seq=seq)


def save_unit_state(store: Store, doc: Mapping[str, Any], *, locked: bool = False, durable: bool = True) -> None:
    """Write `.bf/state/<name>.json` atomically with `0600` permissions."""
    with nullcontext() if locked else writer(store):
        _state_dir(store).write(f"{doc['name']}.json", encode(dict(doc)), mode=0o600, durable=durable)


def mark_unit_state(store: Store, name: str, **fields: Any) -> None:
    """Atomically read-modify-write fields on `.bf/state/<name>.json` under `writer(store)`, recovering corrupt JSON."""
    with writer(store):
        _state_dir(store)
        try:
            cur = load_unit_state(store, name)
        except Error:
            cur = default_unit_state(name, event_seq=latest_event_seq(store))
        save_unit_state(store, {**cur, "name": name, **fields}, locked=True)


def find_orphans(store: Store, known_loops: Collection[str]) -> dict[str, list[str]]:
    """Return orphaned `.bf/state/<loop>.json` states, `.bf/state/<loop>/` dirs, `.bf/locks/loop-*.lock`, and `logs/<loop>.jsonl`."""
    states: list[str] = []
    dirs: list[str] = []
    locks: list[str] = []
    logs: list[str] = []
    with suppress(FileNotFoundError):
        st_dir = _state_dir(store, create=False)
        sub_dirs, top_files = st_dir.subdirs("")
        dirs.extend(d for d in sub_dirs if d not in known_loops)
        states.extend(p[:-5] for p in top_files if p.endswith(".json") and p[:-5] not in known_loops)
    with suppress(FileNotFoundError):
        locks_dir = private_dir(store, ".bf", "locks", create=False)
        _, lock_files = locks_dir.subdirs("")
        for p in lock_files:
            if p.startswith("loop-") and p.endswith(".lock"):
                lp = p[len("loop-") : -len(".lock")]
                if lp not in known_loops:
                    locks.append(p)
    with suppress(FileNotFoundError):
        logs_dir = private_dir(store, "logs", create=False)
        _, log_files = logs_dir.subdirs("")
        logs.extend(p[:-6] for p in log_files if p.endswith(".jsonl") and p[:-6] not in known_loops)
    return {"states": sorted(states), "dirs": sorted(dirs), "locks": sorted(locks), "logs": sorted(logs)}


def make_stderr_logger(
    store: Store, name: str, run_id: str, *, secrets: Collection[str] = ()
) -> Callable[[bytes], str]:
    """Return a line callback redacting forwarded secrets before persisting to `logs/` (PEM filtered by `proc.drain_tail`)."""
    secret_tuple = tuple(sorted({s for s in secrets if len(s) >= 8}, key=len, reverse=True))
    return lambda raw_line: append_loop_stderr(store, name, run_id, raw_line, secrets=secret_tuple)


def append_loop_stderr(store: Store, name: str, run_id: str, raw_line: bytes, *, secrets: Collection[str] = ()) -> str:
    """Parse one loop stderr line, redact secrets, append to `logs/<name>.jsonl`, and return sanitized summary text."""
    text = raw_line.decode("utf-8", "replace").strip()
    if not text:
        return ""
    if text.startswith("{"):
        with suppress(Error):
            parsed = decode(text, f"logs/{name}.jsonl", check_duplicates=False)
            if isinstance(parsed, dict) and isinstance(safe := models.redact_value(parsed, secrets=secrets), dict):
                t1, t2, t3 = safe.pop("time", ""), safe.pop("timestamp", ""), safe.pop("time_iso", "")
                s1, s2 = safe.pop("severity", ""), safe.pop("level", "")
                m1, m2 = safe.pop("message", ""), safe.pop("event", "")
                ts = str(t1 or t2 or t3 or "")
                sev = str(s1 or s2 or "INFO")
                msg = str(m1 or m2 or "log")[:4096]
                safe["loop"], safe["run"] = name, run_id
                with suppress(Error, OSError):
                    store.append_log(name, models.log_line(msg, severity=sev, time_iso=ts, **safe))
                return msg
    clean_msg = models.redact_secrets(text, secrets=secrets)[:4096]
    with suppress(Error, OSError):
        store.append_log(name, models.log_line(clean_msg, severity="WARN", loop=name, run=run_id))
    return clean_msg


def _select_state_targets(store: Store, selectors: Sequence[str], *, all_loops: bool) -> tuple[Config, list[str]]:
    if bool(selectors) == bool(all_loops):
        raise InputError("specify loop names/patterns or --all (mutually exclusive)")
    cfg = config.load(store)
    targets = (
        sorted(cfg.loops)
        if all_loops
        else config.expand_loop_selectors(cfg, selectors, allow_daemons=True, allow_disabled=True)
    )
    return cfg, targets


def _update_loop_states(store: Store, targets: Sequence[str], updates: Mapping[str, Any]) -> None:
    with writer(store):
        for name in targets:
            try:
                cur = load_unit_state(store, name)
            except Error:
                cur = default_unit_state(name, event_seq=latest_event_seq(store))
            save_unit_state(store, {**cur, "name": name, **updates}, locked=True)


def pause_loops(
    store: Store,
    selectors: Sequence[str],
    *,
    all_loops: bool = False,
    duration_s: int | None = None,
    dry_run: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Pause named/glob loops or `--all` indefinitely (or for `duration_s` seconds) without editing `bf.yaml`."""
    cfg, targets = _select_state_targets(store, selectors, all_loops=all_loops)
    instant = datetime.now(UTC) if now is None else now.astimezone(UTC)
    now_iso = now_utc(instant)
    until_iso = now_utc(instant + timedelta(seconds=duration_s)) if duration_s is not None else ""
    if not dry_run:
        _update_loop_states(store, targets, {"paused": True, "paused_until": until_iso, "updated": now_iso})
    return {
        "ok": True,
        "brain": cfg.name,
        "paused": targets,
        **({"paused_until": until_iso} if until_iso else {}),
        "dry_run": dry_run,
    }


def resume_loops(
    store: Store,
    selectors: Sequence[str],
    *,
    all_loops: bool = False,
    dry_run: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Resume paused named/glob loops or `--all`."""
    cfg, targets = _select_state_targets(store, selectors, all_loops=all_loops)
    if not dry_run:
        _update_loop_states(store, targets, {"paused": False, "paused_until": "", "updated": now_utc(now)})
    return {"ok": True, "brain": cfg.name, "resumed": targets, "dry_run": dry_run}


def show_loop_state(store: Store, name: str, *, now: datetime | None = None) -> dict[str, Any]:
    """Strictly read-only O(1) inspection of one configured loop's `.bf/state/<loop>.json`."""
    if not models.NAME_RE.fullmatch(name):
        raise InputError("loop name must use lowercase letters, digits, and hyphens")
    cfg = config.load(store)
    if name not in cfg.loops:
        raise InputError(f"unknown loop {name!r} in bf.yaml")
    raw = read_unit_state(store, name)
    instant = datetime.now(UTC) if now is None else now.astimezone(UTC)
    doc = normalize_unit_state(name, raw, now=instant)
    return {"ok": True, "brain": cfg.name, "loop": name, "exists": raw is not None, "state": doc}


def reset_loops(
    store: Store, selectors: Sequence[str], *, all_loops: bool = False, dry_run: bool = False
) -> dict[str, Any]:
    """Reset `.bf/state/<loop>.json` state to idle anchored at `latest_event_seq()` (preventing historical event replay)."""
    cfg, targets = _select_state_targets(store, selectors, all_loops=all_loops)
    if dry_run:
        return {"ok": True, "brain": cfg.name, "reset": targets, "event_seq": latest_event_seq(store), "dry_run": True}
    with writer(store):
        cur_seq = latest_event_seq(store)
        for name in targets:
            save_unit_state(store, default_unit_state(name, event_seq=cur_seq), locked=True)
    return {"ok": True, "brain": cfg.name, "reset": targets, "event_seq": cur_seq, "dry_run": False}


def _filter_unlocked_orphans(store: Store, orphans: dict[str, list[str]]) -> dict[str, list[str]]:
    """Exclude orphaned loop artifacts belonging to any still-running loop holding `.bf/locks/loop-<name>.lock`."""
    all_names = {
        *orphans["states"],
        *orphans["dirs"],
        *orphans["logs"],
        *(lk.removeprefix("loop-").removesuffix(".lock") for lk in orphans["locks"]),
    }
    active = {n for n in all_names if is_loop_locked(store, n)}
    if not active:
        return orphans
    return {
        "states": [n for n in orphans["states"] if n not in active],
        "dirs": [n for n in orphans["dirs"] if n not in active],
        "locks": [lk for lk in orphans["locks"] if lk.removeprefix("loop-").removesuffix(".lock") not in active],
        "logs": [n for n in orphans["logs"] if n not in active],
    }


def _unlink_orphan_locks(store: Store, lock_names: Sequence[str]) -> tuple[list[str], set[str]]:
    active_locked: set[str] = set()
    pruned_locks: list[str] = []
    for lock_name in lock_names:
        lp_name = lock_name.removeprefix("loop-").removesuffix(".lock")
        if try_unlink_loop_lock(store, lock_name):
            pruned_locks.append(lock_name)
        elif is_loop_locked(store, lp_name):
            active_locked.add(lp_name)
    if pruned_locks:
        with suppress(Error, OSError):
            store.sync_dirs([".bf/locks"])
    return pruned_locks, active_locked


def _delete_orphan_files(
    store: Store, pruned_states: list[str], pruned_dirs: list[str], pruned_logs: list[str]
) -> None:
    with suppress(FileNotFoundError):
        st_dir = private_dir(store, ".bf", "state", create=False)
        for name in pruned_states:
            with suppress(FileNotFoundError):
                st_dir.delete(f"{name}.json", durable=False)
        for sub in pruned_dirs:
            with suppress(FileNotFoundError):
                st_dir.delete_tree(sub, durable=False)
        if pruned_states or pruned_dirs:
            store.sync_dirs([".bf/state"])
    if pruned_logs:
        with writer(store, name="logs.lock"), suppress(FileNotFoundError):
            logs_dir = private_dir(store, "logs", create=False)
            for log_name in pruned_logs:
                with suppress(FileNotFoundError):
                    logs_dir.delete(f"{log_name}.jsonl", durable=False)
            store.sync_dirs(["logs"])


def prune_state(store: Store, *, dry_run: bool = False) -> dict[str, Any]:
    """Remove orphaned `.bf/state/<loop>.json`, `.bf/state/<loop>/`, unlocked `.bf/locks/loop-*.lock`, and `logs/<loop>.jsonl`."""
    cfg = config.load(store)
    if dry_run:
        pruned_preview = _filter_unlocked_orphans(store, find_orphans(store, set(cfg.loops)))
        return {"ok": True, "brain": cfg.name, "pruned": pruned_preview, "dry_run": True}
    with writer(store):
        cfg = config.load(store)
        orphans = find_orphans(store, set(cfg.loops))
        if not any(orphans.values()):
            return {"ok": True, "brain": cfg.name, "pruned": orphans, "dry_run": False}
        pruned_locks, active_locked = _unlink_orphan_locks(store, orphans["locks"])
        for cand in (*orphans["states"], *orphans["dirs"], *orphans["logs"]):
            if cand not in active_locked and is_loop_locked(store, cand):
                active_locked.add(cand)
        pruned_states = [n for n in orphans["states"] if n not in active_locked]
        pruned_dirs = [d for d in orphans["dirs"] if d not in active_locked]
        pruned_logs = [lg for lg in orphans["logs"] if lg not in active_locked]
        _delete_orphan_files(store, pruned_states, pruned_dirs, pruned_logs)
    pruned = {"states": pruned_states, "dirs": pruned_dirs, "locks": pruned_locks, "logs": pruned_logs}
    return {"ok": True, "brain": cfg.name, "pruned": pruned, "dry_run": False}
