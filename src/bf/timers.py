"""Private durable one-shot event timers stored in `.bf/state/timers.json` (`0600`)."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from contextlib import nullcontext, suppress
from datetime import UTC, datetime, timedelta
from typing import Any

from bf import events, models
from bf.events import state_dir
from bf.models import Error, InputError, as_input, clean, decode, encode, now_utc, parse_iso_utc
from bf.storage import Store, writer

TIMERS_FILE = "timers.json"
_TIMERS_VERSION = 1
_MAX_TIMERS_BYTES = 1 << 20
_MAX_TIMERS = 1000
_MAX_DELAY_S = 365 * 86_400
TIMER_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}\Z")


def _check_timer_id(raw_id: str) -> str:
    tid = raw_id.strip()
    if not TIMER_ID_RE.fullmatch(tid):
        raise InputError("timer id must match ^[A-Za-z0-9_.:-]{1,128}$")
    return tid


def resolve_fire_at(*, at: str = "", in_dur: str = "", now: datetime | None = None) -> str:
    """Resolve mutually exclusive `--at ISO` or `--in DUR` into a normalized UTC ISO timestamp."""
    if bool(at) == bool(in_dur):
        raise InputError("specify exactly one of --at or --in")
    instant = datetime.now(UTC) if now is None else now.astimezone(UTC)
    if in_dur:
        secs = as_input(models.parse_duration, in_dur, "--in", maximum=_MAX_DELAY_S)
        return now_utc(instant + timedelta(seconds=secs))
    norm = as_input(models.normalize_iso_date_or_time, at.strip(), "--at")
    return f"{norm}T00:00:00Z" if len(norm) == 10 else norm


def _read_timers(store: Store) -> dict[str, dict[str, Any]]:
    try:
        raw = state_dir(store, create=False).read(TIMERS_FILE, _MAX_TIMERS_BYTES, private=True)
    except FileNotFoundError:
        return {}
    parsed = decode(raw, f".bf/state/{TIMERS_FILE}")
    if not isinstance(parsed, dict):
        raise Error(f".bf/state/{TIMERS_FILE}: expected a JSON object")
    items = parsed.get("items")
    if items is None:
        return {}
    if not isinstance(items, dict):
        raise Error(f".bf/state/{TIMERS_FILE}: items must be a JSON object")
    return {str(k): dict(v) for k, v in items.items() if isinstance(k, str) and isinstance(v, dict)}


def _save_timers(store: Store, items: Mapping[str, dict[str, Any]]) -> None:
    payload = encode({"version": _TIMERS_VERSION, "items": dict(items)})
    if len(payload) > _MAX_TIMERS_BYTES:
        raise Error(f".bf/state/{TIMERS_FILE}: exceeds {_MAX_TIMERS_BYTES} bytes")
    state_dir(store, create=True).write(TIMERS_FILE, payload, mode=0o600, durable=True)


def _validate_timer_event(kind: str, source: str, data: Mapping[str, Any] | None) -> tuple[str, str, dict[str, Any]]:
    as_input(clean, source, "event source")
    if not models.NAME_RE.fullmatch(source):
        raise InputError("--source must use lowercase letters, digits, and hyphens")
    as_input(clean, kind, "event kind")
    if not models.EVENT_KIND_RE.fullmatch(kind):
        raise InputError("event kind must match ^[a-z][a-z0-9._-]{0,127}$")
    safe_data = models.sanitize_record_strings(dict(data or {}), label="timer")
    redacted = models.redact_value(safe_data)
    if not isinstance(redacted, dict):
        raise InputError("timer data must be a JSON object")
    return kind, source, redacted


def schedule_timer(
    store: Store,
    kind: str,
    source: str,
    data: Mapping[str, Any] | None = None,
    *,
    fire_at: str,
    timer_id: str = "",
    dedupe: bool = False,
    dry_run: bool = False,
    now: datetime | None = None,
    locked: bool = False,
) -> dict[str, Any]:
    """Create or replace a durable one-shot timer in `.bf/state/timers.json`."""
    ev_kind, ev_src, ev_data = _validate_timer_event(kind, source, data)
    norm_fire = as_input(models.normalize_iso_date_or_time, fire_at.strip(), "fire_at")
    fire_iso = f"{norm_fire}T00:00:00Z" if len(norm_fire) == 10 else norm_fire
    if dedupe and (not isinstance(ev_data.get("id"), str) or not str(ev_data["id"]).strip()):
        raise InputError("--dedupe requires a non-empty string 'id' in --data")
    instant = datetime.now(UTC) if now is None else now.astimezone(UTC)
    tid = _check_timer_id(timer_id) if timer_id else f"tmr-{int(instant.timestamp())}-{os.urandom(4).hex()}"
    entry: dict[str, Any] = {
        "id": tid,
        "fire_at": fire_iso,
        "created": now_utc(instant),
        "kind": ev_kind,
        "source": ev_src,
        "data": ev_data,
        "dedupe": bool(dedupe),
    }
    if len(encode(entry)) > events.MAX_EVENT_LINE:
        raise Error(f".bf/state/{TIMERS_FILE}: timer entry exceeds {events.MAX_EVENT_LINE} bytes")
    if dry_run:
        return entry
    with nullcontext() if locked else writer(store):
        items = _read_timers(store)
        if tid not in items and len(items) >= _MAX_TIMERS:
            raise Error(f".bf/state/{TIMERS_FILE}: exceeds {_MAX_TIMERS} timers")
        items[tid] = entry
        _save_timers(store, items)
    return entry


def list_timers(
    store: Store,
    brain_name: str,
    *,
    kind: str = "",
    source: str = "",
    limit: int = 20,
    all_items: bool = False,
) -> dict[str, Any]:
    """Strictly read-only listing of pending timers sorted by `fire_at` ascending."""
    if kind and not models.EVENT_KIND_RE.fullmatch(kind):
        raise InputError("--kind must match ^[a-z][a-z0-9._-]{0,127}$")
    if source and not models.NAME_RE.fullmatch(source):
        raise InputError("--source must use lowercase letters, digits, and hyphens")
    models.check_limit(limit, all_items=all_items, label="--limit")
    items = _read_timers(store)
    matched = [
        it
        for it in items.values()
        if (not kind or it.get("kind") == kind) and (not source or it.get("source") == source)
    ]
    matched.sort(key=lambda it: (str(it.get("fire_at") or ""), str(it.get("id") or "")))
    total = len(matched)
    truncated = (not all_items) and total > limit
    selected = matched[:limit] if truncated else matched
    out = [redacted for it in selected if isinstance(redacted := models.redact_value(it), dict)]
    return {
        "ok": True,
        "brain": brain_name,
        "count": len(out),
        "total": total,
        "truncated": truncated,
        "items": out,
    }


def cancel_timer(
    store: Store,
    brain_name: str,
    timer_id: str,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Cancel a pending timer by ID."""
    tid = _check_timer_id(timer_id)
    if dry_run:
        items = _read_timers(store)
        return {"ok": True, "brain": brain_name, "id": tid, "cancelled": tid in items, "dry_run": True}
    with writer(store):
        items = _read_timers(store)
        if tid not in items:
            return {"ok": True, "brain": brain_name, "id": tid, "cancelled": False, "dry_run": False}
        del items[tid]
        _save_timers(store, items)
    return {"ok": True, "brain": brain_name, "id": tid, "cancelled": True, "dry_run": False}


def _due_entries(items: Mapping[str, dict[str, Any]], now: datetime) -> list[dict[str, Any]]:
    due: list[dict[str, Any]] = []
    for entry in items.values():
        dt = parse_iso_utc(str(entry.get("fire_at") or ""))
        if dt is not None and dt <= now:
            due.append(entry)
    due.sort(key=lambda it: (str(it.get("fire_at") or ""), str(it.get("id") or "")))
    return due


def flush_due(store: Store, *, now: datetime | None = None) -> list[dict[str, Any]]:
    """Atomically emit all timers with `fire_at <= now` and remove them from `.bf/state/timers.json`."""
    instant = datetime.now(UTC) if now is None else now.astimezone(UTC)
    with suppress(FileNotFoundError, Error, OSError):
        if not _due_entries(_read_timers(store), instant):
            return []
    emitted: list[dict[str, Any]] = []
    with writer(store):
        items = _read_timers(store)
        due = _due_entries(items, instant)
        if not due:
            return []
        for entry in due:
            tid = str(entry.get("id") or "")
            items.pop(tid, None)
            raw_data = entry.get("data")
            payload = dict(raw_data) if isinstance(raw_data, Mapping) else {}
            ev, _ = events.append_event(
                store,
                str(entry.get("kind") or "timer.fired"),
                str(entry.get("source") or "bf"),
                payload,
                dedupe=bool(entry.get("dedupe")),
                now=instant,
                locked=True,
            )
            emitted.append(ev)
        _save_timers(store, items)
    return emitted


def next_fire_delay(store: Store, now: datetime) -> float | None:
    """Return seconds until the soonest pending timer (`>= 0.5`), or `None` when none exist."""
    with suppress(FileNotFoundError, Error, OSError):
        items = _read_timers(store)
        if not items:
            return None
        utc_now = now.astimezone(UTC)
        delays: list[float] = []
        for entry in items.values():
            dt = parse_iso_utc(str(entry.get("fire_at") or ""))
            if dt is not None:
                delays.append(max(0.5, (dt - utc_now).total_seconds()))
        return min(delays) if delays else None
    return None
