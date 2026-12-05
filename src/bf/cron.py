"""Schedule evaluation, jittered backoff, overdue detection, and 5-field POSIX cron exports."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Protocol

from bf.cron_expr import (
    CronSpec as CronSpec,
)
from bf.cron_expr import (
    is_valid_cron as is_valid_cron,
)
from bf.cron_expr import (
    next_cron as next_cron,
)
from bf.cron_expr import (
    parse_cron as parse_cron,
)
from bf.cron_expr import (
    prev_cron as prev_cron,
)
from bf.cron_expr import (
    resolve_tz as resolve_tz,
)
from bf.models import parse_iso_utc


@dataclass(frozen=True)
class ScheduleSpec:
    raw: str
    every: int | None = None
    cron: str = ""
    backfill: int | None = None
    overlap: int | None = None


class _ScheduledLoop(Protocol):
    @property
    def enabled(self) -> bool: ...
    @property
    def mode(self) -> str: ...
    @property
    def schedules(self) -> tuple[ScheduleSpec, ...]: ...
    @property
    def backfill(self) -> int: ...
    @property
    def overlap(self) -> int: ...


_MIN_BACKOFF_CAP = 3600
_MAX_BACKOFF_CAP = 21_600


def backoff_cap(loop: _ScheduledLoop) -> int:
    """Cap consecutive-failure backoff between 1h and 6h (`2 * min(every)` when > 30m) to avoid offline retry storms."""
    base = min((s.every for s in loop.schedules if s.every is not None), default=0)
    return min(max(base * 2, _MIN_BACKOFF_CAP), _MAX_BACKOFF_CAP)


def _jittered_backoff_remaining(
    seed_prefix: str, attempts: int, last_end: str, *, base_secs: int, max_shift: int, cap: int, now: datetime
) -> float:
    last_dt = parse_iso_utc(last_end) if attempts > 0 else None
    if last_dt is None:
        return 0.0
    raw_wait = min(base_secs * (1 << min(attempts - 1, max_shift)), cap)
    seed = f"{seed_prefix}:{attempts}:{last_end}".encode()
    jitter = 0.85 + 0.15 * (int.from_bytes(hashlib.sha256(seed).digest()[:4], "big") / 0xFFFFFFFF)
    return max(0.0, raw_wait * jitter - max(0.0, (now - last_dt).total_seconds()))


def backoff_remaining(doc: Mapping[str, object], cap: int, now: datetime) -> float:
    raw_sf = doc.get("schedule_failures")
    ev_f = int(ev_v) if type(ev_v := doc.get("event_failures")) is int else 0
    dl_n = int(dl_v) if type(dl_v := doc.get("dead_lettered")) is int else 0
    consec = int(val) if type(val := doc.get("consecutive_failures")) is int else 0
    fails = raw_sf if type(raw_sf) is int and (raw_sf > 0 or ev_f > 0 or dl_n > 0) else consec
    incomp = int(iv) if type(iv := doc.get("incomplete_runs")) is int else 0
    last_end = str(doc.get("last_schedule_end") or doc.get("last_end") or "")
    return _jittered_backoff_remaining(
        str(doc.get("name", "")), max(fails, incomp), last_end, base_secs=60, max_shift=10, cap=cap, now=now
    )


def event_backoff_remaining(doc: Mapping[str, object], now: datetime) -> float:
    """Short exponential retry backoff (`10s..60s`) for failing event triggers, isolated from schedule failures."""
    ev_fails = int(val) if type(val := doc.get("event_failures")) is int else 0
    last_end = str(doc.get("last_event_end") or doc.get("last_end") or "")
    return _jittered_backoff_remaining(
        f"{doc.get('name', '')}:ev", ev_fails, last_end, base_secs=10, max_shift=6, cap=60, now=now
    )


def sched_anchor(doc: Mapping[str, object], sched: ScheduleSpec | None = None) -> str:
    if sched is not None and isinstance(sl := doc.get("schedule_last"), Mapping) and sl:
        return str(sl.get(sched.raw) or "")
    return str(doc.get("last_scheduled") or "")


def schedule_window_start(
    loop: _ScheduledLoop,
    state_doc: Mapping[str, object],
    instant: datetime,
    *,
    trigger: str,
    schedules: Sequence[ScheduleSpec] = (),
) -> datetime:
    """Compute `BF_START` across matched schedules (picking the widest/earliest window) or manual/event fallback."""
    cap = instant - timedelta(seconds=1)
    if trigger == "schedule" and schedules:
        starts: list[datetime] = []
        for sched in schedules:
            bf_s = loop.backfill if sched.backfill is None else sched.backfill
            ov_s = loop.overlap if sched.overlap is None else sched.overlap
            last_dt = parse_iso_utc(sched_anchor(state_doc, sched))
            starts.append(min((last_dt or instant) - timedelta(seconds=ov_s if last_dt else bf_s), cap))
        return min(starts)
    last_dt = parse_iso_utc(str(state_doc.get("last_success") or ""))
    return min((last_dt or instant) - timedelta(seconds=loop.overlap if last_dt else loop.backfill), cap)


def due_schedules(
    loop: _ScheduledLoop,
    state_doc: Mapping[str, object],
    now: datetime,
    *,
    tz_name: str = "UTC",
    ignore_backoff: bool = False,
) -> tuple[ScheduleSpec, ...]:
    """Return all currently due `ScheduleSpec`s for `loop` (empty when backed off or none due)."""
    if not loop.schedules or (not ignore_backoff and backoff_remaining(state_doc, backoff_cap(loop), now) > 0):
        return ()
    tz, local_now, due = None, None, []
    for sched in loop.schedules:
        last_dt = parse_iso_utc(sched_anchor(state_doc, sched))
        if sched.every is not None:
            if last_dt is None or (now - last_dt).total_seconds() >= sched.every:
                due.append(sched)
            continue
        if tz is None or local_now is None:
            tz = resolve_tz(tz_name)
            local_now = now.astimezone(tz)
        with suppress(ValueError, KeyError, TypeError):
            if last_dt is None or last_dt.astimezone(UTC) < prev_cron(sched.cron, local_now).astimezone(UTC):
                due.append(sched)
    return tuple(due)


def next_schedule_delay(
    loop: _ScheduledLoop, state_doc: Mapping[str, object], now: datetime, *, tz_name: str = "UTC"
) -> float | None:
    """Return seconds until `loop`'s earliest next schedule or backoff expiry, or `None` if unscheduled."""
    if not loop.schedules:
        return None
    if (backoff_rem := backoff_remaining(state_doc, backoff_cap(loop), now)) > 0:
        return backoff_rem
    utc_now = now.astimezone(UTC)
    tz: tzinfo | None = None
    local_now: datetime | None = None
    soonest: float | None = None
    for sched in loop.schedules:
        if (last_dt := parse_iso_utc(sched_anchor(state_doc, sched))) is None:
            return 0.5
        if sched.every is not None:
            rem = max(0.5, sched.every - (now - last_dt).total_seconds())
            soonest = rem if soonest is None else min(soonest, rem)
        else:
            if tz is None or local_now is None:
                tz = resolve_tz(tz_name)
                local_now = utc_now.astimezone(tz)
            with suppress(ValueError, KeyError, TypeError):
                if last_dt.astimezone(UTC) < prev_cron(sched.cron, local_now).astimezone(UTC):
                    return 0.5
                rem = max(0.5, (next_cron(sched.cron, local_now).astimezone(UTC) - utc_now).total_seconds())
                soonest = rem if soonest is None else min(soonest, rem)
    return soonest


def is_schedule_overdue(
    loop: _ScheduledLoop, state_doc: Mapping[str, object], now: datetime, *, tz_name: str = "UTC"
) -> bool:
    """Return True when an enabled scheduled loop missed >= max(3*every, every+1h) or >= 2h past a missed cron fire."""
    if not loop.enabled or loop.mode == "daemon" or not loop.schedules:
        return False
    last_ok = parse_iso_utc(str(state_doc.get("last_success") or ""))
    utc_now = now.astimezone(UTC)
    tz: tzinfo | None = None
    for sched in loop.schedules:
        anchor = parse_iso_utc(sched_anchor(state_doc, sched)) or last_ok
        if anchor is None:
            continue
        anchor_utc = anchor.astimezone(UTC)
        if sched.every is not None:
            grace = max(sched.every * 3, sched.every + 3600)
            if (utc_now - anchor_utc).total_seconds() >= grace:
                return True
        else:
            if tz is None:
                tz = resolve_tz(tz_name)
            with suppress(ValueError, KeyError, TypeError):
                first_missed = next_cron(sched.cron, anchor_utc.astimezone(tz)).astimezone(UTC)
                if first_missed <= utc_now and (utc_now - first_missed).total_seconds() >= 7200:
                    return True
    return False
