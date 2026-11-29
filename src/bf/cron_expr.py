"""Zero-dependency 5-field POSIX cron & @macro parser and DST-aware evaluator."""

from __future__ import annotations

import calendar
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from functools import cache
from zoneinfo import ZoneInfo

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
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}
_DOWS = {"sun": 0, "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6}


@dataclass(frozen=True)
class CronSpec:
    minutes: frozenset[int]
    hours: frozenset[int]
    doms: frozenset[int]
    months: frozenset[int]
    dows: frozenset[int]
    dom_wild: bool
    dow_wild: bool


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
    if dow:
        a = _parse_val(a_s, 0, 7, names, dow=False)
        b = _parse_val(b_s, 0, 7, names, dow=False)
        if b == 0 and b_s.lower() == "sun" and a > 0:
            b = 7
        if a > b:
            raise ValueError(f"invalid dow range {base!r}")
        return [(v % 7) for v in range(a, b + 1, step)]
    a = _parse_val(a_s, lo, hi, names, dow=False)
    b = _parse_val(b_s, lo, hi, names, dow=False)
    if a > b:
        raise ValueError(f"invalid cron range {base!r}")
    return list(range(a, b + 1, step))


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
    cron_dow = (calendar.weekday(year, month, day) + 1) % 7
    dom_ok = day in spec.doms
    dow_ok = cron_dow in spec.dows
    if spec.dom_wild and spec.dow_wild:
        return True
    if spec.dom_wild:
        return dow_ok
    if spec.dow_wild:
        return dom_ok
    return dom_ok or dow_ok


def _to_utc_instants(year: int, month: int, day: int, hour: int, minute: int, tz: tzinfo) -> tuple[datetime, ...]:
    """Resolve local wall-clock `(y, m, d, H, M)` in `tz` to 1 or 2 UTC instants (handling DST spring-forward and fall-back)."""
    if not isinstance(tz, ZoneInfo):
        return (datetime(year, month, day, hour, minute, tzinfo=UTC),)
    utc0 = datetime(year, month, day, hour, minute, tzinfo=tz, fold=0).astimezone(UTC)
    utc1 = datetime(year, month, day, hour, minute, tzinfo=tz, fold=1).astimezone(UTC)
    if utc1 != utc0:
        back0 = utc0.astimezone(tz)
        back1 = utc1.astimezone(tz)
        wall = (year, month, day, hour, minute)
        if (back0.year, back0.month, back0.day, back0.hour, back0.minute) == wall and (
            back1.year,
            back1.month,
            back1.day,
            back1.hour,
            back1.minute,
        ) == wall:
            return (utc0, utc1) if utc0 < utc1 else (utc1, utc0)
    # Spring-forward gaps fire once at the transition instant (Vixie cron behavior).
    return (utc0,)


def _step_hour_forward(d: int, h: int, sorted_hrs: list[int], min_hr: int) -> tuple[int, int]:
    nxt_h = next((hr for hr in sorted_hrs if hr > h), None)
    return (d + 1, min_hr) if nxt_h is None else (d, nxt_h)


def _step_hour_backward(d: int, h: int, rev_hrs: list[int], max_hr: int) -> tuple[int, int]:
    prv_h = next((hr for hr in rev_hrs if hr < h), None)
    return (d - 1, max_hr) if prv_h is None else (d, prv_h)


def _best_instant_after(
    y: int, mo: int, d: int, h: int, sorted_mins: list[int], tz: tzinfo, utc_ref: datetime
) -> datetime | None:
    best: datetime | None = None
    for mn in sorted_mins:
        for inst in _to_utc_instants(y, mo, d, h, mn, tz):
            if inst > utc_ref and (best is None or inst < best):
                best = inst
    return best


def _best_instant_before(
    y: int, mo: int, d: int, h: int, rev_mins: list[int], tz: tzinfo, utc_ref: datetime
) -> datetime | None:
    best: datetime | None = None
    for mn in rev_mins:
        for inst in reversed(_to_utc_instants(y, mo, d, h, mn, tz)):
            if inst <= utc_ref and (best is None or inst > best):
                best = inst
    return best


def _next_valid_month(y: int, mo: int, sorted_months: list[int]) -> tuple[int, int]:
    nxt_mo = next((m for m in sorted_months if m > mo), None)
    return (y + 1, sorted_months[0]) if nxt_mo is None else (y, nxt_mo)


def _prev_valid_month(y: int, mo: int, rev_months: list[int]) -> tuple[int, int]:
    prv_mo = next((m for m in rev_months if m < mo), None)
    return (y - 1, rev_months[0]) if prv_mo is None else (y, prv_mo)


def next_cron(expr: str, when: datetime) -> datetime:
    """Return the earliest UTC fire time strictly after `when` matching `expr` in `when.tzinfo`."""
    spec = parse_cron(expr)
    tz = when.tzinfo if isinstance(when.tzinfo, ZoneInfo) else UTC
    utc_ref = when.astimezone(UTC)
    # Start 2h behind in ZoneInfo so DST spring-forward gaps are not skipped.
    seed = (
        (utc_ref - timedelta(hours=2))
        if isinstance(tz, ZoneInfo)
        else (utc_ref.replace(second=0, microsecond=0) + timedelta(minutes=1))
    )
    cur = seed.astimezone(tz)
    end_year = cur.year + 8
    y, mo, d, h = cur.year, cur.month, cur.day, cur.hour
    min_hr = min(spec.hours)
    sorted_hrs, sorted_mins, sorted_months = sorted(spec.hours), sorted(spec.minutes), sorted(spec.months)

    while y <= end_year:
        if mo not in spec.months:
            y, mo = _next_valid_month(y, mo, sorted_months)
            d, h = 1, min_hr
            continue
        if d > calendar.monthrange(y, mo)[1]:
            y, mo = (y + 1, 1) if mo == 12 else (y, mo + 1)
            d, h = 1, min_hr
            continue
        if not _day_matches(spec, y, mo, d):
            d, h = d + 1, min_hr
            continue
        if h not in spec.hours:
            d, h = _step_hour_forward(d, h, sorted_hrs, min_hr)
            continue
        # Scan both DST folds so repeated fall-back hours never skip fold=1.
        if (best := _best_instant_after(y, mo, d, h, sorted_mins, tz, utc_ref)) is not None:
            return best.astimezone(tz)
        d, h = _step_hour_forward(d, h, sorted_hrs, min_hr)
    raise ValueError(f"no next fire time for cron expression {expr!r}")


def prev_cron(expr: str, when: datetime) -> datetime:
    """Return the latest fire time at or before `when` matching `expr` in `when.tzinfo`."""
    spec = parse_cron(expr)
    tz = when.tzinfo if isinstance(when.tzinfo, ZoneInfo) else UTC
    utc_ref = when.astimezone(UTC)
    cur = utc_ref.replace(second=0, microsecond=0).astimezone(tz)
    min_year = cur.year - 8
    y, mo, d, h = cur.year, cur.month, cur.day, cur.hour
    max_hr = max(spec.hours)
    rev_hrs = sorted(spec.hours, reverse=True)
    rev_mins = sorted(spec.minutes, reverse=True)
    rev_months = sorted(spec.months, reverse=True)

    while y >= min_year:
        if mo not in spec.months:
            y, mo = _prev_valid_month(y, mo, rev_months)
            d, h = calendar.monthrange(y, mo)[1], max_hr
            continue
        if d < 1:
            y, mo = (y - 1, 12) if mo == 1 else (y, mo - 1)
            d, h = calendar.monthrange(y, mo)[1], max_hr
            continue
        if not _day_matches(spec, y, mo, d):
            d, h = d - 1, max_hr
            continue
        if h not in spec.hours:
            d, h = _step_hour_backward(d, h, rev_hrs, max_hr)
            continue
        if (best := _best_instant_before(y, mo, d, h, rev_mins, tz, utc_ref)) is not None:
            return best.astimezone(tz)
        d, h = _step_hour_backward(d, h, rev_hrs, max_hr)
    raise ValueError(f"no previous fire time for cron expression {expr!r}")


def parse_dt(raw: str) -> datetime | None:
    """Parse an ISO timestamp with explicit timezone into a `datetime`, else `None`."""
    with suppress(ValueError):
        return dt if raw and (dt := datetime.fromisoformat(raw)).tzinfo is not None else None
    return None


def resolve_tz(name: str) -> tzinfo:
    """Return `datetime.UTC` for `'UTC'` (works without system tzdata) or `ZoneInfo(name)` for IANA zones."""
    return UTC if name == "UTC" else ZoneInfo(name)
