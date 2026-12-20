"""Private loop unit state (`.bf/state/<loop>.json`), per-loop KV (`.bf/state/<loop>/kv.json`), and pause/reset/prune administration."""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Collection, Mapping, Sequence
from contextlib import nullcontext, suppress
from datetime import UTC, datetime, timedelta
from typing import Any

from bf import config, models
from bf.config import Config
from bf.events import latest_event_seq, state_dir
from bf.models import Error, InputError, decode, encode, now_utc, parse_iso_utc
from bf.storage import (
    Store,
    is_lock_held,
    is_loop_locked,
    private_dir,
    try_unlink_orphan_lock,
    valid_memory_sources,
    writer,
)

MAX_SUMMARY_BYTES = 4096
_KV_FILE = "kv.json"
_KV_TTL_KEY = "__bf_ttl__"
_RESERVED_STATE_FILES = frozenset({"timers", "intents"})
_KV_KEY_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}\Z")
_MAX_KV_BYTES = 1 << 20
_MAX_KV_KEYS = 1000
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
_UNIT_INT_FIELDS = (
    "runs",
    "skips",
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
    "last_event_ok",
    "last_success",
    "last_change",
    "last_scheduled",
    "deferred_since",
    "first_failed_at",
    "error",
    "paused_until",
)


def compact_summary(summary: Mapping[str, Any] | None, secrets: Sequence[str] = ()) -> dict[str, Any]:
    """Redact secrets and bound a `last_run` summary dict to at most 4 KiB on both writes and reads."""
    if not isinstance(summary, Mapping) or not summary:
        return {}
    safe = models.redact_value(dict(summary), secrets=secrets)
    if not isinstance(safe, dict):
        return {}
    if len(encode(safe)) <= MAX_SUMMARY_BYTES:
        return safe
    compact: dict[str, Any] = {k: safe[k] for k in _SUMMARY_KEEP_KEYS if k in safe}
    compact["truncated"] = True
    return compact if len(encode(compact)) <= MAX_SUMMARY_BYTES else {"truncated": True}


def int_field(doc: Mapping[str, object], key: str) -> int:
    """Return integer field `key` from a state mapping, defaulting safely to `0` on missing/wrong JSON types."""
    val = doc.get(key)
    return val if type(val) is int else 0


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
        "last_run": compact_summary(last_run) if isinstance(last_run, dict) else {},
        "event_seq": int_field(src, "event_seq"),
        **{
            k: (models.redact_secrets(v) if k == "error" and v else v) if isinstance(v := src.get(k), str) else ""
            for k in _UNIT_STR_FIELDS
            if k != "paused_until"
        },
        **{k: int_field(src, k) for k in _UNIT_INT_FIELDS},
    }


def is_paused(doc: Mapping[str, object], now: datetime) -> bool:
    """Return True if loop state `doc` is actively paused at `now` (indefinitely or before `paused_until`)."""
    if not doc.get("paused"):
        return False
    return not doc.get("paused_until") or pause_remaining(doc, now) is not None


def pause_remaining(doc: Mapping[str, object], now: datetime) -> float | None:
    """Return seconds until temporary `paused_until` expires, or `None` when unpaused or indefinitely paused."""
    if not doc.get("paused"):
        return None
    until_dt = parse_iso_utc(str(doc.get("paused_until") or ""))
    if until_dt is None:
        return None
    rem = (until_dt - now.astimezone(UTC)).total_seconds()
    return rem if rem > 0 else None


def has_unit_state(store: Store, name: str) -> bool:
    """Return True if `.bf/state/<name>.json` exists on disk as a regular file."""
    with suppress(Error, OSError, FileNotFoundError):
        return state_dir(store, create=False).exists(f"{name}.json")
    return False


def read_unit_state(store: Store, name: str) -> dict[str, Any] | None:
    """Strictly read `.bf/state/<name>.json`, returning `None` when absent and raising `Error` on corrupt/non-object files."""
    try:
        st_dir = state_dir(store, create=False)
        raw = st_dir.read(f"{name}.json", 1 << 20)
    except FileNotFoundError:
        return None
    parsed = decode(raw, f".bf/state/{name}.json")
    if not isinstance(parsed, dict):
        raise Error(f".bf/state/{name}.json: expected a JSON object")
    return dict(parsed)


def load_unit_state(
    store: Store, name: str, *, default_event_seq: int | None = None, recover: bool = False
) -> dict[str, Any]:
    """Load `.bf/state/<name>.json`, initializing `idle` when absent (or corrupt when `recover=True`)."""
    try:
        if (parsed := read_unit_state(store, name)) is not None:
            return parsed
    except Error:
        if not recover:
            raise
    seq = latest_event_seq(store) if default_event_seq is None else default_event_seq
    return default_unit_state(name, event_seq=seq)


def save_unit_state(
    store: Store, doc: Mapping[str, Any], *, locked: bool = False, durable: bool = True, sync_dir: bool | None = None
) -> None:
    """Write `.bf/state/<name>.json` atomically with `0600` permissions, capping oversized `last_run` summaries."""
    out = dict(doc)
    if isinstance(lr := out.get("last_run"), Mapping) and lr:
        out["last_run"] = compact_summary(lr)
    with nullcontext() if locked else writer(store):
        state_dir(store).write(f"{out['name']}.json", encode(out), mode=0o600, durable=durable, sync_dir=sync_dir)


def _update_loop_states(
    store: Store, targets: Sequence[str], updates: Mapping[str, Any], *, default_event_seq: int | None = None
) -> None:
    if not targets:
        return
    with writer(store):
        state_dir(store)
        cached_seq = default_event_seq
        for name in targets:
            try:
                cur = read_unit_state(store, name)
            except Error:
                cur = None
            if cur is None:
                if cached_seq is None:
                    cached_seq = latest_event_seq(store)
                cur = default_unit_state(name, event_seq=cached_seq)
            save_unit_state(store, {**cur, "name": name, **updates}, locked=True, sync_dir=False)
        store.sync_dirs([".bf/state"])


def mark_unit_state(store: Store, name: str, *, default_event_seq: int | None = None, **fields: Any) -> None:
    """Atomically read-modify-write fields on `.bf/state/<name>.json` under `writer(store)`, recovering corrupt JSON."""
    _update_loop_states(store, (name,), fields, default_event_seq=default_event_seq)


def _lock_owner_name(lock_name: str) -> tuple[str, str]:
    stem = lock_name.removesuffix(".lock")
    for kind in ("loop", "log", "source", "view"):
        pfx = f"{kind}-"
        if stem.startswith(pfx):
            return kind, stem[len(pfx) :]
    return "", stem


def _lock_loop_name(lock_name: str) -> str:
    return _lock_owner_name(lock_name)[1]


def find_orphans(
    store: Store, known_loops: Collection[str], known_sources: Collection[str] = ()
) -> dict[str, list[str]]:
    """Return orphaned `.bf/state/<loop>.json`, `.bf/state/<loop>/`, `.bf/locks/{loop,log,source,view}-*.lock`, and `logs/<loop>.jsonl`."""
    states: list[str] = []
    dirs: list[str] = []
    locks: list[str] = []
    logs: list[str] = []
    src_set = set(known_sources)
    with suppress(FileNotFoundError):
        sub_dirs, top_files = state_dir(store, create=False).subdirs("")
        dirs.extend(d for d in sub_dirs if d not in known_loops)
        states.extend(
            p[:-5]
            for p in top_files
            if p.endswith(".json") and p[:-5] not in known_loops and p[:-5] not in _RESERVED_STATE_FILES
        )
    with suppress(FileNotFoundError):
        _, lock_files = private_dir(store, ".bf", "locks", create=False).subdirs("")
        for lock_name in lock_files:
            if not lock_name.endswith(".lock"):
                continue
            kind, owner = _lock_owner_name(lock_name)
            if (
                (kind in {"loop", "log"} and owner not in known_loops)
                or (kind == "source" and owner not in src_set)
                or kind == "view"
            ):
                locks.append(lock_name)
    with suppress(FileNotFoundError):
        _, log_files = private_dir(store, "logs", create=False).subdirs("")
        logs.extend(p[:-6] for p in log_files if p.endswith(".jsonl") and p[:-6] not in known_loops)
    return {"states": sorted(states), "dirs": sorted(dirs), "locks": sorted(locks), "logs": sorted(logs)}


def make_stderr_logger(
    store: Store, name: str, run_id: str, *, secrets: Collection[str] = ()
) -> Callable[[bytes], str]:
    """Return a line callback redacting forwarded secrets before persisting to `logs/` (PEM filtered by `proc.drain_tail`)."""
    secret_tuple = models.normalize_secrets(secrets)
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


def _check_known_loop(store: Store, name: str) -> Config:
    if not models.NAME_RE.fullmatch(name):
        raise InputError("loop name must use lowercase letters, digits, and hyphens")
    cfg = config.load(store)
    if name not in cfg.loops:
        raise InputError(f"unknown loop {name!r} in bf.yaml")
    return cfg


def show_loop_state(store: Store, name: str, *, now: datetime | None = None) -> dict[str, Any]:
    """Strictly read-only O(1) inspection of one configured loop's `.bf/state/<loop>.json`."""
    cfg = _check_known_loop(store, name)
    raw = read_unit_state(store, name)
    instant = datetime.now(UTC) if now is None else now.astimezone(UTC)
    doc = normalize_unit_state(name, raw, now=instant)
    return {"ok": True, "brain": cfg.name, "loop": name, "exists": raw is not None, "state": doc}


def _check_kv_key(key: str) -> str:
    cleaned = key.strip()
    if cleaned == _KV_TTL_KEY or not _KV_KEY_RE.fullmatch(cleaned):
        raise InputError("KV key must match ^[A-Za-z0-9_.-]{1,128}$ and not be reserved")
    return cleaned


def resolve_kv_loop(store: Store, loop: str = "") -> tuple[Config, str]:
    """Resolve loop name from explicit `loop` or `BF_LOOP`, verifying it exists in `bf.yaml`."""
    name = (loop or os.environ.get("BF_LOOP", "")).strip()
    if not name:
        raise InputError("pass --loop LOOP or run inside a loop with BF_LOOP set")
    return _check_known_loop(store, name), name


def _read_kv_map(store: Store, loop_name: str) -> tuple[bool, dict[str, Any]]:
    try:
        lp_dir = private_dir(store, ".bf", "state", loop_name, create=False)
        raw = lp_dir.read(_KV_FILE, _MAX_KV_BYTES, private=True)
    except FileNotFoundError:
        return False, {}
    parsed = decode(raw, f".bf/state/{loop_name}/{_KV_FILE}")
    if not isinstance(parsed, dict):
        raise Error(f".bf/state/{loop_name}/{_KV_FILE}: expected a JSON object")
    return True, dict(parsed)


def _prune_kv_ttl(data: Mapping[str, Any], now: datetime) -> dict[str, Any]:
    raw_ttl = data.get(_KV_TTL_KEY)
    ttl_map = (
        {str(k): str(v) for k, v in raw_ttl.items() if isinstance(k, str) and isinstance(v, str)}
        if isinstance(raw_ttl, Mapping)
        else {}
    )
    out: dict[str, Any] = {}
    kept_ttl: dict[str, str] = {}
    for k, v in data.items():
        if k == _KV_TTL_KEY:
            continue
        exp_raw = ttl_map.get(k)
        if exp_raw:
            exp_dt = parse_iso_utc(exp_raw)
            if exp_dt is not None and exp_dt <= now:
                continue
            if exp_dt is not None:
                kept_ttl[k] = exp_raw
        out[k] = v
    if kept_ttl:
        out[_KV_TTL_KEY] = kept_ttl
    return out


def kv_get(store: Store, loop: str = "", key: str = "", *, now: datetime | None = None) -> dict[str, Any]:
    """Strictly read-only read of one key (or all keys) from `.bf/state/<loop>/kv.json`, ignoring expired TTL entries."""
    cfg, lp = resolve_kv_loop(store, loop)
    exists, raw_data = _read_kv_map(store, lp)
    instant = datetime.now(UTC) if now is None else now.astimezone(UTC)
    pruned = _prune_kv_ttl(raw_data, instant)
    data = {k: v for k, v in pruned.items() if k != _KV_TTL_KEY}
    if key:
        ck = _check_kv_key(key)
        found = ck in data
        return {"ok": True, "brain": cfg.name, "loop": lp, "key": ck, "exists": found, "value": data.get(ck)}
    return {"ok": True, "brain": cfg.name, "loop": lp, "exists": exists, "count": len(data), "items": data}


def _next_kv_map(
    cur: Mapping[str, Any], ck: str, safe_val: Any, ttl_s: int | None, instant: datetime, lp: str
) -> tuple[dict[str, Any], str]:
    nxt = _prune_kv_ttl(cur, instant)
    raw_ttl = nxt.get(_KV_TTL_KEY)
    ttl_map = dict(raw_ttl) if isinstance(raw_ttl, Mapping) else {}
    nxt[ck] = safe_val
    expires_at = ""
    if ttl_s is not None:
        expires_at = now_utc(instant + timedelta(seconds=ttl_s))
        ttl_map[ck] = expires_at
    else:
        ttl_map.pop(ck, None)
    if ttl_map:
        nxt[_KV_TTL_KEY] = ttl_map
    else:
        nxt.pop(_KV_TTL_KEY, None)
    user_keys = len(nxt) - int(_KV_TTL_KEY in nxt)
    if user_keys > _MAX_KV_KEYS:
        raise InputError(f".bf/state/{lp}/{_KV_FILE}: exceeds {_MAX_KV_KEYS} keys")
    if len(encode(nxt)) > _MAX_KV_BYTES:
        raise Error(f".bf/state/{lp}/{_KV_FILE}: exceeds {_MAX_KV_BYTES} bytes")
    return nxt, expires_at


def kv_set(
    store: Store,
    key: str,
    value: Any,
    *,
    loop: str = "",
    ttl: str = "",
    dry_run: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Atomically store a sanitized value under `key` in `.bf/state/<loop>/kv.json` (`0600`, confined, optional `--ttl`)."""
    cfg, lp = resolve_kv_loop(store, loop)
    ck = _check_kv_key(key)
    ttl_s = models.as_input(models.parse_duration, ttl, "--ttl", maximum=365 * 86_400) if ttl else None
    safe_val = models.sanitize_record_strings(value, label="kv")
    instant = datetime.now(UTC) if now is None else now.astimezone(UTC)
    if dry_run:
        _, cur = _read_kv_map(store, lp)
        _, expires_at = _next_kv_map(cur, ck, safe_val, ttl_s, instant, lp)
        return {
            "ok": True,
            "brain": cfg.name,
            "loop": lp,
            "key": ck,
            "value": safe_val,
            **({"expires_at": expires_at} if expires_at else {}),
            "dry_run": True,
        }
    with writer(store):
        _, cur = _read_kv_map(store, lp)
        nxt, expires_at = _next_kv_map(cur, ck, safe_val, ttl_s, instant, lp)
        lp_dir = private_dir(store, ".bf", "state", lp, create=True)
        lp_dir.write(_KV_FILE, encode(nxt), mode=0o600, durable=True)
    return {
        "ok": True,
        "brain": cfg.name,
        "loop": lp,
        "key": ck,
        "value": safe_val,
        **({"expires_at": expires_at} if expires_at else {}),
        "dry_run": False,
    }


def kv_delete(
    store: Store, key: str, *, loop: str = "", dry_run: bool = False, now: datetime | None = None
) -> dict[str, Any]:
    """Atomically delete `key` from `.bf/state/<loop>/kv.json` when present."""
    cfg, lp = resolve_kv_loop(store, loop)
    ck = _check_kv_key(key)
    instant = datetime.now(UTC) if now is None else now.astimezone(UTC)
    if dry_run:
        _, cur = _read_kv_map(store, lp)
        pruned = _prune_kv_ttl(cur, instant)
        return {"ok": True, "brain": cfg.name, "loop": lp, "key": ck, "deleted": ck in pruned, "dry_run": True}
    with writer(store):
        exists, cur = _read_kv_map(store, lp)
        if not exists:
            return {"ok": True, "brain": cfg.name, "loop": lp, "key": ck, "deleted": False, "dry_run": False}
        nxt = _prune_kv_ttl(cur, instant)
        deleted = ck in nxt
        if not deleted and nxt == cur:
            return {"ok": True, "brain": cfg.name, "loop": lp, "key": ck, "deleted": False, "dry_run": False}
        nxt.pop(ck, None)
        if isinstance(raw_ttl := nxt.get(_KV_TTL_KEY), Mapping):
            ttl_map = dict(raw_ttl)
            ttl_map.pop(ck, None)
            if ttl_map:
                nxt[_KV_TTL_KEY] = ttl_map
            else:
                nxt.pop(_KV_TTL_KEY, None)
        lp_dir = private_dir(store, ".bf", "state", lp, create=True)
        lp_dir.write(_KV_FILE, encode(nxt), mode=0o600, durable=True)
    return {"ok": True, "brain": cfg.name, "loop": lp, "key": ck, "deleted": deleted, "dry_run": False}


def _clear_error_fields(raw: Mapping[str, Any], name: str, *, now_iso: str) -> dict[str, Any]:
    cur_status = str(raw.get("status") or "idle")
    has_ok = bool(str(raw.get("last_success") or ""))
    next_status = ("ok" if has_ok else "idle") if cur_status in {"failed", "deferred"} else cur_status
    raw_lr = raw.get("last_run")
    clean_lr = (
        {k: v for k, v in raw_lr.items() if k not in {"incomplete", "incomplete_missed"}}
        if isinstance(raw_lr, Mapping)
        else {}
    )
    return {
        **raw,
        "name": name,
        "status": next_status,
        "updated": now_iso,
        "deferred_since": "",
        "first_failed_at": "",
        "error": "",
        "consecutive_failures": 0,
        "schedule_failures": 0,
        "event_failures": 0,
        "incomplete_runs": 0,
        "dead_lettered": 0,
        "last_dead_letter_seq": 0,
        "pending_events_missed": 0,
        "last_schedule_end": "",
        "last_event_end": "",
        "last_run": clean_lr,
    }


def reset_loops(
    store: Store,
    selectors: Sequence[str],
    *,
    all_loops: bool = False,
    errors_only: bool = False,
    dry_run: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Reset `.bf/state/<loop>.json` to idle anchored at `latest_event_seq()`, or clear only error/backoff/lag state (`errors_only`)."""
    cfg, targets = _select_state_targets(store, selectors, all_loops=all_loops)
    if dry_run:
        extra: dict[str, Any] = {"errors_only": True} if errors_only else {"event_seq": latest_event_seq(store)}
        return {"ok": True, "brain": cfg.name, "reset": targets, **extra, "dry_run": True}
    with writer(store):
        if errors_only:
            ts = now_utc(now)
            docs = [
                _clear_error_fields(raw, name, now_iso=ts)
                for name in targets
                if (raw := read_unit_state(store, name)) is not None
            ]
            extra = {"errors_only": True}
        else:
            cur_seq = latest_event_seq(store)
            docs = [default_unit_state(name, event_seq=cur_seq) for name in targets]
            extra = {"event_seq": cur_seq}
        for doc in docs:
            save_unit_state(store, doc, locked=True, sync_dir=False)
        if docs:
            store.sync_dirs([".bf/state"])
    return {"ok": True, "brain": cfg.name, "reset": targets, **extra, "dry_run": False}


def _exclude_active_orphans(orphans: dict[str, list[str]], active: set[str]) -> dict[str, list[str]]:
    if not active:
        return orphans
    return {
        k: [it for it in vals if (_lock_loop_name(it) if k == "locks" else it) not in active]
        for k, vals in orphans.items()
    }


def _unlink_orphan_locks(store: Store, lock_names: Sequence[str]) -> tuple[list[str], set[str]]:
    active_locked: set[str] = set()
    pruned_locks: list[str] = []
    for lock_name in lock_names:
        kind, owner = _lock_owner_name(lock_name)
        if try_unlink_orphan_lock(store, lock_name):
            pruned_locks.append(lock_name)
        elif kind in {"loop", "log"} and is_lock_held(store, lock_name):
            active_locked.add(owner)
    if pruned_locks:
        with suppress(Error, OSError):
            store.sync_dirs([".bf/locks"])
    return pruned_locks, active_locked


def _delete_orphan_files(store: Store, pruned: Mapping[str, list[str]]) -> None:
    with suppress(FileNotFoundError):
        st_dir = state_dir(store, create=False)
        for name in pruned["states"]:
            with suppress(FileNotFoundError):
                st_dir.delete(f"{name}.json", durable=False)
        for sub in pruned["dirs"]:
            with suppress(FileNotFoundError):
                st_dir.delete_tree(sub, durable=False)
        if pruned["states"] or pruned["dirs"]:
            store.sync_dirs([".bf/state"])
    if pruned["logs"]:
        with suppress(FileNotFoundError):
            logs_dir = private_dir(store, "logs", create=False)
            for log_name in pruned["logs"]:
                with writer(store, name=f"log-{log_name}.lock", subdir="locks"), suppress(FileNotFoundError):
                    logs_dir.delete(f"{log_name}.jsonl", durable=False)
                try_unlink_orphan_lock(store, f"log-{log_name}.lock")
            store.sync_dirs(["logs"])


def _known_sources_for_prune(store: Store, cfg: Config) -> set[str]:
    return set(cfg.sources) | {lp.ingest for lp in cfg.loops.values() if lp.ingest} | set(valid_memory_sources(store))


def prune_state(store: Store, *, dry_run: bool = False) -> dict[str, Any]:
    """Remove orphaned `.bf/state/<loop>.json`, `.bf/state/<loop>/`, unlocked `.bf/locks/{loop,log,source,view}-*.lock`, and `logs/<loop>.jsonl`."""
    cfg = config.load(store)
    if dry_run:
        orphans = find_orphans(store, set(cfg.loops), _known_sources_for_prune(store, cfg))
        loop_names = {*orphans["states"], *orphans["dirs"], *orphans["logs"]}
        active_loops = {n for n in loop_names if is_loop_locked(store, n)}
        filtered_locks = [lk for lk in orphans["locks"] if not is_lock_held(store, lk)]
        return {
            "ok": True,
            "brain": cfg.name,
            "pruned": {**_exclude_active_orphans(orphans, active_loops), "locks": filtered_locks},
            "dry_run": True,
        }
    with writer(store):
        cfg = config.load(store)
        orphans = find_orphans(store, set(cfg.loops), _known_sources_for_prune(store, cfg))
        if not any(orphans.values()):
            return {"ok": True, "brain": cfg.name, "pruned": orphans, "dry_run": False}
        pruned_locks, active_locked = _unlink_orphan_locks(store, orphans["locks"])
        non_lock = {*orphans["states"], *orphans["dirs"], *orphans["logs"]}
        active_locked.update(n for n in non_lock - active_locked if is_loop_locked(store, n))
        pruned = {**_exclude_active_orphans(orphans, active_locked), "locks": pruned_locks}
        _delete_orphan_files(store, pruned)
    return {"ok": True, "brain": cfg.name, "pruned": pruned, "dry_run": False}
