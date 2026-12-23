"""Human text formatters and ANSI-safe truncation helpers for `bf` read-only CLI commands."""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Mapping, Sequence
from typing import Any, NamedTuple

from bf.models import printable

ANSI_SGR_RE = re.compile(r"\033\[[0-9;]*m")


class Palette(NamedTuple):
    """ANSI SGR color codes (or empty strings when color is disabled)."""

    bold: str
    hdr: str
    ok: str
    warn: str
    err: str
    cyn: str
    dim: str
    rst: str


_NO_COLOR = Palette("", "", "", "", "", "", "", "")
_COLOR = Palette("\033[1m", "\033[1;34m", "\033[1;32m", "\033[1;33m", "\033[1;31m", "\033[1;36m", "\033[90m", "\033[0m")


def single_line(val: object, limit: int | None = None) -> str:
    """Collapse whitespace and sanitize control/bidi characters, optionally slicing to `limit` chars."""
    text = printable(" ".join(str(val).split()))
    return text if limit is None else text[:limit]


def cap_raw_bytes(text: str, max_bytes: int | None, *, warn: bool = False) -> str:
    """Truncate plain UTF-8 text to at most `max_bytes` bytes on a valid codepoint boundary."""
    if max_bytes is None:
        return text
    raw_b = text.encode("utf-8")
    if len(raw_b) <= max_bytes:
        return text
    if warn:
        sys.stderr.write(f"bf: warning: truncated output to {max_bytes} bytes\n")
    return raw_b[:max_bytes].decode("utf-8", errors="ignore")


def cap_ansi_bytes(text: str, max_bytes: int | None, *, color: bool, warn: bool = False) -> str:
    """Cap rendered `--format text` output to `max_bytes` UTF-8 bytes without splitting ANSI SGR escape sequences."""
    if max_bytes is None or len(text.encode("utf-8")) <= max_bytes:
        return text
    if not color or "\033[" not in text:
        return cap_raw_bytes(text, max_bytes, warn=warn)
    if warn:
        sys.stderr.write(f"bf: warning: truncated output to {max_bytes} bytes\n")
    if max_bytes < 5:
        return cap_raw_bytes(ANSI_SGR_RE.sub("", text), max_bytes, warn=False)
    out: list[str] = []
    used = pos = 0
    had_ansi = False
    limit = max_bytes - 4
    for m in ANSI_SGR_RE.finditer(text):
        seg = text[pos : m.start()]
        seg_b = seg.encode("utf-8")
        if used + len(seg_b) > limit:
            out.append(seg_b[: max(0, limit - used)].decode("utf-8", errors="ignore"))
            break
        out.append(seg)
        used += len(seg_b)
        seq = m.group(0)
        if used + len(seq) > limit:
            break
        out.append(seq)
        used += len(seq)
        had_ansi = True
        pos = m.end()
    else:
        tail_b = text[pos:].encode("utf-8")
        out.append(tail_b[: max(0, limit - used)].decode("utf-8", errors="ignore"))
    if had_ansi:
        out.append("\033[0m")
    return "".join(out)


def is_interactive_tty() -> bool:
    """Return True when `stdout` is an interactive non-dumb terminal."""
    return bool(sys.stdout.isatty()) and os.environ.get("TERM", "") not in {"", "dumb"}


def stdout_color(*, no_color: bool = False) -> bool:
    """Return True when ANSI colors should be emitted on `stdout` (`NO_COLOR` > `FORCE_COLOR`/`CLICOLOR_FORCE` > TTY)."""
    if no_color or os.environ.get("NO_COLOR", ""):
        return False
    if os.environ.get("FORCE_COLOR", "") not in {"", "0"} or os.environ.get("CLICOLOR_FORCE", "") not in {"", "0"}:
        return True
    return is_interactive_tty()


def ansi_codes(color: bool) -> Palette:
    """Return `(bold, hdr, ok, warn, err, cyn, dim, rst)` ANSI SGR codes when `color` is enabled."""
    return _COLOR if color else _NO_COLOR


def format_table(
    headers: Sequence[tuple[str, int]],
    rows: Sequence[Sequence[tuple[str, str]]],
    *,
    color: bool,
) -> tuple[str, list[str]]:
    """Format an aligned 2-space-indented ANSI table, returning `(header_line, formatted_rows)`."""
    p = ansi_codes(color)
    widths = [max(min_w, len(h), *(len(row[i][0]) for row in rows)) for i, (h, min_w) in enumerate(headers[:-1])]
    hdr_cells = [f"{h:<{w}}" for (h, _), w in zip(headers[:-1], widths, strict=True)] + [headers[-1][0]]
    hdr = f"  {p.hdr}{'  '.join(hdr_cells)}{p.rst}"
    out: list[str] = []
    for row in rows:
        cells = [
            f"{sty}{val:<{w}}{p.rst}" if sty else f"{val:<{w}}" for (val, sty), w in zip(row[:-1], widths, strict=True)
        ]
        last_val, last_sty = row[-1]
        cells.append(f"{last_sty}{last_val}{p.rst}" if last_sty else last_val)
        out.append(f"  {'  '.join(cells)}".rstrip())
    return hdr, out


def _append_footers(
    lines: list[str], res: Mapping[str, Any], *, color: bool, stale_hint: str = "(index stale; run bf build)"
) -> None:
    p = ansi_codes(color)
    if res.get("truncated"):
        lines.append(f"  {p.dim}(truncated; pass -n/--limit or --all){p.rst}")
    if excl_n := int(res.get("excluded_count") or 0):
        lines.append(f"  {p.dim}({excl_n} excluded source(s); pass --all-sources){p.rst}")
    if excl_ev := int(res.get("excluded_events") or 0):
        kinds_s = ", ".join(printable(str(k)) for k in (res.get("excluded_kinds") or ()))
        lines.append(f"  {p.dim}(excluding {excl_ev} {kinds_s} event(s); pass --all-kinds){p.rst}")
    if unbuilt := res.get("unbuilt_notes"):
        lines.append(f"  {p.dim}unbuilt notes: {', '.join(printable(str(u)) for u in unbuilt)} (run: bf build){p.rst}")
    if res.get("index_stale"):
        lines.append(f"  {p.dim}{stale_hint}{p.rst}")


def trim_words(text: str, limit: int) -> str:
    """Trim `text` to at most `limit` characters on a word boundary when whitespace exists."""
    cleaned = " ".join(text.split())
    if len(cleaned) <= limit:
        return cleaned
    if limit <= 1:
        return cleaned[:limit]
    if cleaned[limit].isspace():
        return cleaned[:limit].rstrip()
    parts = cleaned[: limit - 1].rsplit(None, 1)
    return f"{parts[0]}…" if len(parts) == 2 and parts[0] else f"{cleaned[: limit - 1]}…"


def _format_kv_preview(data: Mapping[str, Any], *, limit: int = 100) -> str:
    parts: list[str] = []
    for k, v in data.items():
        if v is None or v == "" or v == [] or v == {}:
            continue
        val_s = (
            single_line(v)
            if isinstance(v, (str, int, float, bool))
            else printable(json.dumps(v, ensure_ascii=False, separators=(",", ":")))
        )
        parts.append(f"{printable(str(k))}={trim_words(val_s, 48)}")
        if sum(len(p) + 1 for p in parts) >= limit:
            break
    return trim_words(" ".join(parts), limit) if parts else ""


def fmt_ms(dur_ms: int) -> str:
    """Format millisecond duration as `<N>ms` or `<N.N>s`."""
    return f"{dur_ms}ms" if dur_ms < 1000 else f"{dur_ms / 1000:.1f}s"


def format_run_detail(last_run: Mapping[str, Any], *, compact: bool = False) -> str:
    """Render sanitized `+added ~updated -removed` / `emitted` / `notes` detail from a loop run summary."""
    if "records" in last_run:
        diffs = " ".join(
            f"{sym}{printable(str(val))[:16]}"
            for sym, key in (("+", "added"), ("~", "updated"), ("-", "removed"))
            if (val := last_run.get(key))
        )
        total = printable(str(last_run.get("records") or 0))[:16]
        missed = last_run.get("incomplete_missed")
        inc = (
            f" [incomplete: {missed} missed]"
            if last_run.get("incomplete") and type(missed) is int and missed > 0
            else (" [incomplete]" if last_run.get("incomplete") else "")
        )
        if diffs:
            return (f"{diffs} · {total} records{inc}") if compact else f"{diffs} ({total} total){inc}"
        return f"{total} unchanged{inc}"
    if "emitted" in last_run:
        return f"{printable(str(last_run['emitted']))[:16]} emitted"
    if "notes" in last_run:
        notes_c = printable(str(last_run["notes"]))[:16]
        built_c = printable(str(last_run.get("written", 0)))[:16]
        return f"{notes_c} notes ({built_c} built)"
    return ""


def format_check_text(res: Mapping[str, Any], *, color: bool = False) -> str:
    """Format a compact, calm human summary for `bf check --format text`."""
    p = ansi_codes(color)
    sm = res.get("summary") or {}
    cnt = res.get("counts") or {}
    errs, warns = int(sm.get("errors") or 0), int(sm.get("warnings") or 0)
    badge = f"{p.ok}OK{p.rst}" if res.get("ok") else f"{p.err}FAILED ({errs} errors, {warns} warnings){p.rst}"
    notes_v = "skipped" if cnt.get("notes") is None else f"{int(cnt['notes']):,}"
    mem_v = "skipped" if cnt.get("memories") is None else f"{int(cnt['memories']):,}"
    scope = str(res.get("scope") or "all")
    scope_tag = f" ({printable(scope)})" if scope != "all" else ""
    lines = [
        f"Check{scope_tag}: {p.bold}{printable(str(res.get('brain', '')))}{p.rst}  [{badge}]",
        f"  notes={notes_v}  memories={mem_v}  errors={errs}  warnings={warns}",
    ]
    if probs := res.get("problems"):
        lines.extend(["", *(f"  - {printable(str(pr))}" for pr in probs)])
    _append_footers(lines, res, color=color)
    return "\n".join(lines) + "\n"


def format_review_text(res: dict[str, Any], *, color: bool = False) -> str:
    """Format a compact, calm human summary for `bf review --format text`."""
    p = ansi_codes(color)
    probs, stale = res.get("problems") or [], res.get("stale") or []
    total_stale, open_tasks = int(res.get("total_stale") or 0), int(res.get("total_tasks_open") or 0)
    ok_badge = f"{p.ok}FRESH{p.rst}" if total_stale == 0 else f"{p.warn}STALE ({total_stale}){p.rst}"
    badge = ok_badge if res.get("ok", True) else f"{p.err}FAILED{f' ({len(probs)} problems)' if probs else ''}{p.rst}"
    scoped_refs = res.get("refs")
    scope_tag = (
        f" ({len(scoped_refs)} ref{'s' if len(scoped_refs) != 1 else ''})"
        if isinstance(scoped_refs, list) and scoped_refs
        else ""
    )
    due_count_s = f"  due_tasks={int(res['total_tasks_due'])}" if "total_tasks_due" in res else ""
    lines = [
        f"Review{scope_tag}: {p.bold}{printable(str(res.get('brain', '')))}{p.rst}  [{badge}]",
        f"  stale={total_stale}  open_tasks={open_tasks}{due_count_s}",
    ]
    if stale:
        table_rows = [
            (
                (printable(str(it.get("ref", ""))), p.bold),
                (printable(",".join(str(r) for r in (it.get("reasons") or ()))), ""),
                (
                    f"newer: {', '.join(newer)}{' (+more)' if it.get('newer_truncated') else ''}"
                    if (newer := [printable(str(n)) for n in (it.get("newer") or ())])
                    else printable(str(it.get("title") or "")),
                    "",
                ),
            )
            for it in stale
        ]
        hdr, rows = format_table((("REF", 3), ("REASONS", 7), ("DETAIL", 0)), table_rows, color=color)
        lines.extend(["", hdr, *rows])
    if due_tasks := res.get("due_tasks"):
        due_rows = [
            (
                (printable(str(it.get("due", ""))), p.err if it.get("overdue") else p.warn),
                (
                    printable(f"{it.get('ref', '')}#{it['section']}" if it.get("section") else str(it.get("ref", ""))),
                    p.cyn,
                ),
                (single_line(it.get("text") or "", limit=100), ""),
            )
            for it in due_tasks
        ]
        d_hdr, d_rows = format_table((("DUE", 10), ("REF", 3), ("TASK", 0)), due_rows, color=color)
        lines.extend(["", d_hdr, *d_rows])
    if res.get("due_truncated") and not res.get("truncated"):
        shown_d = len(due_tasks or ())
        total_d = int(res.get("total_tasks_due") or shown_d)
        lines.append(f"\n  {p.dim}(showing {shown_d} of {total_d} due tasks; pass -n/--limit or --all){p.rst}")
    _append_footers(lines, res, color=color)
    if probs:
        lines.extend(["", *(f"  ! {printable(str(pr))}" for pr in probs)])
    return "\n".join(lines) + "\n"


def fmt_bytes(size: int) -> str:
    """Format byte size as `<N> B` or `<N.N> KiB`."""
    return f"{size:,} B" if size < 1024 else f"{size / 1024:.1f} KiB"


def _short_date(mapping: Mapping[str, Any]) -> str:
    raw = str(mapping.get("updated") or mapping.get("created") or "")
    return printable(raw[:10]) if raw else ""


def format_query_text(res: dict[str, Any], *, color: bool = False) -> str:
    """Format a compact ranked human listing for `bf query --format text`."""
    p = ansi_codes(color)
    items = res.get("items") or []
    hdr = f"Query ({printable(str(res.get('engine', '')))}): {len(items)} result(s)"
    if q := res.get("query"):
        hdr += f" for {printable(str(q))!r}"
    lines = [f"{p.bold}{hdr}{p.rst}"]
    if items:
        lines.append("")
        for it in items:
            ref = printable(str(it.get("ref") or ""))
            title = printable(str(it.get("title") or ""))
            snip = printable(str(it.get("snippet") or it.get("description") or ""))
            anc = f"#{printable(str(it['anchor']))}" if it.get("anchor") else ""
            status_s = printable(str(it["status"])) if it.get("status") else ""
            if sup := it.get("superseded_by"):
                status_s = f"{status_s} -> {printable(str(sup))}" if status_s else f"-> {printable(str(sup))}"
            badge_parts = [x for x in (status_s, _short_date(it)) if x]
            sz = it.get("section_bytes") if anc else it.get("bytes")
            if not isinstance(sz, int) or sz <= 0:
                sz = it.get("bytes")
            if isinstance(sz, int) and sz > 0:
                badge_parts.append(f"~{fmt_bytes(sz)}")
            badge = f"  {p.dim}[{', '.join(badge_parts)}]{p.rst}" if badge_parts else ""
            raw_ancs = it.get("anchors")
            extra_ancs = (
                [printable(str(a)) for a in raw_ancs[1:] if a]
                if isinstance(raw_ancs, Sequence) and not isinstance(raw_ancs, str) and len(raw_ancs) > 1
                else []
            )
            more_anc = f" {p.dim}(+{', '.join(f'#{a}' for a in extra_ancs)}){p.rst}" if extra_ancs else ""
            lines.append(f"  {p.cyn}{ref}{anc}{p.rst}{more_anc}  {p.bold}{title}{p.rst}{badge}")
            if title and snip.startswith(f"{title} "):
                snip = snip[len(title) :].lstrip(" -:|")
            if snip and snip != title:
                lines.append(f"    {p.dim}{trim_words(snip, 140)}{p.rst}")
    _append_footers(lines, res, color=color, stale_hint="(index stale; run bf build for fast BM25 FTS5 search)")
    return "\n".join(lines) + "\n"


def format_events_text(res: dict[str, Any], *, color: bool = False) -> str:
    """Format a compact read-only aligned table for `bf events --format text`."""
    p = ansi_codes(color)
    items = res.get("items") or []
    lines = [
        f"Events: {p.bold}{printable(str(res.get('brain', '')))}{p.rst}  (showing {len(items)} of {int(res.get('total') or 0)})"
    ]
    if items:
        table_rows = [
            (
                (f"#{int(it.get('seq') or 0)}", p.dim),
                (printable(str(it.get("time") or "")), p.dim),
                (printable(str(it.get("kind") or "")), p.cyn),
                (printable(str(it.get("source") or "")), p.bold),
                (
                    _format_kv_preview(data, limit=100)
                    if isinstance(data := it.get("data"), Mapping) and data
                    else (printable(json.dumps(data, ensure_ascii=False, separators=(",", ":")))[:100] if data else ""),
                    "",
                ),
            )
            for it in items
        ]
        hdr, rows = format_table(
            (("SEQ", 3), ("TIME", 4), ("KIND", 4), ("SOURCE", 6), ("DATA", 0)), table_rows, color=color
        )
        lines.extend(["", hdr, *rows])
    _append_footers(lines, res, color=color)
    return "\n".join(lines) + "\n"


def _state_badge(st: Mapping[str, Any], *, color: bool) -> str:
    p = ansi_codes(color)
    status_s = str(st.get("status") or "idle")
    if st.get("paused"):
        lbl, sty = "PAUSED", p.dim
    elif status_s == "failed" or int(st.get("consecutive_failures") or 0) > 0:
        lbl, sty = printable(status_s).upper(), p.err
    else:
        lbl = printable(status_s).upper()
        sty = p.cyn if status_s == "running" else (p.ok if status_s == "ok" else p.dim)
    return f"{sty}{lbl}{p.rst}"


def _state_extra_parts(st: Mapping[str, Any]) -> tuple[list[str], bool]:
    extras: list[str] = []
    warn = False
    if dl := int(st.get("dead_lettered") or 0):
        dl_seq = int(st.get("last_dead_letter_seq") or 0)
        extras.append(f"dead_lettered={dl}" + (f" (last_seq={dl_seq})" if dl_seq else ""))
        warn = True
    if pm := int(st.get("pending_events_missed") or 0):
        extras.append(f"pending_events_missed={pm}")
        warn = True
    if dur := int(st.get("duration_ms") or 0):
        extras.append(f"duration={fmt_ms(dur)}")
    if st.get("paused") and (pu := str(st.get("paused_until") or "")):
        extras.append(f"paused_until={printable(pu)}")
    return extras, warn


def format_state_show_text(res: Mapping[str, Any], *, color: bool = False) -> str:
    """Format a compact, calm human summary for `bf state show LOOP --format text`."""
    p = ansi_codes(color)
    brain, loop = printable(str(res.get("brain") or "")), printable(str(res.get("loop") or ""))
    st: Mapping[str, Any] = raw_st if isinstance(raw_st := res.get("state"), Mapping) else {}
    exists_tag = "" if res.get("exists") else f"  {p.dim}(no state file yet){p.rst}"
    lines = [
        f"State: {p.bold}{loop}{p.rst} ({brain})  [{_state_badge(st, color=color)}]{exists_tag}",
        (
            f"  runs={int(st.get('runs') or 0):,}"
            f"  skips={int(st.get('skips') or 0):,}"
            f"  failures={int(st.get('failures') or 0):,}"
            f"  consecutive_failures={int(st.get('consecutive_failures') or 0):,}"
            f"  event_seq={int(st.get('event_seq') or 0):,}"
        ),
    ]
    extras, warn_extras = _state_extra_parts(st)
    if extras:
        lines.append(f"  {p.warn if warn_extras else p.dim}{'  '.join(extras)}{p.rst}")
    lines.extend(
        f"  {p.dim}{key}={printable(val)}{p.rst}"
        for key in (
            "last_start",
            "last_end",
            "last_success",
            "last_change",
            "last_scheduled",
            "deferred_since",
            "first_failed_at",
        )
        if (val := str(st.get(key) or ""))
    )
    if isinstance(sl := st.get("schedule_last"), Mapping) and sl:
        pairs = ", ".join(f"{printable(str(k))}={printable(str(v))}" for k, v in sorted(sl.items()))
        lines.append(f"  {p.dim}schedule_last: {pairs}{p.rst}")
    if (
        isinstance(lr := st.get("last_run"), Mapping)
        and lr
        and (preview := format_run_detail(lr) or _format_kv_preview(lr, limit=160))
    ):
        lines.append(f"  {p.dim}last_run: {preview}{p.rst}")
    if err := str(st.get("error") or "").strip():
        lines.append(f"  {p.err}error: {single_line(err, 300)}{p.rst}")
    return "\n".join(lines) + "\n"


def format_logs_text(res: Mapping[str, Any], *, color: bool = False) -> str:
    """Format a compact read-only aligned table for `bf logs [LOOP] --format text`."""
    p = ansi_codes(color)
    items = res.get("items") or []
    loop_scope = printable(str(res.get("loop") or ""))
    scope_tag = f" ({loop_scope})" if loop_scope else ""
    lines = [
        f"Logs{scope_tag}: {p.bold}{printable(str(res.get('brain', '')))}{p.rst}  (showing {len(items)} of {int(res.get('total') or 0)})"
    ]
    if items:
        show_loop = not loop_scope
        table_rows: list[tuple[tuple[str, str], ...]] = []
        for it in items:
            if not isinstance(it, Mapping):
                continue
            ts = printable(str(it.get("time") or ""))
            sev = printable(str(it.get("severity") or "INFO")).upper()
            lp = printable(str(it.get("loop") or loop_scope))
            msg = single_line(it.get("message") or "", 120)
            detail_parts = [
                *(f"exit={ec}" for ec in (it.get("exit_code"),) if type(ec) is int and ec != 0),
                *(trim_words(printable(e), 160) for e in (str(it.get("error") or "").strip(),) if e),
            ]
            tail = "  ".join(detail_parts)
            full_msg = f"{msg}  {tail}".strip() if tail and tail not in msg else msg
            sev_c = (
                p.err
                if sev in {"ERROR", "CRITICAL", "FATAL"}
                else (p.warn if sev.startswith("WARN") else (p.ok if sev == "INFO" else p.cyn))
            )
            table_rows.append(((ts, p.dim), (sev, sev_c), *(((lp, p.bold),) if show_loop else ()), (full_msg, "")))
        headers: tuple[tuple[str, int], ...] = (
            ("TIME", 4),
            ("LEVEL", 5),
            *((("LOOP", 4),) if show_loop else ()),
            ("MESSAGE", 0),
        )
        hdr, rows = format_table(headers, table_rows, color=color)
        lines.extend(["", hdr, *rows])
    _append_footers(lines, res, color=color)
    return "\n".join(lines) + "\n"


def format_state_kv_text(res: Mapping[str, Any], *, color: bool = False) -> str:
    """Format a compact summary for `bf state kv get --format text`."""
    p = ansi_codes(color)
    brain, loop = printable(str(res.get("brain") or "")), printable(str(res.get("loop") or ""))
    if "key" in res:
        key = printable(str(res.get("key") or ""))
        if not res.get("exists"):
            return f"State kv: {p.bold}{loop}{p.rst} ({brain})  {p.dim}{key} (unset){p.rst}\n"
        val = res.get("value")
        val_s = val if isinstance(val, str) else json.dumps(val, ensure_ascii=False, separators=(",", ":"))
        return f"State kv: {p.bold}{loop}{p.rst} ({brain})\n  {p.cyn}{key}{p.rst}={printable(val_s)}\n"
    raw_items = res.get("items")
    items: Mapping[str, Any] = raw_items if isinstance(raw_items, Mapping) else {}
    lines = [f"State kv: {p.bold}{loop}{p.rst} ({brain})  ({len(items)} key(s))"]
    for k, v in sorted(items.items()):
        val_s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, separators=(",", ":"))
        lines.append(f"  {p.cyn}{printable(str(k))}{p.rst}={printable(val_s)}")
    return "\n".join(lines) + "\n"


def format_view_export_text(res: Mapping[str, Any], *, color: bool = False) -> str:
    """Format a compact summary for `bf view export VIEW DEST --format text`."""
    p = ansi_codes(color)
    brain, view_n = printable(str(res.get("brain") or "")), printable(str(res.get("view") or ""))
    dest = printable(str(res.get("dest") or ""))
    notes_n, src_n = int(res.get("notes") or 0), int(res.get("sources") or 0)
    if res.get("dry_run"):
        badge = f"{p.cyn}DRY-RUN{p.rst}"
    elif res.get("reused"):
        badge = f"{p.dim}REUSED{p.rst}"
    else:
        badge = f"{p.ok}EXPORTED{p.rst}"
    return (
        f"View export: {p.bold}{view_n}{p.rst} ({brain})  [{badge}]\n  dest={dest}  notes={notes_n}  sources={src_n}\n"
    )


def format_timers_text(res: Mapping[str, Any], *, color: bool = False) -> str:
    """Format a compact read-only aligned table for `bf timers list --format text`."""
    p = ansi_codes(color)
    items = res.get("items") or []
    lines = [
        f"Timers: {p.bold}{printable(str(res.get('brain', '')))}{p.rst}  (showing {len(items)} of {int(res.get('total') or 0)})"
    ]
    if items:
        rows_data = [
            (
                (printable(str(it.get("id") or "")), p.bold),
                (printable(str(it.get("fire_at") or "")), p.cyn),
                (printable(str(it.get("kind") or "")), ""),
                (printable(str(it.get("source") or "")), p.dim),
            )
            for it in items
            if isinstance(it, Mapping)
        ]
        hdr, rows = format_table((("ID", 2), ("FIRE AT", 7), ("KIND", 4), ("SOURCE", 6)), rows_data, color=color)
        lines.extend(["", hdr, *rows])
    _append_footers(lines, res, color=color)
    return "\n".join(lines) + "\n"


def format_intents_text(res: Mapping[str, Any], *, color: bool = False) -> str:
    """Format a compact aligned table for `bf intent list --format text`."""
    p = ansi_codes(color)
    items = res.get("items") or []
    lines = [
        f"Intents: {p.bold}{printable(str(res.get('brain', '')))}{p.rst}  (showing {len(items)} of {int(res.get('total') or 0)})"
    ]
    if items:
        rows_data = [
            (
                (printable(str(it.get("id") or "")), p.bold),
                (printable(str(it.get("status") or "")), p.warn if it.get("status") == "pending" else p.dim),
                (printable(str(it.get("kind") or "")), p.cyn),
                (printable(str(it.get("sha256") or "")[:12]), p.dim),
                (single_line(it.get("title") or "", 80), ""),
            )
            for it in items
            if isinstance(it, Mapping)
        ]
        hdr, rows = format_table(
            (("ID", 2), ("STATUS", 6), ("KIND", 4), ("SHA256", 12), ("TITLE", 0)), rows_data, color=color
        )
        lines.extend(["", hdr, *rows])
    _append_footers(lines, res, color=color)
    return "\n".join(lines) + "\n"


def format_intent_show_text(res: Mapping[str, Any], *, color: bool = False) -> str:
    """Format a single intent record for `bf intent show ID --format text`."""
    p = ansi_codes(color)
    it: Mapping[str, Any] = raw_it if isinstance(raw_it := res.get("intent"), Mapping) else {}
    iid = printable(str(it.get("id") or ""))
    st = printable(str(it.get("status") or ""))
    title = printable(str(it.get("title") or ""))
    lines = [
        f"Intent #{p.bold}{iid}{p.rst} ({printable(str(res.get('brain', '')))})  [{st.upper()}]",
        f"  {p.bold}{title}{p.rst}",
        f"  {p.dim}kind={printable(str(it.get('kind') or ''))}  source={printable(str(it.get('source') or ''))}  sha256={printable(str(it.get('sha256') or ''))}{p.rst}",
        f"  {p.dim}expires_at={printable(str(it.get('expires_at') or ''))}{f'  not_before={printable(str(nb))}' if (nb := it.get('not_before')) else ''}{p.rst}",
    ]
    if data := it.get("data"):
        lines.append(f"  {printable(json.dumps(data, ensure_ascii=False, separators=(',', ':')))}")
    if reason := it.get("reason"):
        lines.append(f"  {p.dim}reason={printable(str(reason))}{p.rst}")
    return "\n".join(lines) + "\n"
