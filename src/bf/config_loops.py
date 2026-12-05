"""bf.yaml loop, trigger, concurrency, and typed model parsing."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal
from zoneinfo import ZoneInfoNotFoundError

from bf import cron, models
from bf.config_env import parse_env_from, parse_env_map, resolve_convention_argv
from bf.cron import ScheduleSpec
from bf.models import Error
from bf.storage import Store


@dataclass(frozen=True)
class EventMatch:
    kind: str = ""
    source: str = ""
    where: dict[str, Any] = field(default_factory=dict)
    debounce: int = 0


@dataclass(frozen=True)
class LoopSpec:
    name: str
    run: tuple[str, ...] = ()
    description: str = ""
    mode: Literal["cycle", "daemon"] = "cycle"
    ingest: str = ""
    ingest_mode: Literal["upsert", "snapshot"] = "upsert"
    schema_name: str = ""
    search_exclude: bool = False
    emit: str = ""
    schedules: tuple[ScheduleSpec, ...] = ()
    events: tuple[EventMatch, ...] = ()
    backfill: int = 86400
    overlap: int = 0
    timeout: int = 300
    enabled: bool = True
    env: dict[str, str] = field(default_factory=dict)
    env_from: tuple[str, ...] = ()
    pool: str = "default"


def check_tz(tz: str, label: str) -> str:
    if "\n" in tz or "\r" in tz:
        raise Error(f"{label}: unknown IANA timezone {tz!r}")
    try:
        cron.resolve_tz(tz)
    except (ZoneInfoNotFoundError, ValueError) as error:
        raise Error(f"{label}: unknown IANA timezone {tz!r}") from error
    return tz


def validate_cron(raw_expr: str, label: str) -> str:
    expr = " ".join(models.clean(raw_expr.strip(), label).split())
    if cron.is_valid_cron(expr):
        return expr
    raise Error(f"{label}: must be an explicit duration (e.g. 1h, 1d), @macro, or 5-field cron expression")


def check_ident(value: str, pat: re.Pattern[str], label: str, msg: str) -> str:
    if "\n" in value or "\r" in value or not pat.fullmatch(value):
        raise Error(f"{label}: {msg}")
    return value


def _check_where(raw: object, label: str) -> dict[str, Any]:
    if not isinstance(raw, dict) or not raw:
        raise Error(f"{label}: where must be a non-empty mapping")
    out: dict[str, Any] = {}
    for path_key, pred in raw.items():
        if not isinstance(path_key, str) or "\n" in path_key or "\x00" in path_key:
            raise Error(f"{label}: invalid where path key")
        if isinstance(pred, str):
            models.clean_text(pred, f"{label}.{path_key}")
        elif isinstance(pred, dict):
            if "prefix" in pred and isinstance(pred["prefix"], str):
                models.clean_text(pred["prefix"], f"{label}.{path_key}.prefix")
            elif "in" in pred and isinstance(pred["in"], list):
                for item in pred["in"]:
                    if isinstance(item, str):
                        models.clean_text(item, f"{label}.{path_key}.in")
        out[path_key] = pred
    return out


def _parse_event_trigger(item: dict[str, Any], label: str) -> EventMatch | None:
    ev = item["event"]
    deb_s = models.parse_duration(item["debounce"], f"{label}.debounce", maximum=3600) if "debounce" in item else 0
    if isinstance(ev, str):
        ev_kind = check_ident(ev, models.EVENT_KIND_RE, f"{label}.event", "invalid event kind")
        return EventMatch(kind=ev_kind, debounce=deb_s)
    if isinstance(ev, dict):
        kind = str(ev.get("kind", ""))
        if kind:
            check_ident(kind, models.EVENT_KIND_RE, f"{label}.event.kind", "invalid event kind")
        src = str(ev.get("source", ""))
        if src:
            check_ident(src, models.NAME_RE, f"{label}.event.source", "invalid event source")
        where = _check_where(ev["where"], f"{label}.event.where") if "where" in ev else {}
        return EventMatch(kind, src, where, deb_s)
    return None


def _parse_schedule_trigger(item: object, label: str) -> ScheduleSpec:
    if isinstance(item, dict) and ("every" in item or "cron" in item):
        bf_s = models.parse_duration(item["backfill"], f"{label}.backfill") if "backfill" in item else None
        ov_s = (
            models.parse_duration(item["overlap"], f"{label}.overlap", allow_zero=True) if "overlap" in item else None
        )
        if "every" in item:
            secs = models.parse_duration(item["every"], f"{label}.every")
            return ScheduleSpec(f"every:{secs}", every=secs, backfill=bf_s, overlap=ov_s)
        expr = validate_cron(str(item["cron"]), f"{label}.cron")
        return ScheduleSpec(f"cron:{expr}", cron=expr, backfill=bf_s, overlap=ov_s)
    if isinstance(item, str) and bool(models.DURATION_RE.fullmatch(item.strip())) and "\n" not in item:
        secs = models.parse_duration(item, label)
        return ScheduleSpec(f"every:{secs}", every=secs)
    expr = validate_cron(str(item), label)
    return ScheduleSpec(f"cron:{expr}", cron=expr)


def parse_when(raw_when: object, label: str) -> tuple[tuple[ScheduleSpec, ...], tuple[EventMatch, ...]]:
    if raw_when is None:
        return (), ()
    items = raw_when if isinstance(raw_when, list) else [raw_when]
    schedules: list[ScheduleSpec] = []
    seen_sched: set[str] = set()
    events: list[EventMatch] = []
    for item in items:
        if isinstance(item, dict) and "event" in item:
            if (ev := _parse_event_trigger(item, label)) is not None:
                events.append(ev)
            continue
        spec = _parse_schedule_trigger(item, label)
        if spec.raw in seen_sched:
            raise Error(f"{label}: duplicate schedule trigger {spec.raw!r}")
        seen_sched.add(spec.raw)
        schedules.append(spec)
    return tuple(schedules), tuple(events)


def _parse_ingest(
    raw_ingest: object, name: str, label: str, reserved: frozenset[str]
) -> tuple[str, Literal["upsert", "snapshot"], str, bool]:
    schema_name = ""
    mode: Literal["upsert", "snapshot"] = "upsert"
    search_exclude = False
    if isinstance(raw_ingest, str):
        if raw_ingest == "snapshot":
            ingest, mode = name, "snapshot"
        elif raw_ingest == "upsert":
            ingest = name
        else:
            raise Error(f"{label}.ingest: must be 'upsert' or 'snapshot'")
    elif isinstance(raw_ingest, dict):
        ingest = str(raw_ingest.get("source") or name)
        check_ident(ingest, models.NAME_RE, f"{label}.ingest.source", "invalid source name")
        mode = "snapshot" if raw_ingest.get("mode") == "snapshot" else "upsert"
        if raw_schema := raw_ingest.get("schema"):
            schema_name = check_ident(str(raw_schema), models.NAME_RE, f"{label}.ingest.schema", "invalid schema name")
            if schema_name in models.RESERVED_SOURCES:
                raise Error(f"{label}.ingest.schema: schema name {schema_name!r} is reserved")
        raw_search = raw_ingest.get("search")
        if raw_search is not None:
            if raw_search not in {"include", "exclude"}:
                raise Error(f"{label}.ingest.search: must be 'include' or 'exclude'")
            search_exclude = raw_search == "exclude"
    else:
        ingest = ""
    if ingest and ingest in reserved:
        raise Error(f"{label}.ingest: source {ingest!r} is reserved")
    return ingest, mode, schema_name, search_exclude


def _parse_run(raw_run: object, label: str) -> tuple[str, ...]:
    run = tuple(models.clean_env(str(item), f"{label}.run") for item in raw_run) if isinstance(raw_run, list) else ()
    for idx, arg in enumerate(run):
        for match in models.ANY_PLACEHOLDER_RE.finditer(arg):
            if idx == 0:
                raise Error(f"{label}.run[0]: placeholders are not allowed in executable name; use a relative path")
            inner = match[0][2:-2].strip()
            if match[0] != f"{{{{{inner}}}}}" or inner not in models.PLACEHOLDERS:
                allowed = ", ".join(f"{{{{{k}}}}}" for k in sorted(models.PLACEHOLDERS))
                raise Error(f"{label}.run: unknown placeholder {match[0]}; allowed: {allowed}")
    return run


_DAEMON_FORBIDDEN = ("when", "window", "ingest", "timeout", "pool")


def parse_loop(name: str, raw: Mapping[str, object], *, reserved: frozenset[str]) -> LoopSpec:
    label = f"bf.yaml loops.{name}"
    check_ident(name, models.NAME_RE, label, "loop name must be lowercase letters, digits, or '-'")
    raw_mode = raw.get("mode", "cycle")
    if not isinstance(raw_mode, str) or raw_mode not in {"cycle", "daemon"}:
        raise Error(f"{label}.mode: must be 'cycle' or 'daemon'")
    loop_mode: Literal["cycle", "daemon"] = "daemon" if raw_mode == "daemon" else "cycle"
    if loop_mode == "daemon":
        for bad_key in _DAEMON_FORBIDDEN:
            if bad_key in raw:
                raise Error(f"{label}.{bad_key}: property is forbidden on daemon loops")
    if "emit" in raw and "ingest" in raw:
        raise Error(f"{label}: emit and ingest are mutually exclusive")
    schedules, events = parse_when(raw.get("when"), f"{label}.when")
    emit = str(raw.get("emit") or "")
    if emit:
        check_ident(emit, models.EVENT_KIND_RE, f"{label}.emit", "invalid event kind")
    ingest, ingest_mode, schema_name, search_exclude = _parse_ingest(raw.get("ingest"), name, label, reserved)
    run = _parse_run(raw.get("run"), label)
    own_win = rw if isinstance(rw := raw.get("window"), dict) else {}
    bf_s = models.parse_duration(own_win.get("backfill", "1d"), f"{label}.window.backfill")
    ov_s = models.parse_duration(own_win.get("overlap", "0s"), f"{label}.window.overlap", allow_zero=True)
    to_s = models.parse_duration(raw.get("timeout", "5m"), f"{label}.timeout", maximum=86_400)
    desc = models.clean_text(str(raw.get("description") or ""), f"{label}.description")
    env_m = parse_env_map(raw.get("env"), f"{label}.env")
    env_from = parse_env_from(raw.get("env_from"), f"{label}.env_from")
    raw_pool = raw.get("pool")
    pool = (
        check_ident(str(raw_pool), models.NAME_RE, f"{label}.pool", "invalid pool name")
        if raw_pool is not None
        else "default"
    )
    return LoopSpec(
        name=name,
        run=run,
        description=desc,
        mode=loop_mode,
        ingest=ingest,
        ingest_mode=ingest_mode,
        schema_name=schema_name,
        search_exclude=search_exclude,
        emit=emit,
        schedules=schedules,
        events=events,
        backfill=bf_s,
        overlap=ov_s,
        timeout=to_s,
        enabled=bool(raw.get("enabled", True)),
        env=env_m,
        env_from=env_from,
        pool=pool,
    )


def resolve_loop(
    store: Store, loop: LoopSpec, reserved: frozenset[str] = models.RESERVED_SOURCES
) -> tuple[tuple[str, ...], str, Literal["upsert", "snapshot"], str, int]:
    """Resolve `(argv, ingest_source, ingest_mode, schema_name, timeout)` with zero hidden ingest/timeout magic.

    Folder conventions (`sensors/`, `routines/`, `agents/`) locate the script ONLY when `run:` is omitted;
    `ingest:` and `timeout:` always come explicitly from `bf.yaml`.
    """
    if loop.ingest and loop.ingest in reserved:
        raise Error(f"loops.{loop.name}: ingest source {loop.ingest!r} is reserved")
    argv = loop.run or resolve_convention_argv(store, loop.name)
    return argv, loop.ingest, loop.ingest_mode, (loop.schema_name or loop.ingest) if loop.ingest else "", loop.timeout


def parse_concurrency(raw: object) -> tuple[int, dict[str, int]]:
    if raw is None:
        return 4, {}
    if type(raw) is int:
        return raw, {}
    if isinstance(raw, dict):
        pools = {
            check_ident(str(k), models.NAME_RE, "bf.yaml concurrency", "invalid pool name"): int(v)
            for k, v in raw.items()
        }
        default_cap = pools.get("default", 4)
        return default_cap, {"default": default_cap, **pools}
    return 4, {}
