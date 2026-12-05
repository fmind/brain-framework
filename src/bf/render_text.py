"""Human text formatters for `bf check`, `bf review`, `bf query`, `bf read`, and `bf events`."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Callable, Mapping
from typing import Any

from bf.models import printable, strip_unsafe_text


def stdout_color(*, no_color: bool = False) -> bool:
    """Return True when ANSI colors should be emitted on `stdout` (`NO_COLOR` > `FORCE_COLOR`/`CLICOLOR_FORCE` > TTY)."""
    if no_color or os.environ.get("NO_COLOR", ""):
        return False
    if os.environ.get("FORCE_COLOR", "") not in {"", "0"} or os.environ.get("CLICOLOR_FORCE", "") not in {"", "0"}:
        return True
    return sys.stdout.isatty() and os.environ.get("TERM", "") not in {"", "dumb"}


def ansi_codes(color: bool) -> tuple[str, str, str, str, str, str, str, str]:
    """Return `(bold, hdr, ok, warn, err, run, dim, rst)` ANSI SGR codes when `color` is enabled."""
    if not color:
        return ("", "", "", "", "", "", "", "")
    return ("\033[1m", "\033[1;34m", "\033[1;32m", "\033[1;33m", "\033[1;31m", "\033[1;36m", "\033[90m", "\033[0m")


def format_check_text(res: Mapping[str, Any], *, color: bool = False) -> str:
    """Format a compact, calm human summary for `bf check --format text`."""
    c_bold, _, c_ok, _, c_err, _, c_dim, c_rst = ansi_codes(color)
    sm = res.get("summary") or {}
    cnt = res.get("counts") or {}
    errs = int(sm.get("errors") or 0)
    warns = int(sm.get("warnings") or 0)
    badge = f"{c_ok}OK{c_rst}" if res.get("ok") else f"{c_err}FAILED ({errs} errors, {warns} warnings){c_rst}"
    notes_v = "skipped" if cnt.get("notes") is None else f"{int(cnt['notes']):,}"
    mem_v = "skipped" if cnt.get("memories") is None else f"{int(cnt['memories']):,}"
    scope = str(res.get("scope") or "all")
    scope_tag = f" ({printable(scope)})" if scope != "all" else ""
    head = f"Check{scope_tag}: {c_bold}{printable(str(res.get('brain', '')))}{c_rst}  [{badge}]"
    counts = f"  notes={notes_v}  memories={mem_v}  errors={errs}  warnings={warns}"
    lines = [head, counts]
    if probs := res.get("problems"):
        lines.extend(["", *(f"  - {printable(str(p))}" for p in probs)])
    if res.get("truncated"):
        lines.append(f"  {c_dim}(truncated; pass -n/--limit or --all){c_rst}")
    return "\n".join(lines) + "\n"


def format_review_text(res: dict[str, Any], *, color: bool = False) -> str:
    """Format a compact, calm human summary for `bf review --format text`."""
    c_bold, c_hdr, c_ok, c_warn, c_err, _, c_dim, c_rst = ansi_codes(color)
    probs = res.get("problems") or []
    stale = res.get("stale") or []
    total_stale = int(res.get("total_stale") or 0)
    open_tasks = int(res.get("total_tasks_open") or 0)
    ok_badge = f"{c_ok}FRESH{c_rst}" if total_stale == 0 else f"{c_warn}STALE ({total_stale}){c_rst}"
    badge = ok_badge if res.get("ok", True) else f"{c_err}FAILED{f' ({len(probs)} problems)' if probs else ''}{c_rst}"
    scoped_refs = res.get("refs")
    scope_tag = (
        f" ({len(scoped_refs)} ref{'s' if len(scoped_refs) != 1 else ''})"
        if isinstance(scoped_refs, list) and scoped_refs
        else ""
    )
    lines = [
        f"Review{scope_tag}: {c_bold}{printable(str(res.get('brain', '')))}{c_rst}  [{badge}]",
        f"  stale={total_stale}  open_tasks={open_tasks}",
    ]
    if stale:
        ref_w = max(3, *(len(printable(str(it.get("ref", "")))) for it in stale))
        lines.extend(["", f"  {c_hdr}{'REF':<{ref_w}}  {'REASONS':<22}  DETAIL{c_rst}"])
        for it in stale:
            newer = [printable(str(n)) for n in (it.get("newer") or ())]
            detail = f"newer: {', '.join(newer)}" if newer else printable(str(it.get("title") or ""))
            rsn = printable(",".join(str(r) for r in (it.get("reasons") or ())))
            lines.append(f"  {c_bold}{printable(str(it.get('ref', ''))):<{ref_w}}{c_rst}  {rsn:<22}  {detail}")
    if res.get("truncated"):
        lines.append(f"  {c_dim}(truncated; pass -n/--limit or --all){c_rst}")
    if unbuilt := res.get("unbuilt_notes"):
        lines.append(f"  {c_dim}unbuilt notes: {', '.join(printable(str(u)) for u in unbuilt)} (run: bf build){c_rst}")
    if res.get("index_stale"):
        lines.append(f"  {c_dim}(index stale; run bf build){c_rst}")
    if probs:
        lines.extend(["", *(f"  ! {printable(str(p))}" for p in probs)])
    return "\n".join(lines) + "\n"


_MEMORY_CORE_KEYS = frozenset(
    (
        "id",
        "ref",
        "source",
        "kind",
        "title",
        "type",
        "status",
        "created",
        "updated",
        "tags",
        "url",
        "description",
        "text",
        "links",
        "headings",
        "tasks",
        "sha256",
        "ingested_at",
    )
)


def _date_meta_part(mapping: Mapping[str, Any]) -> str:
    if upd := mapping.get("updated"):
        return f"updated={printable(str(upd))}"
    if cr := mapping.get("created"):
        return f"created={printable(str(cr))}"
    return ""


def _short_date(mapping: Mapping[str, Any]) -> str:
    raw = str(mapping.get("updated") or mapping.get("created") or "")
    return printable(raw[:10]) if raw else ""


def _format_links_line(links: object, c_dim: str, c_rst: str, *, cap: int = 8) -> str:
    if not isinstance(links, list) or not links:
        return ""
    targets: list[str] = []
    for item in links:
        if isinstance(item, str) and item:
            targets.append(printable(item))
        elif isinstance(item, Mapping) and isinstance(to_v := item.get("to"), str) and to_v:
            targets.append(printable(to_v))
    if not targets:
        return ""
    shown = ", ".join(targets[:cap])
    extra = f" (+{len(targets) - cap} more)" if len(targets) > cap else ""
    return f"  {c_dim}links={shown}{extra}{c_rst}"


def _format_extra_fields(rec: Mapping[str, Any]) -> list[str]:
    parts: list[str] = []
    for key, val in rec.items():
        if key in _MEMORY_CORE_KEYS or val is None or val == "":
            continue
        if isinstance(val, (str, int, float, bool)):
            parts.append(f"{printable(str(key))}={printable(str(val))[:80]}")
        elif key == "attributes" and isinstance(val, Mapping):
            for ak, av in val.items():
                if isinstance(av, (str, int, float, bool)) and av != "":
                    parts.append(f"{printable(str(ak))}={printable(str(av))[:80]}")
        if len(parts) >= 8:
            break
    return parts[:8]


def format_query_text(res: dict[str, Any], *, color: bool = False) -> str:
    """Format a compact ranked human listing for `bf query --format text`."""
    c_bold, _, _, _, _, c_cyn, c_dim, c_rst = ansi_codes(color)
    items = res.get("items") or []
    hdr = f"Query ({printable(str(res.get('engine', '')))}): {len(items)} result(s)"
    if q := res.get("query"):
        hdr += f" for {printable(str(q))!r}"
    lines = [f"{c_bold}{hdr}{c_rst}"]
    if items:
        lines.append("")
        for it in items:
            ref = printable(str(it.get("ref") or ""))
            title = printable(str(it.get("title") or ""))
            snip = printable(str(it.get("snippet") or it.get("description") or ""))
            anc = f"#{printable(str(it['anchor']))}" if it.get("anchor") else ""
            badge_parts = [p for p in (printable(str(it["status"])) if it.get("status") else "", _short_date(it)) if p]
            if not anc and it.get("kind") == "note" and isinstance(sz := it.get("bytes"), int) and sz > 0:
                badge_parts.append(f"~{_fmt_bytes(sz)}")
            badge = f"  {c_dim}[{', '.join(badge_parts)}]{c_rst}" if badge_parts else ""
            lines.append(f"  {c_cyn}{ref}{anc}{c_rst}  {c_bold}{title}{c_rst}{badge}")
            if snip and snip != title:
                lines.append(f"    {c_dim}{snip[:140]}{c_rst}")
    if res.get("truncated"):
        lines.append(f"  {c_dim}(truncated; pass -n/--limit or --all){c_rst}")
    if excl_n := int(res.get("excluded_count") or 0):
        lines.append(f"  {c_dim}({excl_n} excluded source(s); pass --all-sources){c_rst}")
    if unbuilt := res.get("unbuilt_notes"):
        lines.append(f"  {c_dim}unbuilt notes: {', '.join(printable(str(u)) for u in unbuilt)} (run: bf build){c_rst}")
    if res.get("index_stale"):
        lines.append(f"  {c_dim}(index stale; run bf build for fast BM25 FTS5 search){c_rst}")
    return "\n".join(lines) + "\n"


def format_events_text(res: dict[str, Any], *, color: bool = False) -> str:
    """Format a compact read-only aligned table for `bf events --format text`."""
    c_bold, c_hdr, _, _, _, c_cyn, c_dim, c_rst = ansi_codes(color)
    mode = str(res.get("mode") or "events")
    items = res.get("items") or []
    hdr_lbl = "Timers" if mode == "timers" else "Events"
    timers_n = int(res.get("pending_timers") or 0)
    extra = f"  pending_timers={timers_n}" if mode == "events" and timers_n else ""
    lines = [
        f"{hdr_lbl}: {c_bold}{printable(str(res.get('brain', '')))}{c_rst}  (showing {len(items)} of {int(res.get('total') or 0)}{extra})"
    ]
    if items:
        parsed = [
            (
                printable(str(it.get("deliver_at") or "")) if mode == "timers" else f"#{int(it.get('seq') or 0)}",
                printable(str(it.get("id") or "")) if mode == "timers" else printable(str(it.get("time") or "")),
                printable(str(it.get("kind") or "")),
                printable(str(it.get("source") or "")),
                printable(json.dumps(data, ensure_ascii=False, separators=(",", ":")))[:100]
                if (data := it.get("data"))
                else "",
            )
            for it in items
        ]
        c0_h, c1_h = ("DELIVER_AT", "ID") if mode == "timers" else ("SEQ", "TIME")
        w0 = max(len(c0_h), *(len(r[0]) for r in parsed))
        w1 = max(len(c1_h), *(len(r[1]) for r in parsed))
        w2 = max(4, *(len(r[2]) for r in parsed))
        w3 = max(6, *(len(r[3]) for r in parsed))
        lines.extend(["", f"  {c_hdr}{c0_h:<{w0}}  {c1_h:<{w1}}  {'KIND':<{w2}}  {'SOURCE':<{w3}}  DATA{c_rst}"])
        for c0, c1, kind, src, preview in parsed:
            row = f"  {c_dim}{c0:<{w0}}  {c1:<{w1}}{c_rst}  {c_cyn}{kind:<{w2}}{c_rst}  {c_bold}{src:<{w3}}{c_rst}"
            lines.append(f"{row}  {preview}".rstrip())
    if res.get("truncated"):
        lines.append(f"  {c_dim}(truncated; pass -n/--limit or --all){c_rst}")
    return "\n".join(lines) + "\n"


def _fmt_bytes(size: int) -> str:
    return f"{size:,} B" if size < 1024 else f"{size / 1024:.1f} KiB"


def _format_outline_text(res: Mapping[str, Any], ref: str, *, color: bool) -> str:
    c_bold, _, _, _, _, c_cyn, c_dim, c_rst = ansi_codes(color)
    title = printable(str(res.get("title") or ref))
    lines = [f"{c_bold}{title}{c_rst}  {c_cyn}{ref}{c_rst}"]
    meta_parts = [f"kind={printable(str(tk))}" for tk in (res.get("target_kind"),) if tk]
    meta_parts.extend(f"{key}={printable(str(val))}" for key in ("type", "status") if (val := res.get(key)))
    if dt_part := _date_meta_part(res):
        meta_parts.append(dt_part)
    meta_parts.append(f"lines={int(res.get('lines') or 0):,}")
    meta_parts.append(f"bytes={_fmt_bytes(int(res.get('bytes') or 0))}")
    if lc := int(res.get("links_count") or 0):
        meta_parts.append(f"links={lc:,}")
    if open_n := int(res.get("open_tasks") or 0):
        meta_parts.append(f"open_tasks={open_n:,}")
    lines.append(f"  {c_dim}{'  '.join(meta_parts)}{c_rst}")
    if isinstance(tags := res.get("tags"), list) and tags:
        lines.append(f"  {c_dim}tags={','.join(printable(str(t)) for t in tags)}{c_rst}")
    if desc := res.get("description"):
        lines.append(f"  {c_dim}{printable(str(desc))}{c_rst}")
    if isinstance(headings := res.get("headings"), list) and headings:
        lines.append("")
        for h in headings:
            if not isinstance(h, Mapping):
                continue
            lvl = max(1, int(h.get("level") or 1))
            indent = "  " * lvl
            hid = printable(str(h.get("id") or ""))
            htitle = printable(str(h.get("title") or ""))
            hlines = int(h.get("lines") or 0)
            hbytes = _fmt_bytes(int(h.get("bytes") or 0))
            lines.append(
                f"{indent}{c_dim}H{lvl}{c_rst}  {c_cyn}#{hid}{c_rst}  {htitle}  {c_dim}({hlines}L, {hbytes}){c_rst}"
            )
    return "\n".join(lines) + "\n"


def _format_section_text(res: Mapping[str, Any], ref: str, *, color: bool) -> str:
    c_bold, _, _, _, _, c_cyn, c_dim, c_rst = ansi_codes(color)
    anchor = printable(str(res.get("anchor") or ""))
    raw_h = res.get("heading")
    heading: Mapping[str, Any] = raw_h if isinstance(raw_h, Mapping) else {}
    h_title = printable(str(heading.get("title") or ""))
    head = f"{c_bold}{h_title}{c_rst}  {c_cyn}{ref}#{anchor}{c_rst}" if h_title else f"{c_cyn}{ref}#{anchor}{c_rst}"
    meta_parts: list[str] = []
    if st := res.get("status"):
        meta_parts.append(f"status={printable(str(st))}")
    if dt_part := _date_meta_part(res):
        meta_parts.append(dt_part)
    if isinstance(h_meta := heading.get("meta"), Mapping):
        meta_parts.extend(f"{printable(str(k))}={printable(str(v))}" for k, v in h_meta.items() if v)
    lines = [head]
    if meta_parts:
        lines.append(f"  {c_dim}{'  '.join(meta_parts)}{c_rst}")
    if body := strip_unsafe_text(str(res.get("text") or "")).rstrip():
        lines.extend(["", body])
    return "\n".join(lines) + "\n"


def format_read_text(res: Mapping[str, Any], *, color: bool = False) -> str:
    """Format a compact, calm human view for `bf read --format text`."""
    c_bold, _, _, _, _, c_cyn, c_dim, c_rst = ansi_codes(color)
    kind = str(res.get("kind") or "")
    ref = printable(str(res.get("ref") or ""))
    if kind == "outline":
        return _format_outline_text(res, ref, color=color)
    if kind == "section":
        return _format_section_text(res, ref, color=color)
    if kind == "file":
        body = strip_unsafe_text(str(res.get("text") or "")).rstrip()
        return f"{c_cyn}{ref}{c_rst}\n\n{body}\n" if body else f"{c_cyn}{ref}{c_rst}\n"
    raw_rec = res.get("record")
    rec: Mapping[str, Any] = raw_rec if isinstance(raw_rec, Mapping) else {}
    title = printable(str(rec.get("title") or ref))
    lines = [f"{c_bold}{title}{c_rst}  {c_cyn}{ref}{c_rst}"]
    meta_parts = [f"{key}={printable(str(val))}" for key in ("kind", "type", "status") if (val := rec.get(key))]
    if dt_part := _date_meta_part(rec):
        meta_parts.append(dt_part)
    if isinstance(tags := rec.get("tags"), list) and tags:
        meta_parts.append(f"tags={','.join(printable(str(t)) for t in tags)}")
    if kind == "memory":
        meta_parts.extend(_format_extra_fields(rec))
    if meta_parts:
        lines.append(f"  {c_dim}{'  '.join(meta_parts)}{c_rst}")
    if desc := rec.get("description"):
        lines.append(f"  {c_dim}{printable(str(desc))}{c_rst}")
    if url := rec.get("url"):
        lines.append(f"  {c_dim}url={printable(str(url))}{c_rst}")
    link_src = res.get("_fm_links") if kind == "note" else rec.get("links")
    if link_line := _format_links_line(link_src, c_dim, c_rst):
        lines.append(link_line)
    raw_body = res["_markdown"] if (kind == "note" and isinstance(res.get("_markdown"), str)) else rec.get("text")
    body = strip_unsafe_text(str(raw_body or "")).rstrip()
    if body:
        lines.extend(["", body])
    return "\n".join(lines) + "\n"


def format_read_batch_text(
    res: Mapping[str, Any],
    *,
    color: bool = False,
    cap_item: Callable[[str], str] | None = None,
) -> str:
    """Format a multi-target `bf read --format text` envelope with blank-line `---` dividers."""
    c_bold, _, _, _, c_err, _, c_dim, c_rst = ansi_codes(color)
    sep = f"\n\n{c_dim}---{c_rst}\n\n"
    chunks: list[str] = []
    for entry in res.get("results") or ():
        if not isinstance(entry, Mapping):
            continue
        if entry.get("ok"):
            rendered = format_read_text(entry, color=color)
            if cap_item is not None:
                rendered = cap_item(rendered)
            chunks.append(rendered.rstrip("\n"))
        else:
            target = printable(str(entry.get("target") or ""))
            err = printable(str(entry.get("error") or "not found"))
            chunks.append(f"{c_err}ERROR{c_rst}  {c_bold}{target}{c_rst}  {err}")
    return (sep.join(chunks) + "\n") if chunks else ""
