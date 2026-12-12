"""Calm human text formatters for `bf read --format text` (notes, sections, outlines, memories, files, and batches)."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from bf.models import printable, strip_unsafe_text
from bf.render_text import Palette, ansi_codes, fmt_bytes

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


def _dim_line(text: str, p: Palette) -> str:
    return f"  {p.dim}{text}{p.rst}"


def _format_links_line(links: object, p: Palette, *, cap: int = 8) -> str:
    if not isinstance(links, Sequence) or isinstance(links, str) or not links:
        return ""
    targets: list[str] = []
    for item in links:
        if isinstance(item, str) and item:
            targets.append(printable(item))
        elif isinstance(item, Mapping) and isinstance(to_v := item.get("to"), str) and to_v:
            targets.append(printable(to_v))
    if not targets:
        return ""
    extra = f" (+{len(targets) - cap} more)" if len(targets) > cap else ""
    return _dim_line(f"links={', '.join(targets[:cap])}{extra}", p)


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


def _format_outline_text(res: Mapping[str, Any], ref: str, *, color: bool) -> str:
    p = ansi_codes(color)
    title = printable(str(res.get("title") or ref))
    lines = [f"{p.bold}{title}{p.rst}  {p.cyn}{ref}{p.rst}"]
    meta_parts = [f"kind={printable(str(tk))}" for tk in (res.get("target_kind"),) if tk]
    meta_parts.extend(f"{key}={printable(str(val))}" for key in ("type", "status") if (val := res.get(key)))
    if dt_part := _date_meta_part(res):
        meta_parts.append(dt_part)
    total_lines = int(res.get("lines") or 0)
    meta_parts.extend((f"lines={total_lines:,}", f"bytes={fmt_bytes(int(res.get('bytes') or 0))}"))
    if lc := int(res.get("links_count") or 0):
        meta_parts.append(f"links={lc:,}")
    if open_n := int(res.get("open_tasks") or 0):
        meta_parts.append(f"open_tasks={open_n:,}")
    lines.append(_dim_line("  ".join(meta_parts), p))
    if isinstance(tags := res.get("tags"), list) and tags:
        lines.append(_dim_line(f"tags={','.join(printable(str(t)) for t in tags)}", p))
    if desc := res.get("description"):
        lines.append(_dim_line(printable(str(desc)), p))
    if isinstance(headings := res.get("headings"), list) and headings:
        h_lines: list[str] = []
        for idx, h in enumerate(headings):
            if not isinstance(h, Mapping):
                continue
            lvl = max(1, int(h.get("level") or 1))
            htitle, hlines = printable(str(h.get("title") or "")), int(h.get("lines") or 0)
            if idx == 0 and lvl == 1 and htitle == title and hlines == total_lines:
                continue
            hid, hbytes = printable(str(h.get("id") or "")), fmt_bytes(int(h.get("bytes") or 0))
            h_lines.append(
                f"{'  ' * lvl}{p.dim}H{lvl}{p.rst}  {p.cyn}#{hid}{p.rst}  {htitle}  {p.dim}({hlines}L, {hbytes}){p.rst}"
            )
        if h_lines:
            lines.extend(["", *h_lines])
    return "\n".join(lines) + "\n"


def _format_section_text(res: Mapping[str, Any], ref: str, *, color: bool) -> str:
    p = ansi_codes(color)
    anchor = printable(str(res.get("anchor") or ""))
    heading: Mapping[str, Any] = raw_h if isinstance(raw_h := res.get("heading"), Mapping) else {}
    h_title = printable(str(heading.get("title") or ""))
    head = f"{p.bold}{h_title}{p.rst}  {p.cyn}{ref}#{anchor}{p.rst}" if h_title else f"{p.cyn}{ref}#{anchor}{p.rst}"
    meta_parts: list[str] = []
    if st := res.get("status"):
        meta_parts.append(f"status={printable(str(st))}")
    if dt_part := _date_meta_part(res):
        meta_parts.append(dt_part)
    if isinstance(h_meta := heading.get("meta"), Mapping):
        meta_parts.extend(f"{printable(str(k))}={printable(str(v))}" for k, v in h_meta.items() if v)
    lines = [head]
    if meta_parts:
        lines.append(_dim_line("  ".join(meta_parts), p))
    if body := strip_unsafe_text(str(res.get("text") or "")).rstrip():
        lines.extend(["", body])
    return "\n".join(lines) + "\n"


def format_read_text(
    res: Mapping[str, Any],
    *,
    color: bool = False,
    markdown_body: str | None = None,
    fm_links: Sequence[str] | None = None,
) -> str:
    """Format a compact, calm human view for `bf read --format text`."""
    p = ansi_codes(color)
    kind, ref = str(res.get("kind") or ""), printable(str(res.get("ref") or ""))
    if kind == "outline":
        return _format_outline_text(res, ref, color=color)
    if kind == "section":
        return _format_section_text(res, ref, color=color)
    if kind == "file":
        body = strip_unsafe_text(str(res.get("text") or "")).rstrip()
        return f"{p.cyn}{ref}{p.rst}\n\n{body}\n" if body else f"{p.cyn}{ref}{p.rst}\n"
    rec: Mapping[str, Any] = raw_rec if isinstance(raw_rec := res.get("record"), Mapping) else {}
    title = printable(str(rec.get("title") or ref))
    lines = [f"{p.bold}{title}{p.rst}  {p.cyn}{ref}{p.rst}"]
    meta_parts = [f"{key}={printable(str(val))}" for key in ("kind", "type", "status") if (val := rec.get(key))]
    if dt_part := _date_meta_part(rec):
        meta_parts.append(dt_part)
    if isinstance(tags := rec.get("tags"), list) and tags:
        meta_parts.append(f"tags={','.join(printable(str(t)) for t in tags)}")
    if kind == "memory":
        meta_parts.extend(_format_extra_fields(rec))
    if meta_parts:
        lines.append(_dim_line("  ".join(meta_parts), p))
    if desc := rec.get("description"):
        lines.append(_dim_line(printable(str(desc)), p))
    if url := rec.get("url"):
        lines.append(_dim_line(f"url={printable(str(url))}", p))
    if link_line := _format_links_line(fm_links if kind == "note" else rec.get("links"), p):
        lines.append(link_line)
    raw_body = markdown_body if (kind == "note" and markdown_body is not None) else rec.get("text")
    if body := strip_unsafe_text(str(raw_body or "")).rstrip():
        lines.extend(["", body])
    return "\n".join(lines) + "\n"


def format_read_batch_text(
    res: Mapping[str, Any],
    *,
    color: bool = False,
    cap_item: Callable[[str], str] | None = None,
    note_extras: Mapping[str, tuple[str, Sequence[str]]] | None = None,
) -> str:
    """Format a multi-target `bf read --format text` envelope with blank-line `---` dividers."""
    p = ansi_codes(color)
    sep = f"\n\n{p.dim}---{p.rst}\n\n"
    chunks: list[str] = []
    for entry in res.get("results") or ():
        if not isinstance(entry, Mapping):
            continue
        if entry.get("ok"):
            md_body, fm_lks = (
                note_extras.get(str(entry.get("ref") or ""), (None, None))
                if note_extras is not None and entry.get("kind") == "note"
                else (None, None)
            )
            rendered = format_read_text(entry, color=color, markdown_body=md_body, fm_links=fm_lks)
            if cap_item is not None:
                rendered = cap_item(rendered)
            chunks.append(rendered.rstrip("\n"))
        else:
            target = printable(str(entry.get("target") or ""))
            err = printable(str(entry.get("error") or "not found"))
            chunks.append(f"{p.err}ERROR{p.rst}  {p.bold}{target}{p.rst}  {err}")
    return (sep.join(chunks) + "\n") if chunks else ""
