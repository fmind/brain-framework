"""Pure read-only snapshot, filtering, sorting, and adaptive-refresh logic for `bf ui` (no UI dependency)."""

from __future__ import annotations

import json
import os
import re
import sys
import time
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from bf import config, events, logs, models, render, render_text, status
from bf.models import parse_iso_utc, printable
from bf.storage import Store

ThemeMode = Literal["auto", "light", "dark"]
ResolvedTheme = Literal["light", "dark"]

_OSC11_RE = re.compile(rb"\x1b\]11;rgb:([0-9a-fA-F]{1,4})/([0-9a-fA-F]{1,4})/([0-9a-fA-F]{1,4})(?:\x07|\x1b\\)")
_LIGHT_ANSI_BG = frozenset({7, 9, 10, 11, 12, 13, 14, 15})
_DARK_ANSI_BG = frozenset({0, 1, 2, 3, 4, 5, 6, 8})
_DA1_QUERY = b"\x1b]11;?\x1b\\\x1b[c"
_OSC_MAX_BYTES = 512

CORPUS_CACHE_TTL = 10.0
REFRESH_ACTIVE = 0.5
REFRESH_ATTENTION = 1.5
REFRESH_IDLE = 3.0
DEFAULT_TAIL_LIMIT = 500

STATE_FILTERS: tuple[str, ...] = ("all", "attention", "running", "ok", "paused", "idle", "disabled")
MODE_FILTERS: tuple[str, ...] = ("all", "cycle", "daemon")
SORT_KEYS: tuple[str, ...] = ("urgency", "name", "recent", "duration", "failures")

_STATE_RANK: dict[str, int] = {
    "failed": 0,
    "deferred": 6,
    "running": 7,
    "ok": 8,
    "paused": 9,
    "stopped": 10,
    "idle": 11,
    "disabled": 12,
}

CorpusCache = tuple[float, int, tuple[dict[str, int], list[str], bool, list[str], list[str]]]


@dataclass(frozen=True, slots=True)
class LoopRow:
    """Normalized read-only view of one loop for table rendering, filtering, and sorting."""

    name: str
    enabled: bool
    mode: str
    group: str
    pool: str
    trigger: str
    state: str
    reason: str
    severity: str
    when_ts: str
    duration_ms: int
    runs: int
    failures: int
    consecutive_failures: int
    event_seq: int
    dead_lettered: int
    events_missed: int
    description: str
    error: str
    backoff_until: str
    paused_until: str
    detail: str
    search_blob: str
    raw: dict[str, Any]


@dataclass(frozen=True, slots=True)
class UiSnapshot:
    """Complete read-only cockpit snapshot for one brain."""

    brain: str
    description: str
    ok: bool
    events_seq: int
    counts: dict[str, int]
    paused: tuple[str, ...]
    attention: tuple[dict[str, Any], ...]
    orphans: dict[str, list[str]]
    unbuilt_notes: tuple[str, ...]
    index_stale: bool
    scale_warnings: tuple[str, ...]
    problems: tuple[str, ...]
    loops: tuple[LoopRow, ...]
    groups: tuple[str, ...]
    events: tuple[dict[str, Any], ...]
    event_kinds: tuple[str, ...]
    logs: tuple[dict[str, Any], ...]
    has_running: bool
    has_attention: bool
    fingerprint: tuple[Any, ...]


def parse_osc11_theme(raw: bytes) -> ResolvedTheme | None:
    """Classify an OSC 11 terminal background reply as `light` or `dark` using BT.709 luminance."""
    match = _OSC11_RE.search(raw)
    if match is None:
        return None
    channels: list[float] = []
    for part in match.groups():
        denom = (1 << (4 * len(part))) - 1
        if denom <= 0:
            return None
        channels.append(int(part, 16) / denom)
    lum = 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]
    return "light" if lum >= 0.5 else "dark"


def parse_colorfgbg_theme(value: str) -> ResolvedTheme | None:
    """Classify a `COLORFGBG` env value (e.g. `0;15` or `15;0`) as `light` or `dark`."""
    tokens = [tok.strip() for tok in value.split(";") if tok.strip()]
    if not tokens:
        return None
    try:
        bg = int(tokens[-1])
    except ValueError:
        return None
    if bg in _LIGHT_ANSI_BG:
        return "light"
    if bg in _DARK_ANSI_BG:
        return "dark"
    return None


def _read_osc11_bytes(fd: int, timeout: float) -> bytes:
    import select

    deadline = time.monotonic() + timeout
    buf = bytearray()
    while len(buf) < _OSC_MAX_BYTES:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        readable, _, _ = select.select([fd], [], [], remaining)
        if not readable:
            break
        chunk = os.read(fd, _OSC_MAX_BYTES - len(buf))
        if not chunk:
            break
        buf.extend(chunk)
        esc_idx = buf.find(b"\x1b[")
        if esc_idx != -1 and buf.find(b"c", esc_idx + 2) != -1:
            break
    return bytes(buf)


def _probe_osc11(timeout: float = 0.08) -> bytes:
    """Query terminal background color via OSC 11 + DA1 sentinel, always restoring termios."""
    if os.name != "posix" or os.environ.get("TERM") == "dumb":
        return b""
    stdin, stdout = sys.stdin, sys.stdout
    if stdin is None or stdout is None or getattr(stdin, "closed", True) or getattr(stdout, "closed", True):
        return b""
    try:
        if not (stdin.isatty() and stdout.isatty()):
            return b""
        in_fd = stdin.fileno()
        out_fd = stdout.fileno()
    except (OSError, ValueError):
        return b""

    import termios

    old_attrs: list[Any] | None = None
    try:
        old_attrs = termios.tcgetattr(in_fd)
        raw_attrs = termios.tcgetattr(in_fd)
        raw_attrs[3] &= ~(termios.ICANON | termios.ECHO)
        raw_attrs[6][termios.VMIN] = 0
        raw_attrs[6][termios.VTIME] = 0
        termios.tcsetattr(in_fd, termios.TCSADRAIN, raw_attrs)
        os.write(out_fd, _DA1_QUERY)
        return _read_osc11_bytes(in_fd, timeout)
    except (OSError, ValueError, termios.error):
        return b""
    finally:
        if old_attrs is not None:
            with suppress(OSError, ValueError, termios.error):
                termios.tcsetattr(in_fd, termios.TCSADRAIN, old_attrs)


def resolve_theme(mode: ThemeMode = "auto", *, probe: bool = False) -> ResolvedTheme:
    """Resolve `auto|light|dark` cockpit palette mode using optional OSC 11 probe and `COLORFGBG`."""
    if mode in ("light", "dark"):
        return mode
    if probe and (detected := parse_osc11_theme(_probe_osc11())) is not None:
        return detected
    if (env_theme := parse_colorfgbg_theme(os.environ.get("COLORFGBG", ""))) is not None:
        return env_theme
    return "dark"


def fmt_coarse_duration(sec: int) -> str:
    """Format whole seconds as compact `<N>d` / `<N>h` / `<N>m` / `<N>s`."""
    clamped = max(0, sec)
    for size, unit in ((86400, "d"), (3600, "h"), (60, "m")):
        if clamped >= size:
            return f"{clamped // size}{unit}"
    return f"{clamped}s"


def fmt_age(raw_iso: str, now: datetime, *, live: bool = False) -> str:
    """Format ISO UTC timestamp as relative age (`5m ago`, `up 12s`, or `-`)."""
    if (dt := parse_iso_utc(raw_iso)) is None:
        return "-"
    sec = max(0, int((now - dt).total_seconds()))
    if sec < 5 and not live:
        return "now"
    dur = fmt_coarse_duration(sec)
    return f"up {dur}" if live else f"{dur} ago"


def fmt_until(raw_iso: str, now: datetime) -> str:
    """Format future ISO UTC timestamp as remaining duration (`12m left`)."""
    if (dt := parse_iso_utc(raw_iso)) is None:
        return ""
    return f"{fmt_coarse_duration(max(0, int((dt - now).total_seconds())))} left"


def _primary_reason(data: Mapping[str, Any]) -> str:
    if not data.get("enabled", True):
        return ""
    st = str(data.get("status") or "idle")
    if st == "paused":
        return ""
    raw_reasons = data.get("reasons")
    reasons = (
        frozenset(str(r) for r in raw_reasons)
        if isinstance(raw_reasons, Sequence) and not isinstance(raw_reasons, str)
        else frozenset()
    )
    if "failed" in reasons or st == "failed" or int(data.get("consecutive_failures") or 0) > 0:
        return "failed"
    for rsn in render.REASON_ORDER[1:]:
        if (
            rsn in reasons
            or (rsn == "dead_lettered" and int(data.get("dead_lettered") or 0) > 0)
            or (rsn == "events_missed" and int(data.get("events_missed") or 0) > 0)
        ):
            return rsn
    return ""


def _row_state_and_severity(data: Mapping[str, Any], reason: str) -> tuple[str, str]:
    if not data.get("enabled", True):
        return "disabled", "dim"
    st = str(data.get("status") or "idle")
    if st == "paused":
        return "paused", "dim"
    if reason:
        _, default_lbl, sev = render.REASON_META[reason]
        return (st if reason == "failed" else default_lbl), sev
    if st == "running":
        return st, "run"
    if st == "ok":
        return st, "ok"
    if st == "deferred":
        return st, "warn"
    return st, "dim"


def _format_detail(data: Mapping[str, Any], reason: str, now: datetime) -> str:
    if not data.get("enabled", True):
        return render_text.single_line(data.get("description") or "disabled")
    st = str(data.get("status") or "idle")
    pool = str(data.get("pool") or "")
    pool_tag = f"[{printable(pool)}] " if pool else ""
    if st == "paused":
        left = fmt_until(str(data.get("paused_until") or ""), now)
        return f"{pool_tag}paused ({left})" if left else f"{pool_tag}paused"
    if reason == "failed":
        consec = int(data.get("consecutive_failures") or 0)
        err = render_text.single_line(data.get("error") or "failed")
        prefix = f"({consec}x) " if consec > 1 else ""
        left = fmt_until(str(data.get("backoff_until") or ""), now)
        tail = f" (backoff {left})" if left else ""
        return f"{pool_tag}{prefix}{err}{tail}"
    if reason == "crashed":
        return f"{pool_tag}{render_text.single_line(data.get('error') or 'crashed (lock not held)')}"
    if reason == "dead_lettered":
        return f"{pool_tag}{int(data.get('dead_lettered') or 0)} dead-lettered event(s)"
    if reason == "events_missed":
        return f"{pool_tag}missed {int(data.get('events_missed') or 0)} compacted event(s)"
    if reason == "degraded":
        lr = data.get("last_run")
        missed = lr.get("incomplete_missed") if isinstance(lr, Mapping) else None
        return f"{pool_tag}{render.format_degraded_msg(missed, wrap=True)}"
    if reason == "overdue":
        err = render_text.single_line(data.get("error") or "")
        return f"{pool_tag}deferred overdue: {err}" if st == "deferred" and err else f"{pool_tag}overdue schedule"
    if st == "ok" and isinstance(lr := data.get("last_run"), Mapping) and (d := render_text.format_run_detail(lr)):
        return f"{pool_tag}{d}"
    return f"{pool_tag}{render_text.single_line(data.get('description') or '')}"


def build_loop_rows(loops_map: Mapping[str, Any], *, now: datetime) -> list[LoopRow]:
    """Normalize `status_summary()['loops']` into typed `LoopRow` records."""
    rows: list[LoopRow] = []
    for name, data in loops_map.items():
        if not isinstance(data, Mapping):
            continue
        enabled = bool(data.get("enabled", True))
        raw_st = str(data.get("status") or "idle")
        reason = _primary_reason(data)
        disp_state, sev = _row_state_and_severity(data, reason)
        when_ts = str(data.get("last_start" if raw_st == "running" else "last_end") or data.get("last_success") or "")
        desc = printable(str(data.get("description") or ""))
        err = printable(str(data.get("error") or ""))
        group = printable(str(data.get("group") or ""))
        pool = printable(str(data.get("pool") or ""))
        mode = printable(str(data.get("mode") or "cycle"))
        trigger = printable(str(data.get("trigger") or mode))
        detail = _format_detail(data, reason, now)
        blob = f"{name} {group} {pool} {mode} {trigger} {disp_state} {reason} {desc} {err} {detail}".casefold()
        rows.append(
            LoopRow(
                name=printable(str(name)),
                enabled=enabled,
                mode=mode,
                group=group,
                pool=pool,
                trigger=trigger,
                state=disp_state,
                reason=reason,
                severity=sev,
                when_ts=when_ts,
                duration_ms=int(data.get("duration_ms") or 0),
                runs=int(data.get("runs") or 0),
                failures=int(data.get("failures") or 0),
                consecutive_failures=int(data.get("consecutive_failures") or 0),
                event_seq=int(data.get("event_seq") or 0),
                dead_lettered=int(data.get("dead_lettered") or 0),
                events_missed=int(data.get("events_missed") or 0),
                description=desc,
                error=err,
                backoff_until=str(data.get("backoff_until") or ""),
                paused_until=str(data.get("paused_until") or ""),
                detail=detail,
                search_blob=blob,
                raw=dict(data),
            )
        )
    return rows


def _neg_epoch(raw_iso: str) -> float:
    return -dt.timestamp() if (dt := parse_iso_utc(raw_iso)) is not None else 0.0


def _urgency_key(row: LoopRow) -> tuple[Any, ...]:
    if not row.enabled:
        return (_STATE_RANK["disabled"], 0, 0.0, row.name)
    if row.state == "paused":
        return (_STATE_RANK["paused"], 0, 0.0, row.name)
    if row.reason:
        prio, _, _ = render.REASON_META[row.reason]
        tie = (
            -row.consecutive_failures
            if row.reason == "failed"
            else (
                -row.dead_lettered
                if row.reason == "dead_lettered"
                else (-row.events_missed if row.reason == "events_missed" else 0)
            )
        )
        return (prio, tie, _neg_epoch(row.when_ts), row.name)
    return (_STATE_RANK.get(row.state, _STATE_RANK["idle"]), 0, _neg_epoch(row.when_ts), row.name)


def sort_loops(rows: Sequence[LoopRow], *, key: str = "urgency", reverse: bool = False) -> list[LoopRow]:
    """Sort loops by `urgency` (default, disabled last), `name`, `recent`, `duration`, or `failures`."""
    if key == "name":
        ordered = sorted(rows, key=lambda r: r.name.casefold())
    elif key == "recent":
        ordered = sorted(rows, key=lambda r: (_neg_epoch(r.when_ts), r.name.casefold()))
    elif key == "duration":
        ordered = sorted(rows, key=lambda r: (-r.duration_ms, r.name.casefold()))
    elif key == "failures":
        ordered = sorted(rows, key=lambda r: (-r.consecutive_failures, -r.failures, r.name.casefold()))
    else:
        ordered = sorted(rows, key=_urgency_key)
    return list(reversed(ordered)) if reverse else ordered


def filter_loops(
    rows: Sequence[LoopRow],
    *,
    search: str = "",
    state: str = "all",
    group: str = "all",
    mode: str = "all",
) -> list[LoopRow]:
    """Filter loop rows by search terms, state bucket, group, and execution mode."""
    terms = search.casefold().split()
    out: list[LoopRow] = []
    for row in rows:
        if state == "attention" and not row.reason:
            continue
        if state == "disabled" and row.enabled:
            continue
        if state == "running" and row.state != "running":
            continue
        if state == "ok" and (not row.enabled or row.reason or row.state != "ok"):
            continue
        if state == "paused" and row.state != "paused":
            continue
        if state == "idle" and (not row.enabled or row.reason or row.state not in {"idle", "stopped", "deferred"}):
            continue
        if group != "all" and row.group != group:
            continue
        if mode != "all" and row.mode != mode:
            continue
        if terms and not all(term in row.search_blob for term in terms):
            continue
        out.append(row)
    return out


def is_error_log(entry: Mapping[str, Any]) -> bool:
    """Return True when a log entry represents an error or non-zero exit code."""
    sev = str(entry.get("severity") or "").upper()
    if sev in {"ERROR", "CRITICAL", "FATAL"}:
        return True
    if entry.get("error") or str(entry.get("message") or "") == "loop.failed":
        return True
    return type(ec := entry.get("exit_code")) is int and ec != 0


def filter_events(items: Sequence[Mapping[str, Any]], *, search: str = "", kind: str = "all") -> list[dict[str, Any]]:
    """Filter recent event records by exact kind and substring search terms."""
    terms = search.casefold().split()
    out: list[dict[str, Any]] = []
    for item in items:
        if kind != "all" and str(item.get("kind") or "") != kind:
            continue
        if terms:
            blob = json.dumps(item, ensure_ascii=False, separators=(",", ":")).casefold()
            if not all(term in blob for term in terms):
                continue
        out.append(dict(item))
    return out


def filter_logs(
    items: Sequence[Mapping[str, Any]],
    *,
    search: str = "",
    loop: str = "all",
    errors_only: bool = False,
) -> list[dict[str, Any]]:
    """Filter recent log records by loop name, error flag, and substring search terms."""
    terms = search.casefold().split()
    out: list[dict[str, Any]] = []
    for item in items:
        if loop != "all" and str(item.get("loop") or "") != loop:
            continue
        if errors_only and not is_error_log(item):
            continue
        if terms:
            blob = json.dumps(item, ensure_ascii=False, separators=(",", ":")).casefold()
            if not all(term in blob for term in terms):
                continue
        out.append(dict(item))
    return out


def adaptive_refresh_interval(*, has_running: bool, has_attention: bool, changed: bool = False) -> float:
    """Choose refresh cadence: `0.5s` when running/active, `1.5s` under attention, `3.0s` when idle."""
    if has_running or changed:
        return REFRESH_ACTIVE
    if has_attention:
        return REFRESH_ATTENTION
    return REFRESH_IDLE


def _safe_list_events(store: Store, brain_name: str, limit: int) -> tuple[dict[str, Any], ...]:
    try:
        res = events.list_events(store, brain_name, limit=limit)
    except models.FAILURES:
        return ()
    raw = res.get("items")
    if not isinstance(raw, Sequence) or isinstance(raw, str):
        return ()
    return tuple(dict(it) for it in reversed(raw) if isinstance(it, Mapping))


def _safe_read_logs(store: Store, limit: int) -> tuple[dict[str, Any], ...]:
    try:
        res = logs.read_logs(store, "", limit=limit)
    except models.FAILURES:
        return ()
    raw = res.get("items")
    if not isinstance(raw, Sequence) or isinstance(raw, str):
        return ()
    return tuple(dict(it) for it in reversed(raw) if isinstance(it, Mapping))


def _refresh_corpus_cache(
    store: Store,
    cfg: config.Config,
    latest_seq: int,
    prev_cache: CorpusCache | None,
) -> tuple[CorpusCache | None, tuple[dict[str, int], list[str], bool, list[str], list[str]] | None]:
    now_m = time.monotonic()
    if prev_cache is not None and prev_cache[1] == latest_seq and (now_m - prev_cache[0]) < CORPUS_CACHE_TTL:
        return prev_cache, prev_cache[2]
    sw: list[str] = []
    c_probs: list[str] = []
    try:
        cnts, unb, stale_i = status.corpus_counts(store, cfg, scale_warnings=sw, problems=c_probs)
    except models.FAILURES:
        return None, None
    packed = (cnts, unb, stale_i, sw, c_probs)
    return (now_m, latest_seq, packed), packed


def load_snapshot(
    store: Store,
    *,
    corpus_cache: CorpusCache | None = None,
    event_limit: int = DEFAULT_TAIL_LIMIT,
    log_limit: int = DEFAULT_TAIL_LIMIT,
    now: datetime | None = None,
) -> tuple[UiSnapshot, CorpusCache | None]:
    """Load one strictly read-only cockpit snapshot from disk, reusing cached corpus counts when fresh."""
    instant = datetime.now(UTC) if now is None else now.astimezone(UTC)
    cfg: config.Config | None = None
    try:
        cfg = config.load(store)
    except models.FAILURES:
        cfg = None

    latest_seq = events.latest_event_seq(store) if cfg is not None else 0
    next_cache, cached_tuple = (
        _refresh_corpus_cache(store, cfg, latest_seq, corpus_cache) if cfg is not None else (None, None)
    )
    summary = status.status_summary(
        store,
        include_loops=True,
        cfg=cfg,
        check_inside=False,
        now=instant,
        cached_corpus=cached_tuple,
    )
    brain_name = str(summary.get("brain") or store.root.name)
    raw_loops = summary.get("loops")
    loop_rows = tuple(build_loop_rows(raw_loops, now=instant)) if isinstance(raw_loops, Mapping) else ()
    groups = tuple(sorted({row.group for row in loop_rows if row.group}))
    ev_items = _safe_list_events(store, brain_name, event_limit) if cfg is not None else ()
    ev_kinds = tuple(sorted({str(it.get("kind") or "") for it in ev_items if it.get("kind")}))
    log_items = _safe_read_logs(store, log_limit) if cfg is not None else ()

    raw_orph = summary.get("orphans")
    orphans = {
        k: [str(v) for v in (raw_orph.get(k) or ())] if isinstance(raw_orph, Mapping) else []
        for k in ("states", "dirs", "logs")
    }
    raw_att = summary.get("attention")
    att_tuple = tuple(dict(it) for it in raw_att if isinstance(it, Mapping)) if isinstance(raw_att, Sequence) else ()
    has_running = any(row.enabled and row.state == "running" for row in loop_rows)
    has_attention = bool(att_tuple) or (not bool(summary.get("ok", True)))
    last_log_ts = str(log_items[0].get("time") or "") if log_items else ""
    fingerprint = (
        summary.get("events_seq"),
        last_log_ts,
        len(log_items),
        tuple((r.name, r.state, r.reason, r.runs, r.failures, r.when_ts, r.duration_ms) for r in loop_rows),
        tuple(summary.get("problems") or ()),
        bool(summary.get("index_stale")),
    )
    snap = UiSnapshot(
        brain=brain_name,
        description=printable(str(summary.get("description") or "")),
        ok=bool(summary.get("ok", True)),
        events_seq=int(summary.get("events_seq") or 0),
        counts={k: int(v) for k, v in (summary.get("counts") or {}).items()},
        paused=tuple(str(v) for v in (summary.get("paused") or ())),
        attention=att_tuple,
        orphans=orphans,
        unbuilt_notes=tuple(str(v) for v in (summary.get("unbuilt_notes") or ())),
        index_stale=bool(summary.get("index_stale")),
        scale_warnings=tuple(str(v) for v in (summary.get("scale_warnings") or ())),
        problems=tuple(str(v) for v in (summary.get("problems") or ())),
        loops=loop_rows,
        groups=groups,
        events=ev_items,
        event_kinds=ev_kinds,
        logs=log_items,
        has_running=has_running,
        has_attention=has_attention,
        fingerprint=fingerprint,
    )
    return snap, next_cache
