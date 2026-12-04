"""Human text formatters for `bf check`, `bf review`, `bf query`, `bf read`, and `bf events`."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from bf.models import printable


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
    lines = [
        f"Review: {c_bold}{printable(str(res.get('brain', '')))}{c_rst}  [{badge}]",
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
            lines.append(f"  {c_cyn}{ref}{anc}{c_rst}  {c_bold}{title}{c_rst}")
            if snip and snip != title:
                lines.append(f"    {c_dim}{snip[:140]}{c_rst}")
    if res.get("truncated"):
        lines.append(f"  {c_dim}(truncated; pass -n/--limit or --all){c_rst}")
    if excl := res.get("excluded_sources"):
        lines.append(
            f"  {c_dim}(excluded by bf.yaml: {', '.join(printable(str(s)) for s in excl)}; pass --all-sources){c_rst}"
        )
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


def format_read_text(res: Mapping[str, Any], *, color: bool = False) -> str:
    """Format a compact, calm human view for `bf read --format text`."""
    c_bold, _, _, _, _, c_cyn, c_dim, c_rst = ansi_codes(color)
    kind = str(res.get("kind") or "")
    ref = printable(str(res.get("ref") or ""))
    if kind == "section":
        anchor = printable(str(res.get("anchor") or ""))
        raw_h = res.get("heading")
        heading: Mapping[str, Any] = raw_h if isinstance(raw_h, Mapping) else {}
        h_title = printable(str(heading.get("title") or ""))
        head = f"{c_bold}{h_title}{c_rst}  {c_cyn}{ref}#{anchor}{c_rst}" if h_title else f"{c_cyn}{ref}#{anchor}{c_rst}"
        body = str(res.get("text") or "").rstrip()
        return f"{head}\n\n{body}\n" if body else f"{head}\n"
    if kind == "file":
        body = str(res.get("text") or "").rstrip()
        return f"{c_cyn}{ref}{c_rst}\n\n{body}\n" if body else f"{c_cyn}{ref}{c_rst}\n"
    raw_rec = res.get("record")
    rec: Mapping[str, Any] = raw_rec if isinstance(raw_rec, Mapping) else {}
    title = printable(str(rec.get("title") or ref))
    lines = [f"{c_bold}{title}{c_rst}  {c_cyn}{ref}{c_rst}"]
    meta_parts = [f"{key}={printable(str(val))}" for key in ("kind", "type", "status") if (val := rec.get(key))]
    if ts := (rec.get("updated") or rec.get("created")):
        meta_parts.append(f"updated={printable(str(ts))}")
    if isinstance(tags := rec.get("tags"), list) and tags:
        meta_parts.append(f"tags={','.join(printable(str(t)) for t in tags)}")
    if meta_parts:
        lines.append(f"  {c_dim}{'  '.join(meta_parts)}{c_rst}")
    if url := rec.get("url"):
        lines.append(f"  {c_dim}url={printable(str(url))}{c_rst}")
    body = str(rec.get("text") or "").rstrip()
    if body:
        lines.extend(["", body])
    return "\n".join(lines) + "\n"
