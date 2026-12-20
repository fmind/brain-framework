"""Status text formatter and zero-termios live screen renderer for `bf status` and `bf watch`."""

from __future__ import annotations

import shutil
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from bf.models import now_utc, parse_iso_utc, printable
from bf.render_text import ANSI_SGR_RE, Palette, ansi_codes, format_table, single_line
from bf.render_text import fmt_ms as _fmt_ms
from bf.render_text import format_run_detail as _format_run_detail
from bf.render_text import trim_words as _trim_words

ALT_ENTER = b"\033[?1049h\033[?25l\033[H\033[2J"
ALT_EXIT = b"\033[?25h\033[?1049l"
_STATE_ORDER = {"failed": 0, "deferred": 6, "running": 7, "ok": 8, "paused": 9, "stopped": 10, "idle": 11}
# Single source of truth for attention-reason ordering, display label, and severity (`err` vs `warn`).
REASON_META: dict[str, tuple[int, str, str]] = {
    "failed": (0, "failed", "err"),
    "crashed": (1, "crashed", "err"),
    "dead_lettered": (2, "dead-letter", "warn"),
    "events_missed": (3, "lagging", "warn"),
    "degraded": (4, "degraded", "warn"),
    "overdue": (5, "overdue", "warn"),
}
REASON_ORDER: tuple[str, ...] = tuple(REASON_META)


def _clip_ansi(line: str, width: int) -> str:
    """Clamp one line containing SGR escapes to `width` display columns without slicing escape sequences."""
    if width < 4 or len(ANSI_SGR_RE.sub("", line)) <= width:
        return line
    out: list[str] = []
    vis = pos = 0
    limit = width - 1
    had_ansi = False
    for m in ANSI_SGR_RE.finditer(line):
        seg = line[pos : m.start()]
        if vis + len(seg) >= limit:
            out.append(seg[: max(0, limit - vis)])
            break
        out.append(seg)
        vis += len(seg)
        out.append(m.group(0))
        had_ansi = True
        pos = m.end()
    else:
        out.append(line[pos : pos + max(0, limit - vis)])
    out.append("…")
    if had_ansi:
        out.append("\033[0m")
    return "".join(out)


def _fmt_coarse_duration(sec: int) -> str:
    clamped = max(0, sec)
    for size, unit in ((86400, "d"), (3600, "h"), (60, "m")):
        if clamped >= size:
            return f"{clamped // size}{unit}"
    return f"{clamped}s"


def _fmt_age(raw_iso: str, now: datetime, *, live: bool = False) -> str:
    if (dt := parse_iso_utc(raw_iso)) is None:
        return "-"
    sec = max(0, int((now - dt).total_seconds()))
    if sec < 5 and not live:
        return "now"
    dur = _fmt_coarse_duration(sec)
    return f"up {dur}" if live else f"{dur} ago"


def _fmt_until(raw_iso: str, now: datetime) -> str:
    if (dt := parse_iso_utc(raw_iso)) is None:
        return ""
    return f"{_fmt_coarse_duration(max(0, int((dt - now).total_seconds())))} left"


def _reasons_set(entry: Mapping[str, Any]) -> frozenset[str]:
    raw = entry.get("reasons")
    return frozenset(str(r) for r in raw) if isinstance(raw, Sequence) and not isinstance(raw, str) else frozenset()


def _format_failure_msg(entry: Mapping[str, Any], *, default_err: str) -> str:
    consec = int(entry.get("consecutive_failures") or 0)
    err = single_line(entry.get("error") or default_err)
    return f"({consec}x) {err}" if consec > 1 else err


def format_degraded_msg(missed: object, *, wrap: bool) -> str:
    """Render degraded incomplete-collection message with optional `degraded (...)` wrapper."""
    base = f"incomplete: {missed} missed" if type(missed) is int and missed > 0 else "incomplete collection"
    return f"degraded ({base})" if wrap else base


def _reason_detail(
    reason: str,
    entry: Mapping[str, Any],
    *,
    default_err: str,
    wrap_degraded: bool,
    state: str = "",
    dl_suffix: str = "",
    prefer_entry_error: bool = True,
) -> str:
    em = int(entry.get("events_missed") or 0)
    lag = f" (missed {em} compacted)" if em else ""
    if reason == "failed":
        detail = _format_failure_msg(entry, default_err=default_err)
        prefix = f"{printable(state)} " if state and state != "failed" else ""
        return f"{prefix}{detail}{dl_suffix}{lag}"
    if reason == "crashed":
        err = single_line((entry.get("error") if prefer_entry_error else "") or "crashed (lock not held)")
        return f"{err}{lag}"
    if reason == "dead_lettered":
        return f"{int(entry.get('dead_lettered') or 0)} dead-lettered event(s)"
    if reason == "events_missed":
        return f"missed {em} compacted event(s)"
    if reason == "degraded":
        lr = entry.get("last_run")
        missed = (
            entry.get("incomplete_missed")
            if "incomplete_missed" in entry
            else (lr.get("incomplete_missed") if isinstance(lr, Mapping) else None)
        )
        return format_degraded_msg(missed, wrap=wrap_degraded)
    if reason == "overdue":
        eff_st = state or str(entry.get("status") or "")
        if eff_st == "deferred":
            err = single_line(entry.get("error") or "")
            return f"deferred overdue: {err}" if err else "deferred overdue"
        return "overdue schedule"
    return single_line(entry.get("error") or reason)


def _fmt_healthy_metrics(entry: Mapping[str, Any]) -> str:
    parts: list[str] = []
    if runs := int(entry.get("runs") or 0):
        parts.append(f"runs={runs:,}")
    if skips := int(entry.get("skips") or 0):
        parts.append(f"skips={skips:,}")
    if dur := int(entry.get("duration_ms") or 0):
        parts.append(_fmt_ms(dur))
    return "  ".join(parts)


def _fmt_detail(entry: Mapping[str, Any], *, now: datetime | None = None, verbose: bool = False) -> str:
    state = str(entry.get("status") or "idle")
    pool_tag = f"[{printable(str(entry['pool']))}] " if entry.get("pool") else ""
    dl_n = int(entry.get("dead_lettered") or 0)
    dl_suffix = f" ({dl_n} dead-lettered)" if dl_n else ""
    if state == "paused":
        if (until := str(entry.get("paused_until") or "")) and now is not None and (left := _fmt_until(until, now)):
            return f"{pool_tag}paused ({left})"
        return f"{pool_tag}paused"
    if rsn := _primary_reason(entry):
        detail = _reason_detail(
            rsn,
            entry,
            default_err="failed",
            wrap_degraded=True,
            state=state,
            dl_suffix=dl_suffix,
            prefer_entry_error=False,
        )
        backoff_suffix = (
            f" (backoff {left})"
            if (b_until := str(entry.get("backoff_until") or ""))
            and now is not None
            and (left := _fmt_until(b_until, now))
            else ""
        )
        return f"{pool_tag}{detail}{backoff_suffix}"
    if state == "ok" and isinstance(lr := entry.get("last_run"), Mapping) and (detail := _format_run_detail(lr)):
        return f"{pool_tag}{detail}{dl_suffix}"
    if not verbose:
        metrics = _fmt_healthy_metrics(entry)
        return f"{pool_tag}{metrics}{dl_suffix}".strip()
    desc = _trim_words(printable(str(entry.get("description") or "")), 100)
    return f"{pool_tag}{desc}{dl_suffix}"


def _summary_head(summary: Mapping[str, Any], *, color: bool) -> list[str]:
    p = ansi_codes(color)
    cnt = summary.get("counts") or {}
    ok = bool(summary.get("ok", True))
    att_n = len(summary.get("attention") or [])
    badge = (
        f"{p.ok}HEALTHY{p.rst}" if ok else f"{p.err}ATTENTION ({att_n or len(summary.get('problems') or [])}){p.rst}"
    )
    outside_tag = f"  {p.dim}(outside){p.rst}" if summary.get("inside_brain") is False else ""
    view_name = str(summary.get("view") or "")
    view_tag = f"  {p.cyn}view={printable(view_name)}{p.rst}" if view_name else ""
    paused_part = f"  paused={len(ps)}" if (ps := summary.get("paused")) else ""
    if view_name:
        counts_line = (
            f"  notes={int(cnt.get('notes', 0)):,}"
            f"  memories={int(cnt.get('memories', 0)):,}"
            f"  sources={int(cnt.get('sources', 0)):,}"
        )
    else:
        counts_line = (
            f"  notes={int(cnt.get('notes', 0)):,}"
            f"  memories={int(cnt.get('memories', 0)):,}"
            f"  loops={int(cnt.get('loops', 0)):,}"
            f"  events={int(summary.get('events_seq') or 0):,}"
            f"{paused_part}"
        )
    return [
        f"Brain: {p.bold}{printable(str(summary.get('brain', '')))}{p.rst}{view_tag}  [{badge}]{outside_tag}",
        counts_line,
    ]


def _neg_epoch(raw_iso: str) -> float:
    return -dt.timestamp() if (dt := parse_iso_utc(raw_iso)) is not None else 0.0


def _primary_reason(data: Mapping[str, Any]) -> str:
    st = str(data.get("status") or "idle")
    consec = int(data.get("consecutive_failures") or 0)
    reasons = _reasons_set(data)
    if st == "paused":
        return ""
    if "failed" in reasons or st == "failed" or consec > 0:
        return "failed"
    for rsn in REASON_ORDER[1:]:
        if (
            rsn in reasons
            or (rsn == "dead_lettered" and int(data.get("dead_lettered") or 0) > 0)
            or (rsn == "events_missed" and int(data.get("events_missed") or 0) > 0)
        ):
            return rsn
    return ""


def _loop_sort_key(item: tuple[str, dict[str, Any]]) -> tuple[Any, ...]:
    name, data = item
    st = str(data.get("status") or "idle")
    ts = str(data.get("last_start" if st == "running" else "last_end") or data.get("last_success") or "")
    if st == "paused":
        return (_STATE_ORDER["paused"], 0, 0.0, name)
    if rsn := _primary_reason(data):
        prio, _, _ = REASON_META[rsn]
        tie = (
            -int(data.get("consecutive_failures") or 0)
            if rsn == "failed"
            else (
                -int(data.get("dead_lettered") or 0)
                if rsn == "dead_lettered"
                else (-int(data.get("events_missed") or 0) if rsn == "events_missed" else 0)
            )
        )
        return (prio, tie, _neg_epoch(ts), name)
    return (_STATE_ORDER.get(st, _STATE_ORDER["idle"]), 0, _neg_epoch(ts), name)


def _build_loop_rows(
    loops_map: Mapping[str, Any], instant: datetime, *, color: bool, verbose: bool = False
) -> tuple[str, list[str], int]:
    p = ansi_codes(color)
    enabled = [(name, data) for name, data in loops_map.items() if isinstance(data, dict) and data.get("enabled", True)]
    enabled.sort(key=_loop_sort_key)
    disabled = len(loops_map) - len(enabled)
    if not enabled:
        return "", [], disabled
    table_rows: list[tuple[tuple[str, str], ...]] = []
    for name, data in enabled:
        st = str(data.get("status") or "idle")
        if st == "paused":
            st_lbl, st_color = "paused", p.dim
        elif rsn := _primary_reason(data):
            _, default_lbl, sev = REASON_META[rsn]
            st_lbl = st if rsn == "failed" else default_lbl
            st_color = p.err if sev == "err" else p.warn
        else:
            st_lbl = st
            st_color = p.cyn if st == "running" else (p.ok if st == "ok" else (p.warn if st == "deferred" else p.dim))
        ts = str(data.get("last_start" if st == "running" else "last_end") or data.get("last_success") or "")
        trig = printable(str(data.get("trigger") or data.get("mode") or ""))
        age = _fmt_age(ts, instant, live=st == "running")
        table_rows.append(
            (
                (printable(name), p.bold),
                (trig, ""),
                (printable(st_lbl)[:16], st_color),
                (age, ""),
                (_fmt_detail(data, now=instant, verbose=verbose), ""),
            )
        )
    hdr, rows = format_table(
        (("LOOP", 4), ("TRIGGER", 7), ("STATE", 8), ("WHEN", 8), ("DETAIL", 0)), table_rows, color=color
    )
    return hdr, rows, disabled


def _build_attention_rows(attention: Sequence[Mapping[str, Any]], *, color: bool) -> list[str]:
    p = ansi_codes(color)
    items = [it for it in attention if isinstance(it, Mapping)]
    if not items:
        return []
    table_rows = [
        (
            (printable(str(it.get("name") or "")), p.bold),
            (rsn, p.err if REASON_META.get(rsn, (9, "", "warn"))[2] == "err" else p.warn),
            (_reason_detail(rsn, it, default_err="last run failed", wrap_degraded=False), ""),
        )
        for it in items
        for rsn in (printable(str(it.get("reason") or "")),)
    ]
    hdr, rows = format_table((("LOOP", 4), ("REASON", 6), ("DETAIL", 0)), table_rows, color=color)
    return ["", hdr, *rows]


def _alert_lines(summary: Mapping[str, Any]) -> list[str]:
    alerts: list[str] = []
    if unbuilt := summary.get("unbuilt_notes"):
        alerts.append(f"  unbuilt notes: {', '.join(printable(str(v)) for v in unbuilt)} (run: bf build)")
    orphans = summary.get("orphans")
    if isinstance(orphans, Mapping):
        flat = sorted({str(v) for key in ("states", "dirs", "logs") for v in (orphans.get(key) or ())})
        if flat:
            alerts.append(f"  orphans: {', '.join(printable(v) for v in flat)} (run: bf state prune)")
    if summary.get("index_stale"):
        alerts.append("  index: stale (run: bf build)")
    if scale := summary.get("scale_warnings"):
        alerts.append(f"  scale warnings: {'; '.join(printable(str(w)) for w in scale[:3])}")
    if probs := summary.get("problems"):
        att_names = {
            str(it.get("name") or "")
            for it in (summary.get("attention") or ())
            if isinstance(it, Mapping) and it.get("name")
        }
        extra_probs = [p for p in probs if not any(str(p).startswith(f"loops.{n}:") for n in att_names)]
        alerts.extend(f"  ! {printable(str(p))}" for p in extra_probs[:5])
    return alerts


def format_status_text(
    summary: Mapping[str, Any], *, color: bool = False, now: datetime | None = None, verbose: bool = False
) -> str:
    """Format a compact, calm bird's-eye overview for humans (all loops when `loops` is included, attention-only otherwise)."""
    instant = datetime.now(UTC) if now is None else now.astimezone(UTC)
    p = ansi_codes(color)
    lines = _summary_head(summary, color=color)
    if isinstance(loops_map := summary.get("loops"), Mapping) and loops_map:
        hdr, rows, disabled = _build_loop_rows(loops_map, instant, color=color, verbose=verbose)
        if rows:
            lines.extend(["", hdr, *rows])
        if disabled:
            lines.append(f"  {p.dim}({disabled} disabled loop(s)){p.rst}")
    else:
        if isinstance(att := summary.get("attention"), Sequence) and not isinstance(att, str) and att:
            lines.extend(_build_attention_rows(att, color=color))
        if isinstance(paused := summary.get("paused"), Sequence) and not isinstance(paused, str) and paused:
            lines.append(f"  {p.dim}paused: {', '.join(printable(str(ps)) for ps in paused)}{p.rst}")
    lines.extend(_alert_lines(summary))
    return "\n".join(lines) + "\n"


def format_live_screen(
    summary: Mapping[str, Any],
    *,
    recent: Sequence[str] = (),
    footer: str = "",
    color: bool = False,
    now: datetime | None = None,
    cols: int | None = None,
    rows: int | None = None,
) -> str:
    """Format a failure-first live status screen with optional recent activity lines and terminal bounds."""
    p = ansi_codes(color)
    body = format_status_text(summary, color=color, now=now).rstrip("\n").splitlines()
    foot_lines = ["", f"{p.dim}{printable(footer)}{p.rst}"] if footer else []
    recent_clean = [f"  {ln.rstrip()}" for ln in recent[-5:] if ln.strip()]

    if rows is not None and rows >= 6:
        avail_body = max(3, rows - len(foot_lines))
        if len(body) > avail_body:
            if rows >= 16 and recent_clean:
                keep_recent = min(len(recent_clean), 3)
                recent_clean = recent_clean[-keep_recent:]
                avail_body = max(3, avail_body - (2 + keep_recent))
            else:
                recent_clean = []
            hidden = len(body) - (avail_body - 1)
            body = [*body[: avail_body - 1], f"  {p.dim}… (+{hidden} more; run bf status --loops --format text){p.rst}"]
        elif recent_clean:
            spare = avail_body - len(body) - 2
            recent_clean = recent_clean[-spare:] if spare > 0 else []

    out = list(body)
    if recent_clean:
        out.extend(["", f"  {p.hdr}RECENT{p.rst}", *recent_clean])
    out.extend(foot_lines)
    if cols is not None and cols >= 16:
        out = [_clip_ansi(ln, cols) for ln in out]
    return "\n".join(out) + "\n"


def paint_frame(frame: str, *, tty: bool) -> bytes:
    """Render `frame` as a flicker-free ANSI in-place repaint on TTYs or plain UTF-8 text otherwise."""
    if not tty:
        return frame.encode("utf-8")
    lines = frame.rstrip("\n").splitlines()
    return ("\033[H" + "\n".join(f"{ln}\033[K" for ln in lines) + "\033[J").encode("utf-8")


def live_frame_bytes(
    summary: Mapping[str, Any],
    *,
    tty: bool,
    recent: Sequence[str] = (),
    footer: str = "",
    color: bool = False,
) -> bytes:
    """Format a live screen sized to the terminal (when `tty`) and encode it for painting."""
    cols, rows = shutil.get_terminal_size((100, 30)) if tty else (None, None)
    return paint_frame(
        format_live_screen(summary, recent=recent, footer=footer, color=color, cols=cols, rows=rows), tty=tty
    )


def _format_recover_detail(payload: Mapping[str, Any]) -> str:
    reason = printable(str(payload.get("reason") or ""))
    loop_name = printable(str(payload.get("loop") or ""))
    if reason == "signal":
        return "retrying failed loops (SIGUSR1)"
    if reason == "loop_recovered" and loop_name:
        return f"retrying failed loops after {loop_name} recovered"
    return f"retrying failed loops ({reason})" if reason else "retrying failed loops"


def _watch_loop_parts(payload: Mapping[str, Any], p: Palette) -> tuple[str, str, str]:
    name, state = printable(str(payload.get("loop") or "")), str(payload.get("status") or "")
    dur, summary = _fmt_ms(int(payload.get("duration_ms") or 0)), payload.get("summary")
    if state == "ok":
        tag_c, tag_l, detail = (
            p.ok,
            "ok",
            _format_run_detail(summary, compact=True) if isinstance(summary, dict) else "",
        )
    elif state == "skipped":
        tag_c, tag_l, detail = p.dim, "skip", "skipped"
    elif state == "deferred":
        tag_c, tag_l, detail = p.warn, "defer", printable(str(payload.get("error") or "deferred"))
    elif state == "stopped":
        tag_c, tag_l, detail = p.cyn, "stop", "stopped"
    else:
        tag_c, tag_l, detail = p.err, "fail", printable(str(payload.get("error") or state))
    return tag_c, tag_l, f"{name}  {detail}  {p.dim}{dur}{p.rst}"


def _watch_event_parts(event: str, payload: Mapping[str, Any], p: Palette) -> tuple[str, str, str]:
    if event == "watch.build":
        ok, probs = bool(payload.get("ok", True)), payload.get("problems") or []
        tail = ""
        if not ok and probs:
            tail = f"  {single_line(probs[0], 100)}" + (
                f" (+{len(probs) - 1} more; run bf check)" if len(probs) > 1 else ""
            )
        elif idx_w := single_line(payload.get("index_warning") or "", 100):
            tail = f"  index warning: {idx_w}"
        built_c, rem_n = printable(str(payload.get("written", 0))), int(payload.get("removed") or 0)
        counts = f"{built_c} built, {rem_n} removed" if rem_n else f"{built_c} built"
        return (p.ok if ok else p.err), "build", f"{printable(str(payload.get('notes', 0)))} notes ({counts}){tail}"
    if event == "watch.loop":
        return _watch_loop_parts(payload, p)
    if event == "watch.daemon":
        name, state = printable(str(payload.get("loop") or "")), printable(str(payload.get("state") or ""))
        detail = printable(str(payload.get("error") or ""))
        is_ok = payload.get("ok", state in {"started", "healthy", "stopped", "deferred"} and not detail)
        tag_c = p.warn if state == "deferred" else (p.cyn if is_ok else p.err)
        return tag_c, "daemon", f"{name} {state}{f': {detail}' if detail else ''}"
    if event in {"watch.started", "watch.stopped"}:
        return p.cyn, ("start" if event == "watch.started" else "stop"), printable(str(payload.get("brain") or ""))
    if event == "watch.wake":
        slept = max(0, round(float(payload.get("slept_seconds") or 0)))
        settle = max(0, round(float(payload.get("settle_seconds") or 0)))
        return p.cyn, "wake", f"resumed after {_fmt_coarse_duration(slept)} (settling {settle}s)"
    if event == "watch.network":
        net_state = printable(str(payload.get("state") or ""))
        if net_state == "online":
            return p.ok, "network", "online (resuming network loops)"
        held = int(payload.get("held") or 0)
        detail = f"offline (holding {held} loop(s))" if held else "offline"
        return p.warn, "network", detail
    if event == "watch.recover":
        return p.cyn, "recover", _format_recover_detail(payload)
    msg = printable(str(payload.get("error") or payload.get("message") or event))
    if loop_name := printable(str(payload.get("loop") or "")):
        msg = f"{loop_name}: {msg}"
    return p.err, "error", msg


def format_watch_line(event: str, payload: Mapping[str, Any], *, color: bool = False) -> str:
    """Format one human-readable scrolling event line for `bf watch --format text`."""
    ts = printable(str(payload.get("time") or now_utc())[11:19])
    p = ansi_codes(color)
    tag_c, tag_lbl, body = _watch_event_parts(event, payload, p)
    return f"{p.dim}{ts}{p.rst}  {tag_c}{tag_lbl:<7}{p.rst}  {body}\n"
