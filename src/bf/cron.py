"""Zero-dependency 5-field POSIX cron & @macro parser, DST-aware evaluator, schedule backoff, and overdue detection."""

from __future__ import annotations

import calendar
import hashlib
import re
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from functools import cache
from typing import Protocol
from zoneinfo import ZoneInfo

from bf.models import parse_iso_utc

_MACROS: dict[str, str] = {
    "@yearly": "0 0 1 1 *",
    "@annually": "0 0 1 1 *",
    "@monthly": "0 0 1 * *",
    "@weekly": "0 0 * * 0",
    "@daily": "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@hourly": "0 * * * *",
}
_MONTHS = {
    m: i for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)
}
_DOWS = {"sun": 0, "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6}
_MIN_BACKOFF_CAP = 3600
_MAX_BACKOFF_CAP = 21_600
_ACTIVE_HOURS_RE = re.compile(r"^([01][0-9]|2[0-3]):([0-5][0-9])-([01][0-9]|2[0-3]):([0-5][0-9])\Z")


def parse_active_hours(raw: str) -> tuple[int, int]:
    """Parse `'HH:MM-HH:MM'` into `(start_minutes, end_minutes)` (`0..1439`, `start != end`)."""
    match = _ACTIVE_HOURS_RE.fullmatch(raw.strip())
    if match is None:
        raise ValueError(f"active_hours {raw!r} must use HH:MM-HH:MM (24-hour clock)")
    start_m = int(match[1]) * 60 + int(match[2])
    end_m = int(match[3]) * 60 + int(match[4])
    if start_m == end_m:
        raise ValueError(f"active_hours {raw!r} start and end must differ")
    return start_m, end_m


def in_active_hours(window: tuple[int, int], local_dt: datetime) -> bool:
    """True when `local_dt`'s wall-clock minute falls inside `[start, end)` (supports overnight wrap)."""
    start_m, end_m = window
    cur = local_dt.hour * 60 + local_dt.minute
    return (start_m <= cur < end_m) if start_m < end_m else (cur >= start_m or cur < end_m)


def active_hours_delay(window: tuple[int, int], now: datetime, tz: tzinfo) -> float:
    """Return `0.0` when `now` in `tz` is inside `window`, else seconds until the next window start."""
    utc_now = now.astimezone(UTC)
    local_now = utc_now.astimezone(tz)
    if in_active_hours(window, local_now):
        return 0.0
    start_h, start_m = divmod(window[0], 60)
    base_day = local_now.date()
    cands = [
        inst
        for offset in (0, 1, 2)
        for day in (base_day + timedelta(days=offset),)
        for inst in _to_utc_instants(day.year, day.month, day.day, start_h, start_m, tz)
        if inst > utc_now
    ]
    return max(0.5, (min(cands) - utc_now).total_seconds()) if cands else 60.0


@dataclass(frozen=True, slots=True)
class CronSpec:
    minutes: frozenset[int]
    hours: frozenset[int]
    doms: frozenset[int]
    months: frozenset[int]
    dows: frozenset[int]
    dom_wild: bool
    dow_wild: bool


@dataclass(frozen=True, slots=True)
class ScheduleSpec:
    raw: str
    every: int | None = None
    cron: str = ""
    backfill: int | None = None
    overlap: int | None = None
    max_delay: int | None = None
    active_hours: tuple[int, int] | None = None
    name: str = ""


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


def _parse_val(tok: str, lo: int, hi: int, names: dict[str, int] | None, *, dow: bool = False) -> int:
    low = tok.lower()
    if names and low in names:
        return names[low]
    if not low.isdigit():
        raise ValueError(f"invalid cron token {tok!r}")
    val = int(low)
    if dow and val == 7:
        return 0
    if val < lo or val > hi:
        raise ValueError(f"cron value {val} out of range {lo}..{hi}")
    return val


def _parse_range(base: str, step: int, lo: int, hi: int, names: dict[str, int] | None, *, dow: bool) -> list[int]:
    a_s, _, b_s = base.partition("-")
    if "-" in b_s:
        raise ValueError(f"invalid cron range {base!r}")
    top = 7 if dow else hi
    a = _parse_val(a_s, 0 if dow else lo, top, names, dow=False)
    b = _parse_val(b_s, 0 if dow else lo, top, names, dow=False)
    if dow and b == 0 and b_s.lower() == "sun" and a > 0:
        b = 7
    if a > b:
        raise ValueError(f"invalid cron range {base!r}")
    return [v % 7 if dow else v for v in range(a, b + 1, step)]


def _parse_field(
    field: str, lo: int, hi: int, names: dict[str, int] | None = None, *, dow: bool = False
) -> tuple[frozenset[int], bool]:
    raw = field.strip()
    is_wild = raw == "*"
    out: set[int] = set()
    for part in raw.split(","):
        if not part:
            raise ValueError(f"empty list item in {field!r}")
        base, sep, step_s = part.partition("/")
        step = 1
        if sep and (not step_s.isdigit() or (step := int(step_s)) < 1):
            raise ValueError(f"invalid cron step {step_s!r}")
        if base == "*":
            out.update(range(lo, hi + 1, step))
        elif "-" in base:
            out.update(_parse_range(base, step, lo, hi, names, dow=dow))
        elif sep:
            start = _parse_val(base, lo, hi, names, dow=dow)
            out.update(range(start, hi + 1, step))
        else:
            out.add(_parse_val(base, lo, hi, names, dow=dow))
    return frozenset(out), is_wild


@cache
def parse_cron(expr: str) -> CronSpec:
    """Parse a 5-field POSIX cron expression or `@macro` into a compiled `CronSpec`."""
    norm = " ".join(expr.strip().split())
    if norm.startswith("@"):
        if (expanded := _MACROS.get(norm.lower())) is None:
            raise ValueError(f"unknown cron macro {norm!r}")
        norm = expanded
    parts = norm.split(" ")
    if len(parts) != 5:
        raise ValueError("cron requires 5 whitespace-separated fields or @macro")
    mins, _ = _parse_field(parts[0], 0, 59)
    hrs, _ = _parse_field(parts[1], 0, 23)
    doms, dom_wild = _parse_field(parts[2], 1, 31)
    months, _ = _parse_field(parts[3], 1, 12, _MONTHS)
    dows, dow_wild = _parse_field(parts[4], 0, 6, _DOWS, dow=True)
    # Reject unreachable dates (e.g. Feb 30) across leap and non-leap years.
    valid_day = any(d <= calendar.monthrange(yr, mo)[1] for yr in (2024, 2025) for mo in months for d in doms)
    if not valid_day:
        raise ValueError(f"cron expression {expr!r} matches no valid calendar date")
    return CronSpec(mins, hrs, doms, months, dows, dom_wild, dow_wild)


def is_valid_cron(expr: str) -> bool:
    try:
        parse_cron(expr)
    except ValueError:
        return False
    return True


def _day_matches(spec: CronSpec, year: int, month: int, day: int) -> bool:
    # Python Mon=0..Sun=6 -> POSIX cron Sun=0..Sat=6.
    dom_ok = day in spec.doms
    dow_ok = (calendar.weekday(year, month, day) + 1) % 7 in spec.dows
    return (dom_ok and dow_ok) if (spec.dom_wild or spec.dow_wild) else (dom_ok or dow_ok)


def _to_utc_instants(year: int, month: int, day: int, hour: int, minute: int, tz: tzinfo) -> tuple[datetime, ...]:
    """Resolve local wall-clock `(y, m, d, H, M)` in `tz` to 1 or 2 UTC instants (handling DST spring-forward and fall-back)."""
    if not isinstance(tz, ZoneInfo):
        return (datetime(year, month, day, hour, minute, tzinfo=UTC),)
    utc0 = datetime(year, month, day, hour, minute, tzinfo=tz, fold=0).astimezone(UTC)
    utc1 = datetime(year, month, day, hour, minute, tzinfo=tz, fold=1).astimezone(UTC)
    if utc1 != utc0:
        wall = (year, month, day, hour, minute)
        if utc0.astimezone(tz).timetuple()[:5] == wall == utc1.astimezone(tz).timetuple()[:5]:
            return (utc0, utc1) if utc0 < utc1 else (utc1, utc0)
    # Spring-forward gaps fire once at the transition instant (Vixie cron behavior).
    return (utc0,)


def _step_unit(outer: int, cur: int, vals: list[int], *, forward: bool) -> tuple[int, int]:
    nxt = next((v for v in vals if (v > cur if forward else v < cur)), None)
    return (outer + (1 if forward else -1), vals[0]) if nxt is None else (outer, nxt)


def _best_instant(
    y: int, mo: int, d: int, h: int, mins: list[int], tz: tzinfo, utc_ref: datetime, *, forward: bool
) -> datetime | None:
    # Scan all minutes and both DST folds so repeated fall-back hours stay exact.
    cands = (
        inst
        for mn in mins
        for inst in _to_utc_instants(y, mo, d, h, mn, tz)
        if (inst > utc_ref if forward else inst <= utc_ref)
    )
    return min(cands, default=None) if forward else max(cands, default=None)


def _search_cron(expr: str, when: datetime, *, forward: bool) -> datetime:
    spec = parse_cron(expr)
    tz = when.tzinfo if isinstance(when.tzinfo, ZoneInfo) else UTC
    utc_ref = when.astimezone(UTC)
    step = 1 if forward else -1
    # Offset by 2h in ZoneInfo so DST spring-forward gaps and fall-back folds are never skipped.
    seed = (
        (utc_ref + timedelta(hours=-2 * step))
        if isinstance(tz, ZoneInfo)
        else (utc_ref.replace(second=0, microsecond=0) + (timedelta(minutes=1) if forward else timedelta()))
    )
    cur = seed.astimezone(tz)
    y, mo, d, h = cur.year, cur.month, cur.day, cur.hour
    limit_year = y + 8 * step
    hrs = sorted(spec.hours, reverse=not forward)
    mins = sorted(spec.minutes, reverse=not forward)
    months = sorted(spec.months, reverse=not forward)
    edge_hr = hrs[0]

    while (y <= limit_year) if forward else (y >= limit_year):
        if mo not in spec.months:
            y, mo = _step_unit(y, mo, months, forward=forward)
            d, h = (1 if forward else calendar.monthrange(y, mo)[1]), edge_hr
            continue
        if (d > calendar.monthrange(y, mo)[1]) if forward else (d < 1):
            y, mo = ((y + 1, 1) if mo == 12 else (y, mo + 1)) if forward else ((y - 1, 12) if mo == 1 else (y, mo - 1))
            d, h = (1 if forward else calendar.monthrange(y, mo)[1]), edge_hr
            continue
        if not _day_matches(spec, y, mo, d):
            d, h = d + step, edge_hr
            continue
        if h in spec.hours and (best := _best_instant(y, mo, d, h, mins, tz, utc_ref, forward=forward)) is not None:
            return best.astimezone(tz)
        d, h = _step_unit(d, h, hrs, forward=forward)
    raise ValueError(f"no {'next' if forward else 'previous'} fire time for cron expression {expr!r}")


def next_cron(expr: str, when: datetime) -> datetime:
    """Return the earliest fire time strictly after `when` matching `expr` in `when.tzinfo`."""
    return _search_cron(expr, when, forward=True)


def prev_cron(expr: str, when: datetime) -> datetime:
    """Return the latest fire time at or before `when` matching `expr` in `when.tzinfo`."""
    return _search_cron(expr, when, forward=False)


def resolve_tz(name: str) -> tzinfo:
    """Return `datetime.UTC` for `'UTC'` (works without system tzdata) or `ZoneInfo(name)` for IANA zones."""
    return UTC if name == "UTC" else ZoneInfo(name)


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


def _int_opt(doc: Mapping[str, object], key: str, default: int = 0) -> int:
    return val if type(val := doc.get(key)) is int else default


def backoff_remaining(doc: Mapping[str, object], cap: int, now: datetime) -> float:
    fails = _int_opt(doc, "schedule_failures", _int_opt(doc, "consecutive_failures"))
    incomp = _int_opt(doc, "incomplete_runs")
    last_end = str(doc.get("last_schedule_end") or doc.get("last_end") or "")
    return _jittered_backoff_remaining(
        str(doc.get("name", "")), max(fails, incomp), last_end, base_secs=60, max_shift=10, cap=cap, now=now
    )


def event_backoff_remaining(doc: Mapping[str, object], now: datetime) -> float:
    """Short exponential retry backoff (`10s..60s`) for failing event triggers, isolated from schedule failures."""
    last_end = str(doc.get("last_event_end") or doc.get("last_end") or "")
    return _jittered_backoff_remaining(
        f"{doc.get('name', '')}:ev",
        _int_opt(doc, "event_failures"),
        last_end,
        base_secs=10,
        max_shift=6,
        cap=60,
        now=now,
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


def _cron_tz(schedules: Sequence[ScheduleSpec], tz_name: str) -> tzinfo | None:
    if any(s.every is None or s.active_hours is not None for s in schedules):
        with suppress(ValueError, KeyError, TypeError):
            return resolve_tz(tz_name)
    return None


def _is_sched_due(sched: ScheduleSpec, last_dt: datetime | None, now: datetime, local_now: datetime | None) -> bool:
    if sched.active_hours is not None and local_now is not None and not in_active_hours(sched.active_hours, local_now):
        return False
    if sched.every is not None:
        return True if last_dt is None else (now - last_dt).total_seconds() >= sched.every
    if local_now is not None:
        with suppress(ValueError, KeyError, TypeError):
            prev_utc = prev_cron(sched.cron, local_now).astimezone(UTC)
            if sched.max_delay is not None and (now.astimezone(UTC) - prev_utc).total_seconds() > sched.max_delay:
                return False
            return True if last_dt is None else last_dt < prev_utc
    return last_dt is None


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
    tz = _cron_tz(loop.schedules, tz_name)
    local_now = now.astimezone(tz) if tz is not None else None
    return tuple(
        sched
        for sched in loop.schedules
        if _is_sched_due(sched, parse_iso_utc(sched_anchor(state_doc, sched)), now, local_now)
    )


def _cron_next_wait(
    sched: ScheduleSpec, last_dt: datetime | None, utc_now: datetime, local_now: datetime, win_wait: float
) -> float:
    next_wait = max(0.5, (next_cron(sched.cron, local_now).astimezone(UTC) - utc_now).total_seconds())
    if win_wait <= 0:
        return next_wait
    prev_utc = prev_cron(sched.cron, local_now).astimezone(UTC)
    pending = last_dt is None or last_dt < prev_utc
    if pending and (sched.max_delay is None or ((utc_now - prev_utc).total_seconds() + win_wait) <= sched.max_delay):
        return max(0.5, win_wait)
    return max(next_wait, win_wait) if next_wait < win_wait else next_wait


def next_schedule_delay(
    loop: _ScheduledLoop, state_doc: Mapping[str, object], now: datetime, *, tz_name: str = "UTC"
) -> float | None:
    """Return seconds until `loop`'s earliest next schedule or backoff expiry, or `None` if unscheduled."""
    if not loop.schedules:
        return None
    if (backoff_rem := backoff_remaining(state_doc, backoff_cap(loop), now)) > 0:
        return backoff_rem
    utc_now = now.astimezone(UTC)
    tz = _cron_tz(loop.schedules, tz_name)
    local_now = utc_now.astimezone(tz) if tz is not None else None
    waits: list[float] = []
    for sched in loop.schedules:
        last_dt = parse_iso_utc(sched_anchor(state_doc, sched))
        if _is_sched_due(sched, last_dt, now, local_now):
            return 0.5
        win_wait = active_hours_delay(sched.active_hours, utc_now, tz) if (sched.active_hours and tz) else 0.0
        if sched.every is not None:
            base = 0.0 if last_dt is None else max(0.0, sched.every - (now - last_dt).total_seconds())
            waits.append(max(0.5, base, win_wait))
        elif local_now is not None:
            with suppress(ValueError, KeyError, TypeError):
                waits.append(_cron_next_wait(sched, last_dt, utc_now, local_now, win_wait))
    return min(waits, default=None)


def _overdue_anchor(state_doc: Mapping[str, object], sched: ScheduleSpec, last_ok: datetime | None) -> datetime | None:
    if (anchor := parse_iso_utc(sched_anchor(state_doc, sched)) or last_ok) is not None:
        return anchor
    if state_doc.get("status") == "deferred":
        return parse_iso_utc(str(state_doc.get("deferred_since") or ""))
    return None


def is_schedule_overdue(
    loop: _ScheduledLoop, state_doc: Mapping[str, object], now: datetime, *, tz_name: str = "UTC"
) -> bool:
    """Return True when an enabled scheduled loop missed >= max(3*every, every+1h) or >= 2h past a missed cron fire."""
    if not loop.enabled or loop.mode == "daemon" or not loop.schedules:
        return False
    last_ok = parse_iso_utc(str(state_doc.get("last_success") or ""))
    utc_now = now.astimezone(UTC)
    tz = _cron_tz(loop.schedules, tz_name)
    local_now = utc_now.astimezone(tz) if tz is not None else None
    for sched in loop.schedules:
        if (
            sched.active_hours is not None
            and local_now is not None
            and not in_active_hours(sched.active_hours, local_now)
        ):
            continue
        if (anchor := _overdue_anchor(state_doc, sched, last_ok)) is None:
            continue
        if sched.every is not None:
            if (utc_now - anchor).total_seconds() >= max(sched.every * 3, sched.every + 3600):
                return True
        elif tz is not None and local_now is not None:
            with suppress(ValueError, KeyError, TypeError):
                if sched.max_delay is not None:
                    prev_utc = prev_cron(sched.cron, local_now).astimezone(UTC)
                    age = (utc_now - prev_utc).total_seconds()
                    if anchor < prev_utc and 7200 <= age <= sched.max_delay:
                        return True
                else:
                    first_missed = next_cron(sched.cron, anchor.astimezone(tz)).astimezone(UTC)
                    if first_missed <= utc_now and (utc_now - first_missed).total_seconds() >= 7200:
                        return True
    return False
