"""Calm human text formatters for `bf read --format text` (notes, sections, outlines, memories, files, and batches)."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from bf.models import derive_okf_trust, printable, strip_unsafe_text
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
        "superseded_by",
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
    gen = mapping.get("generated")
    if isinstance(gen, Mapping) and (gen_at := gen.get("at")):
        return f"generated={printable(str(gen_at))}"
    if isinstance(gen, str) and gen:
        return f"generated={printable(gen)}"
    if cr := mapping.get("created"):
        return f"created={printable(str(cr))}"
    return ""


def _append_subheadings(lines: list[str], subheadings: object, p: Palette) -> None:
    if not isinstance(subheadings, Sequence) or isinstance(subheadings, str) or not subheadings:
        return
    h_lines: list[str] = []
    for h in subheadings:
        if not isinstance(h, Mapping):
            continue
        lvl = max(1, int(h.get("level") or 1))
        hid = printable(str(h.get("id") or ""))
        htitle = printable(str(h.get("title") or ""))
        hlines = int(h.get("lines") or 0)
        hbytes = fmt_bytes(int(h.get("bytes") or 0))
        h_lines.append(
            f"{'  ' * max(0, lvl - 1)}{p.dim}H{lvl}{p.rst}  {p.cyn}#{hid}{p.rst}  {htitle}  {p.dim}({hlines}L, {hbytes}){p.rst}"
        )
    if h_lines:
        lines.extend(["", *h_lines])


def _format_meta_text(res: Mapping[str, Any], ref: str, *, color: bool) -> str:
    p = ansi_codes(color)
    meta: Mapping[str, Any] = raw_m if isinstance(raw_m := res.get("metadata"), Mapping) else {}
    title = printable(str(res.get("title") or ref))
    lines = [f"{p.bold}{title}{p.rst}  {p.cyn}{ref}{p.rst}"]
    parts = [f"kind={printable(str(tk))}" for tk in (res.get("target_kind"),) if tk]
    parts.extend(f"{k}={printable(str(v))}" for k in ("type", "status", "trust", "superseded_by") if (v := meta.get(k)))
    if dt := _date_meta_part(meta):
        parts.append(dt)
    parts.append(f"bytes={fmt_bytes(int(res.get('bytes') or 0))}")
    if lc := int(meta.get("frontmatter_links_count") or meta.get("links_count") or 0):
        parts.append(f"links={lc}")
    if sc := int(meta.get("sources_count") or 0):
        parts.append(f"sources={sc}")
    lines.append(_dim_line("  ".join(parts), p))
    if desc := meta.get("description"):
        lines.append(_dim_line(printable(str(desc)), p))
    if resource := meta.get("resource"):
        lines.append(_dim_line(f"resource={printable(str(resource))}", p))
    if isinstance(tags := meta.get("tags"), list) and tags:
        lines.append(_dim_line(f"tags={','.join(printable(str(t)) for t in tags)}", p))
    skip = frozenset(
        (
            "type",
            "status",
            "trust",
            "superseded_by",
            "updated",
            "created",
            "generated",
            "verified",
            "description",
            "resource",
            "tags",
            "frontmatter_links_count",
            "links_count",
            "sources_count",
        )
    )
    extra = [
        f"{printable(str(k))}={printable(str(v))[:80]}"
        for k, v in meta.items()
        if k not in skip and isinstance(v, (str, int, float, bool)) and v != ""
    ]
    if extra:
        lines.append(_dim_line("  ".join(extra[:8]), p))
    return "\n".join(lines) + "\n"


def _dim_line(text: str, p: Palette) -> str:
    return f"  {p.dim}{text}{p.rst}"


def _format_links_line(links: object, p: Palette, *, cap: int = 8, no_urls: bool = False) -> str:
    if not isinstance(links, Sequence) or isinstance(links, str) or not links:
        return ""
    targets: list[str] = []
    for item in links:
        raw_to = item if isinstance(item, str) else (item.get("to") if isinstance(item, Mapping) else "")
        if not isinstance(raw_to, str) or not raw_to:
            continue
        if no_urls and raw_to.lower().startswith(("https://", "http://", "mailto:")):
            continue
        targets.append(printable(raw_to))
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
    meta_parts.extend(
        f"{key}={printable(str(val))}" for key in ("type", "status", "trust", "superseded_by") if (val := res.get(key))
    )
    if dt_part := _date_meta_part(res):
        meta_parts.append(dt_part)
    total_lines = int(res.get("lines") or 0)
    meta_parts.extend((f"lines={total_lines:,}", f"bytes={fmt_bytes(int(res.get('bytes') or 0))}"))
    if lc := int(res.get("links_count") or 0):
        meta_parts.append(f"links={lc:,}")
    if open_n := int(res.get("open_tasks") or 0):
        meta_parts.append(f"open_tasks={open_n:,}")
    lines.append(_dim_line("  ".join(meta_parts), p))
    if resource := res.get("resource"):
        lines.append(_dim_line(f"resource={printable(str(resource))}", p))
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


def _append_match_body(lines: list[str], body: str, res: Mapping[str, Any], p: Palette) -> None:
    if body:
        lines.extend(["", body])
    elif match_q := res.get("match"):
        lines.append(_dim_line(f"(no blocks matched {printable(str(match_q))!r})", p))


def _format_links_text(res: Mapping[str, Any], ref: str, *, color: bool) -> str:
    p = ansi_codes(color)
    anchor = printable(str(res.get("anchor") or ""))
    ref_disp = f"{ref}#{anchor}" if anchor else ref
    title = printable(str(res.get("title") or ""))
    head = f"{p.bold}{title}{p.rst}  {p.cyn}{ref_disp}{p.rst}" if title else f"{p.cyn}{ref_disp}{p.rst}"
    lines = [head]
    links = res.get("links")
    if isinstance(links, Mapping) and links:
        lines.extend(f"  {p.cyn}[{printable(str(lid))}]{p.rst} {printable(str(tgt))}" for lid, tgt in links.items())
    else:
        lines.append(_dim_line("(no links matched)", p))
    if isinstance(missing := res.get("missing_ids"), list) and missing:
        miss_s = ", ".join(printable(str(i)) for i in missing)
        lines.append(_dim_line(f"(missing ids: {miss_s})", p))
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
    if tr := res.get("trust"):
        meta_parts.append(f"trust={printable(str(tr))}")
    if sup := res.get("superseded_by"):
        meta_parts.append(f"superseded_by={printable(str(sup))}")
    if dt_part := _date_meta_part(res):
        meta_parts.append(dt_part)
    if isinstance(h_meta := heading.get("meta"), Mapping):
        meta_parts.extend(f"{printable(str(k))}={printable(str(v))}" for k, v in h_meta.items() if v)
    if lc := int(res.get("links_count") or 0):
        meta_parts.append(f"links_count={lc}")
    if res.get("match") and (mc := int(res.get("match_count") or 0)) > 0:
        meta_parts.append(f"matches={mc}")
    lines = [head]
    if meta_parts:
        lines.append(_dim_line("  ".join(meta_parts), p))
    body = strip_unsafe_text(str(res.get("text") or "")).rstrip()
    _append_match_body(lines, body, res, p)
    _append_subheadings(lines, res.get("subheadings"), p)
    return "\n".join(lines) + "\n"


def _format_file_text(res: Mapping[str, Any], ref: str, *, color: bool) -> str:
    p = ansi_codes(color)
    lines = [f"{p.cyn}{ref}{p.rst}"]
    meta_parts: list[str] = []
    if lc := int(res.get("links_count") or 0):
        meta_parts.append(f"links_count={lc}")
    if res.get("match") and (mc := int(res.get("match_count") or 0)) > 0:
        meta_parts.append(f"matches={mc}")
    if meta_parts:
        lines.append(_dim_line("  ".join(meta_parts), p))
    body = strip_unsafe_text(str(res.get("text") or "")).rstrip()
    _append_match_body(lines, body, res, p)
    return "\n".join(lines) + "\n"


def _record_meta_parts(res: Mapping[str, Any], rec: Mapping[str, Any], kind: str) -> list[str]:
    meta_parts = [
        f"{key}={printable(str(val))}" for key in ("kind", "type", "status", "superseded_by") if (val := rec.get(key))
    ]
    if trust := derive_okf_trust(rec):
        meta_parts.append(f"trust={trust}")
    if dt_part := _date_meta_part(rec):
        meta_parts.append(dt_part)
    if isinstance(tags := rec.get("tags"), list) and tags:
        meta_parts.append(f"tags={','.join(printable(str(t)) for t in tags)}")
    if kind == "memory":
        meta_parts.extend(_format_extra_fields(rec))
    if lc := int(res.get("links_count") or 0):
        meta_parts.append(f"links_count={lc}")
    if res.get("match") and (mc := int(res.get("match_count") or 0)) > 0:
        meta_parts.append(f"matches={mc}")
    return meta_parts


def format_read_text(
    res: Mapping[str, Any],
    *,
    color: bool = False,
    markdown_body: str | None = None,
    fm_links: Sequence[str] | None = None,
    no_urls: bool = False,
    link_ids: bool = False,
) -> str:
    """Format a compact, calm human view for `bf read --format text`."""
    p = ansi_codes(color)
    kind, ref = str(res.get("kind") or ""), printable(str(res.get("ref") or ""))
    if kind == "meta":
        return _format_meta_text(res, ref, color=color)
    if kind == "outline":
        return _format_outline_text(res, ref, color=color)
    if isinstance(res.get("links"), Mapping):
        return _format_links_text(res, ref, color=color)
    if kind == "section":
        return _format_section_text(res, ref, color=color)
    if kind == "file":
        return _format_file_text(res, ref, color=color)
    hide_urls = no_urls or link_ids
    rec: Mapping[str, Any] = raw_rec if isinstance(raw_rec := res.get("record"), Mapping) else {}
    title = printable(str(rec.get("title") or ref))
    lines = [f"{p.bold}{title}{p.rst}  {p.cyn}{ref}{p.rst}"]
    if meta_parts := _record_meta_parts(res, rec, kind):
        lines.append(_dim_line("  ".join(meta_parts), p))
    if desc := rec.get("description"):
        lines.append(_dim_line(printable(str(desc)), p))
    if not hide_urls and (url := rec.get("url")):
        lines.append(_dim_line(f"url={printable(str(url))}", p))
    if resource := rec.get("resource"):
        lines.append(_dim_line(f"resource={printable(str(resource))}", p))
    if link_line := _format_links_line(fm_links if kind == "note" else rec.get("links"), p, no_urls=hide_urls):
        lines.append(link_line)
    raw_body = markdown_body if (kind == "note" and markdown_body is not None) else rec.get("text")
    body = strip_unsafe_text(str(raw_body or "")).rstrip()
    _append_match_body(lines, body, res, p)
    _append_subheadings(lines, res.get("subheadings"), p)
    return "\n".join(lines) + "\n"


def format_read_batch_text(
    res: Mapping[str, Any],
    *,
    color: bool = False,
    cap_item: Callable[[str], str] | None = None,
    note_extras: Mapping[str, tuple[str, Sequence[str]]] | None = None,
    no_urls: bool = False,
    link_ids: bool = False,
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
                if note_extras is not None
                and entry.get("kind") == "note"
                and not isinstance(entry.get("links"), Mapping)
                else (None, None)
            )
            rendered = format_read_text(
                entry, color=color, markdown_body=md_body, fm_links=fm_lks, no_urls=no_urls, link_ids=link_ids
            )
            if cap_item is not None:
                rendered = cap_item(rendered)
            chunks.append(rendered.rstrip("\n"))
        else:
            target = printable(str(entry.get("target") or ""))
            err = printable(str(entry.get("error") or "not found"))
            chunks.append(f"{p.err}ERROR{p.rst}  {p.bold}{target}{p.rst}  {err}")
    return (sep.join(chunks) + "\n") if chunks else ""
