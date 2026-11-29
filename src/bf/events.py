"""Private event bus (`.bf/state/events.jsonl`), delayed timer queue (`.bf/state/timers.jsonl`), and inspection."""

from __future__ import annotations

import os
from collections.abc import Collection, Mapping, Sequence
from contextlib import suppress
from datetime import UTC, datetime
from typing import Any

from bf import models
from bf.events_log import (
    COMPACT_BYTES,
    EVENTS_FILE,
    MAX_EMIT_BATCH,
    MAX_EMIT_EVENTS,
    MAX_EVENT_LINE,
    MAX_EVENTS,
    MAX_EVENTS_FILE,
    STATE_PARTS,
    append_event,
    append_mixed_events_locked,
    emit_output_events,
    event_bounds,
    latest_event_seq,
    parse_emitted_event,
    read_events,
    read_events_meta,
    state_dir,
)
from bf.models import Error, InputError, clean, decode, encode, now_utc
from bf.storage import Store, writer

__all__ = [
    "COMPACT_BYTES",
    "EVENTS_FILE",
    "MAX_EMIT_BATCH",
    "MAX_EMIT_EVENTS",
    "MAX_EVENTS",
    "MAX_EVENTS_FILE",
    "MAX_EVENT_LINE",
    "MAX_TIMERS",
    "MAX_TIMERS_FILE",
    "STATE_PARTS",
    "TIMERS_FILE",
    "append_event",
    "emit_output_events",
    "event_bounds",
    "latest_event_seq",
    "list_events",
    "next_timer_delay",
    "parse_emitted_event",
    "parse_iso",
    "promote_due_timers",
    "read_events",
    "read_events_meta",
    "read_timers",
    "schedule_event",
    "validate_list_events_args",
]

TIMERS_FILE = "timers.jsonl"
MAX_TIMERS = 1000
MAX_TIMERS_FILE = 4 << 20
_MAX_DT = datetime.max.replace(tzinfo=UTC)


def parse_iso(raw: str) -> datetime | None:
    """Parse an aware ISO-8601 timestamp to UTC, or return `None` when missing/invalid."""
    with suppress(ValueError, OverflowError):
        if raw and (dt := datetime.fromisoformat(raw)).tzinfo is not None:
            return dt.astimezone(UTC)
    return None


def _timer_sort_key(item: Mapping[str, Any]) -> tuple[datetime, str]:
    return (parse_iso(str(item.get("deliver_at") or "")) or _MAX_DT, str(item.get("id") or ""))


def _parse_timer(raw: bytes) -> dict[str, Any] | None:
    with suppress(Error):
        stripped = raw.strip()
        if stripped and isinstance(
            parsed := decode(stripped, f".bf/state/{TIMERS_FILE}", check_duplicates=False), dict
        ):
            tid, deliver, kind, src, data = (
                parsed.get("id"),
                parsed.get("deliver_at"),
                parsed.get("kind"),
                parsed.get("source"),
                parsed.get("data"),
            )
            if (
                isinstance(tid, str)
                and tid
                and isinstance(deliver, str)
                and parse_iso(deliver) is not None
                and isinstance(kind, str)
                and models.EVENT_KIND_RE.fullmatch(kind)
                and isinstance(src, str)
                and models.NAME_RE.fullmatch(src)
                and isinstance(data, dict)
            ):
                return dict(parsed)
    return None


def _read_timers_dir(st_dir: Store) -> list[dict[str, Any]]:
    timers: list[dict[str, Any]] = []
    with suppress(FileNotFoundError):
        raw = st_dir.read(TIMERS_FILE, MAX_TIMERS_FILE)
        timers.extend(parsed for ln in raw.splitlines() if (parsed := _parse_timer(ln)))
    timers.sort(key=_timer_sort_key)
    return timers


def read_timers(store: Store) -> list[dict[str, Any]]:
    """Strictly read-only list of valid pending delayed events in `.bf/state/timers.jsonl`, sorted by UTC `deliver_at`."""
    with suppress(FileNotFoundError):
        return _read_timers_dir(state_dir(store, create=False))
    return []


def next_timer_delay(store: Store, now: datetime) -> float | None:
    """Strictly read-only seconds until the earliest pending delayed event is due, or `None` when none exist."""
    timers = read_timers(store)
    if not timers:
        return None
    dt = parse_iso(str(timers[0]["deliver_at"]))
    return max(0.0, (dt - now.astimezone(UTC)).total_seconds()) if dt is not None else None


def _plan_timer_insert(
    existing: Sequence[dict[str, Any]], timer: dict[str, Any], kind: str, source: str, dedupe_id: str
) -> tuple[dict[str, Any], bytes | None]:
    if dedupe_id:
        for item in existing:
            if (
                item.get("kind") == kind
                and item.get("source") == source
                and isinstance(item_d := item.get("data"), dict)
                and item_d.get("id") == dedupe_id
            ):
                return item, None
    if len(existing) >= MAX_TIMERS:
        raise Error(f".bf/state/{TIMERS_FILE}: exceeds {MAX_TIMERS} pending timers")
    updated = sorted([*existing, timer], key=_timer_sort_key)
    blob = b"".join(encode(item) for item in updated)
    if len(blob) > MAX_TIMERS_FILE:
        raise Error(f".bf/state/{TIMERS_FILE}: exceeds {MAX_TIMERS_FILE} bytes")
    return timer, blob


def schedule_event(
    store: Store,
    kind: str,
    source: str,
    data: Mapping[str, Any] | None = None,
    *,
    deliver_at: datetime,
    dedupe: bool = False,
    dry_run: bool = False,
    now: datetime | None = None,
    secrets: Collection[str] = (),
) -> tuple[dict[str, Any], bool]:
    """Schedule a durable delayed event in `.bf/state/timers.jsonl` for delivery at `deliver_at`."""
    clean(source, "event source")
    if not models.NAME_RE.fullmatch(source):
        raise Error("event source must start with a lowercase letter and use lowercase letters, digits, or '-'")
    clean(kind, "event kind")
    if not models.EVENT_KIND_RE.fullmatch(kind):
        raise Error("event kind must start with a lowercase letter and use lowercase letters, digits, '.', '_', or '-'")
    safe_data = models.redact_value(dict(data or {}), secrets=secrets)
    if not isinstance(safe_data, dict):
        safe_data = {}
    ts, deliver_iso = now_utc(now), now_utc(deliver_at)
    raw_id = safe_data.get("id")
    dedupe_id = raw_id if (dedupe and isinstance(raw_id, str) and raw_id) else ""
    timer = {
        "id": f"tmr-{os.urandom(6).hex()}",
        "created": ts,
        "deliver_at": deliver_iso,
        "kind": kind,
        "source": source,
        "data": safe_data,
        **({"dedupe": True} if dedupe else {}),
    }
    if len(encode(timer)) > MAX_EVENT_LINE:
        raise Error(f".bf/state/{TIMERS_FILE}: timer event exceeds {MAX_EVENT_LINE} bytes")

    if dry_run:
        res_tmr, blob = _plan_timer_insert(read_timers(store), timer, kind, source, dedupe_id)
        return res_tmr, blob is None

    with writer(store):
        st_dir = state_dir(store)
        res_tmr, blob = _plan_timer_insert(_read_timers_dir(st_dir), timer, kind, source, dedupe_id)
        if blob is not None:
            st_dir.write(TIMERS_FILE, blob, mode=0o600, durable=True)
    return res_tmr, blob is None


def promote_due_timers(store: Store, *, now: datetime | None = None) -> list[dict[str, Any]]:
    """Promote all due delayed events (`deliver_at <= now`) in one atomic locked batch into `events.jsonl`."""
    instant = datetime.now(UTC) if now is None else now.astimezone(UTC)
    try:
        ro_dir = state_dir(store, create=False)
        preview = _read_timers_dir(ro_dir)
    except FileNotFoundError:
        return []
    if not any((dt := parse_iso(str(t["deliver_at"]))) is not None and dt <= instant for t in preview):
        return []

    ts = now_utc(instant)
    with writer(store):
        st_dir = state_dir(store)
        all_timers = _read_timers_dir(st_dir)
        due: list[dict[str, Any]] = []
        pending: list[dict[str, Any]] = []
        for item in all_timers:
            dt = parse_iso(str(item["deliver_at"]))
            if dt is not None and dt <= instant:
                due.append(item)
            else:
                pending.append(item)
        if not due:
            return []
        prepared = [
            (
                str(item["source"]),
                str(item["kind"]),
                models.redact_value(dict(item["data"])),
                bool(item.get("dedupe")),
            )
            for item in due
        ]
        promoted, _ = append_mixed_events_locked(st_dir, prepared, ts=ts)
        if pending:
            st_dir.write(TIMERS_FILE, b"".join(encode(item) for item in pending), mode=0o600, durable=True)
        else:
            with suppress(FileNotFoundError):
                st_dir.delete(TIMERS_FILE, durable=True)
    return promoted


def validate_list_events_args(
    *,
    since: int | None = None,
    kind: str = "",
    source: str = "",
    limit: int = 20,
    all_items: bool = False,
) -> None:
    """Validate brain-independent `bf events` arguments, raising `InputError` on bad selectors/limits."""
    if since is not None and since < 0:
        raise InputError("--since must be a non-negative integer")
    if not all_items and not (1 <= limit <= 5000):
        raise InputError("--limit must be between 1 and 5000")
    if kind and not models.EVENT_KIND_RE.fullmatch(kind):
        raise InputError("--kind must match ^[a-z][a-z0-9._-]{0,127}$")
    if source and not models.NAME_RE.fullmatch(source):
        raise InputError("--source must use lowercase letters, digits, and hyphens")


def list_events(
    store: Store,
    brain_name: str,
    *,
    since: int | None = None,
    kind: str = "",
    source: str = "",
    timers_only: bool = False,
    limit: int = 20,
    all_items: bool = False,
) -> dict[str, Any]:
    """Strictly read-only inspection of `.bf/state/events.jsonl` or pending `.bf/state/timers.jsonl`."""
    validate_list_events_args(since=since, kind=kind, source=source, limit=limit, all_items=all_items)

    timers = read_timers(store)
    if timers_only:
        latest_seq = latest_event_seq(store)
        filtered = [
            t for t in timers if (not kind or t.get("kind") == kind) and (not source or t.get("source") == source)
        ]
        total = len(filtered)
        truncated = not all_items and total > limit
        items = filtered[:limit] if truncated else filtered
        return {
            "ok": True,
            "brain": brain_name,
            "mode": "timers",
            "events_seq": latest_seq,
            "pending_timers": len(timers),
            "count": len(items),
            "total": total,
            "truncated": truncated,
            "items": items,
        }

    evs, latest_seq, first_seq = read_events_meta(store, after_seq=0 if since is None else since, heal_cursor=False)
    filtered = [e for e in evs if (not kind or e.get("kind") == kind) and (not source or e.get("source") == source)]
    total = len(filtered)
    truncated = not all_items and total > limit
    items = (filtered[:limit] if since is not None else filtered[-limit:]) if truncated else filtered
    return {
        "ok": True,
        "brain": brain_name,
        "mode": "events",
        "events_seq": latest_seq,
        "first_seq": first_seq,
        "pending_timers": len(timers),
        "count": len(items),
        "total": total,
        "truncated": truncated,
        "items": items,
    }
