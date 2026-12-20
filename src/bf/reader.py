"""Strictly read-only target resolution (`bf read`) for notes, `#anchor` sections, `source:id` records, aliases, and declared sibling notes."""

from __future__ import annotations

import posixpath
import re
import sys
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from typing import Any, Literal, overload

from bf import config, index, markdown, markdown_syntax, models, refs, render_read
from bf.models import MAX_NOTE, Error, InputError, as_input, clean, terminal
from bf.query import fold_ascii
from bf.reader_filter import (
    extract_link_map,
    extract_ref_defs,
    extract_used_link_ids,
    filter_matching_blocks,
    parse_link_spec,
    replace_markdown_urls_with_ids,
    strip_markdown_urls,
)
from bf.reader_io import ReadCtx as _ReadCtx
from bf.reader_io import find_by_alias, lookup_direct_record
from bf.render_text import cap_ansi_bytes as _cap_text_bytes
from bf.render_text import cap_raw_bytes as _cap_raw_bytes
from bf.storage import Store

_SCHEME_PREFIX_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
MAX_READ_TARGETS = 100
_COMPACT_NOTE_OMIT = frozenset(("headings", "links", "tasks", "sha256", "sources"))
_DROP_RECORD_KEYS = (
    "text",
    "links",
    "headings",
    "tasks",
    "sources",
    "attributes",
    "description",
    "aliases",
    "tags",
    "sha256",
)


def _binary_search_slice(cand: dict[str, Any], holder: dict[str, Any], key: str, max_bytes: int) -> bool:
    val = holder[key]
    lo, hi, best = 0, len(val), val[:0]
    while lo <= hi:
        holder[key] = val[: (mid := (lo + hi) // 2)]
        if len(terminal(cand)) <= max_bytes:
            best, lo = val[:mid], mid + 1
        else:
            hi = mid - 1
    holder[key] = best
    return len(terminal(cand)) <= max_bytes


def _binary_search_dict(cand: dict[str, Any], holder: dict[str, Any], key: str, max_bytes: int) -> bool:
    items = list(holder[key].items())
    lo, hi, best = 0, len(items), {}
    while lo <= hi:
        mid = (lo + hi) // 2
        holder[key] = dict(items[:mid])
        if len(terminal(cand)) <= max_bytes:
            best, lo = holder[key], mid + 1
        else:
            hi = mid - 1
    holder[key] = best
    return len(terminal(cand)) <= max_bytes


def _cap_json_bytes(out: dict[str, Any], max_bytes: int | None) -> dict[str, Any]:
    """Shrink heavy fields of a `bf read` JSON envelope to fit within `max_bytes` while preserving valid JSON."""
    if max_bytes is None or len(terminal(out)) <= max_bytes:
        return out
    cand = {**out, "truncated": True}
    is_rec = isinstance(rec := cand.get("record"), dict)
    target_map: dict[str, Any] = dict(rec) if is_rec else cand
    if is_rec:
        cand["record"] = target_map
    is_outline = cand.get("kind") == "outline"
    is_meta = cand.get("kind") == "meta"
    is_links = not is_rec and isinstance(target_map.get("links"), dict)
    if is_meta:
        if target_map.get("metadata") and _binary_search_dict(cand, target_map, "metadata", max_bytes):
            return cand
        drop_keys: tuple[str, ...] = ("title", "metadata")
    elif is_links:
        if target_map["links"] and _binary_search_dict(cand, target_map, "links", max_bytes):
            return cand
        drop_keys = ("missing_ids", "title", "anchor", "links")
    else:
        slice_key = "headings" if (not is_rec and is_outline) else "text"
        if (
            isinstance(target_map.get(slice_key), (str, list))
            and target_map[slice_key]
            and _binary_search_slice(cand, target_map, slice_key, max_bytes)
        ):
            return cand
        drop_keys = (
            ("subheadings", *_DROP_RECORD_KEYS)
            if is_rec
            else (
                ("aliases", "tags", "description", "headings")
                if is_outline
                else ("subheadings", "text", "heading", "anchor")
            )
        )
    for drop_k in drop_keys:
        if target_map.pop(drop_k, None) is not None and len(terminal(cand)) <= max_bytes:
            return cand
    if len(terminal(cand)) > max_bytes:
        raise InputError(f"--max-bytes {max_bytes} is too small for JSON envelope")
    return cand


def _outline_from_text(brain: str, ref: str, path: str, text: str, *, target_kind: str) -> dict[str, Any]:
    clean_body = models.strip_unsafe_text(text).strip()
    headings: list[dict[str, Any]] = []
    open_tasks = 0
    if clean_body:
        with suppress(Error):
            _, parsed_headings, _, tasks, _, _ = markdown_syntax.parse_body(ref, clean_body)
            if parsed_headings:
                headings = markdown.outline_headings_from_body(clean_body, parsed_headings)
            open_tasks = sum(1 for t in tasks if isinstance(t, dict) and not t.get("done"))
    return {
        "ok": True,
        "brain": brain,
        "kind": "outline",
        "target_kind": target_kind,
        "ref": ref,
        "path": path,
        "lines": len(clean_body.splitlines()) if clean_body else 0,
        "bytes": len(clean_body.encode("utf-8")),
        "headings": headings,
        "links_count": 0,
        "open_tasks": open_tasks,
    }


def _outline_note_file(
    cfg: config.Config,
    to: str,
    raw_bytes: bytes,
    text: str,
    *,
    is_note: bool,
    max_bytes: int | None,
    sibling_roots: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    if is_note:
        ol = markdown.compile_note_outline(to, raw_bytes, brain_name=cfg.name, sibling_roots=sibling_roots)
        out: dict[str, Any] = {"ok": True, "brain": cfg.name, "kind": "outline", "ref": to, "path": to, **ol}
    else:
        out = _outline_from_text(cfg.name, to, to, text, target_kind="file")
    return _cap_json_bytes(out, max_bytes)


def _meta_note_file(
    cfg: config.Config,
    to: str,
    raw_bytes: bytes,
    *,
    is_note: bool,
    max_bytes: int | None,
    sibling_roots: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    if is_note:
        meta = markdown.compile_note_meta(to, raw_bytes, brain_name=cfg.name, sibling_roots=sibling_roots)
        out: dict[str, Any] = {"ok": True, "brain": cfg.name, "kind": "meta", "ref": to, "path": to, **meta}
    else:
        out = {
            "ok": True,
            "brain": cfg.name,
            "kind": "meta",
            "target_kind": "file",
            "ref": to,
            "path": to,
            "bytes": len(raw_bytes),
            "metadata": {},
        }
    return _cap_json_bytes(out, max_bytes)


def _normalize_resolved_target(note_path: str, raw_target: str, *, brain_rel_prefix: str = "") -> str:
    if not raw_target or _SCHEME_PREFIX_RE.match(raw_target):
        return raw_target
    lhs, sep, frag = raw_target.partition("#")
    eff_note = f"{brain_rel_prefix}/{note_path}" if brain_rel_prefix else note_path
    if not lhs:
        base = eff_note
    elif lhs.startswith("/"):
        stripped = lhs.lstrip("/")
        base = f"{brain_rel_prefix}/{stripped}" if brain_rel_prefix else stripped
    else:
        base = posixpath.normpath(posixpath.join(posixpath.dirname(eff_note), lhs))
    return f"{base}#{frag}" if sep else base


@dataclass(frozen=True, slots=True)
class _ReadOpts:
    fmt: str = "json"
    max_bytes: int | None = None
    warn_raw_trunc: bool = False
    meta: bool = False
    outline: bool = False
    shallow: bool = False
    full: bool = False
    note_extras: dict[str, tuple[str, list[str]]] | None = None
    view: config.ViewSpec | None = None
    no_urls: bool = False
    link_ids: bool = False
    links: str | None = None
    links_spec: frozenset[int] | None = None
    match: str = ""
    context: int = 0
    brain_rel_prefix: str = ""


def _with_view(out: dict[str, Any], opts: _ReadOpts) -> dict[str, Any]:
    return {**out, "view": opts.view.name} if opts.view is not None else out


def _transform_body(
    body: str,
    opts: _ReadOpts,
    *,
    link_map: Mapping[str, str] | None = None,
    ref_defs: Mapping[str, str] | None = None,
) -> tuple[str, int | None, int | None]:
    links_cnt: int | None = None
    if opts.link_ids:
        lmap = extract_link_map(body) if link_map is None else link_map
        out = replace_markdown_urls_with_ids(body, lmap, ref_defs=ref_defs)
        links_cnt = len(lmap) if link_map is None else len(extract_used_link_ids(body, lmap, ref_defs=ref_defs))
    elif opts.no_urls:
        out = strip_markdown_urls(body)
    else:
        out = body
    if opts.match:
        matched, count = filter_matching_blocks(out, opts.match, context=opts.context)
        return matched, count, links_cnt
    return out, None, links_cnt


def _emit_no_match_raw(opts: _ReadOpts) -> str:
    if opts.warn_raw_trunc:
        sys.stderr.write(f"bf: no blocks matched {models.printable(opts.match)!r}\n")
    return ""


def _with_filter_meta(
    env: dict[str, Any], opts: _ReadOpts, match_cnt: int | None, links_cnt: int | None
) -> dict[str, Any]:
    if opts.match and match_cnt is not None:
        env["match"] = opts.match
        env["match_count"] = match_cnt
    if opts.link_ids and links_cnt is not None:
        env["links_count"] = links_cnt
    return env


def _compact_note(comp: dict[str, Any], *, full: bool) -> dict[str, Any]:
    return comp if full else {k: v for k, v in comp.items() if k not in _COMPACT_NOTE_OMIT}


def _compile_note_envelope(
    cfg: config.Config,
    to: str,
    raw_bytes: bytes,
    opts: _ReadOpts,
    *,
    sibling_roots: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    match_cnt: int | None = None
    links_cnt: int | None = None
    subheadings: list[dict[str, Any]] | None = None
    if opts.shallow:
        comp, md_body, fm_links, subheadings = markdown.compile_note_shallow(
            to, raw_bytes, brain_name=cfg.name, sibling_roots=sibling_roots
        )
        md_out, match_cnt, links_cnt = _transform_body(md_body, opts)
        if opts.note_extras is not None:
            opts.note_extras[to] = (md_out, fm_links)
        rec = {**_compact_note(comp, full=opts.full), "text": md_out}
    elif opts.note_extras is not None:
        comp, md_body, fm_links = markdown.compile_note_text_view(
            to, raw_bytes, brain_name=cfg.name, sibling_roots=sibling_roots
        )
        md_out, match_cnt, links_cnt = _transform_body(md_body, opts)
        opts.note_extras[to] = (md_out, fm_links)
        rec = _compact_note(comp, full=opts.full)
    elif opts.match or opts.link_ids:
        comp, md_body, _ = markdown.compile_note_text_view(
            to, raw_bytes, brain_name=cfg.name, sibling_roots=sibling_roots
        )
        md_out, match_cnt, links_cnt = _transform_body(md_body, opts)
        rec = {**_compact_note(comp, full=opts.full), "text": md_out}
    else:
        comp = markdown.compile_note(to, raw_bytes, brain_name=cfg.name, sibling_roots=sibling_roots)
        rec = _compact_note(comp, full=opts.full)
        if opts.no_urls and isinstance(rec.get("text"), str):
            rec = {**rec, "text": strip_markdown_urls(rec["text"])}
    extra: dict[str, Any] = {}
    if opts.shallow:
        extra["shallow"] = True
        extra["subheadings"] = subheadings or []
    out = _with_view(
        {"ok": True, "brain": cfg.name, "kind": "note", "ref": to, "path": to, "record": rec, **extra},
        opts,
    )
    return _cap_json_bytes(_with_filter_meta(out, opts, match_cnt, links_cnt), opts.max_bytes)


def _read_raw_note_file(to: str, raw_bytes: bytes, text: str, *, is_note: bool, opts: _ReadOpts) -> str:
    if opts.match:
        body = markdown_syntax.split_frontmatter(to, raw_bytes, parse_yaml=False)[1] if is_note else text
        filtered, match_cnt, _ = _transform_body(models.strip_unsafe_text(body), opts)
        if match_cnt == 0:
            return _emit_no_match_raw(opts)
        return _cap_raw_bytes(f"{filtered}\n", opts.max_bytes, warn=opts.warn_raw_trunc)
    if opts.no_urls or opts.link_ids:
        norm = text.replace("\r\n", "\n").replace("\r", "\n")
        if is_note:
            raw_body = markdown_syntax.split_frontmatter(to, raw_bytes, parse_yaml=False)[1]
            fm_prefix = norm[: len(norm) - len(raw_body)]
            transformed, _, _ = _transform_body(models.strip_unsafe_text(raw_body), opts)
            cleaned = models.strip_unsafe_text(fm_prefix) + transformed
        else:
            cleaned, _, _ = _transform_body(models.strip_unsafe_text(norm), opts)
        return _cap_raw_bytes(cleaned, opts.max_bytes, warn=opts.warn_raw_trunc)
    return _cap_raw_bytes(models.strip_unsafe_text(text), opts.max_bytes, warn=opts.warn_raw_trunc)


def _extract_link_scope(
    cfg: config.Config,
    to: str,
    raw_bytes: bytes,
    *,
    is_note: bool,
    anchor: str,
    sibling_roots: Mapping[str, str] | None = None,
) -> tuple[str, str, str, str]:
    if not is_note:
        if anchor:
            raise Error(f"{to}: missing anchor #{anchor}")
        full_body = models.strip_unsafe_text(raw_bytes.decode("utf-8").removeprefix("\ufeff"))
        return "file", "", full_body, full_body
    if anchor:
        sec = markdown.compile_note_section(to, raw_bytes, anchor, brain_name=cfg.name, sibling_roots=sibling_roots)
        heading = sec.get("heading")
        title = str(heading.get("title") or "") if isinstance(heading, Mapping) else ""
        full_body = models.strip_unsafe_text(markdown_syntax.split_frontmatter(to, raw_bytes, parse_yaml=False)[1])
        return "section", title, full_body, str(sec["text"])
    comp, full_body, _ = markdown.compile_note_text_view(
        to, raw_bytes, brain_name=cfg.name, sibling_roots=sibling_roots
    )
    return "note", str(comp.get("title") or ""), full_body, full_body


def _resolve_note_links(
    cfg: config.Config,
    to: str,
    raw_bytes: bytes,
    *,
    is_note: bool,
    anchor: str,
    opts: _ReadOpts,
    sibling_roots: Mapping[str, str] | None = None,
) -> dict[str, Any] | str:
    kind, title, full_body, scope_body = _extract_link_scope(
        cfg, to, raw_bytes, is_note=is_note, anchor=anchor, sibling_roots=sibling_roots
    )
    full_ref_defs = extract_ref_defs(full_body)
    full_link_map = extract_link_map(full_body)
    missing_ids: list[int] = []
    if opts.links_spec is None:
        raw_resolved = (
            extract_used_link_ids(scope_body, full_link_map, ref_defs=full_ref_defs) if anchor else full_link_map
        )
    else:
        raw_resolved = {}
        for req_id in sorted(opts.links_spec):
            key = str(req_id)
            if key in full_link_map:
                raw_resolved[key] = full_link_map[key]
            else:
                missing_ids.append(req_id)
    resolved = {
        lid: _normalize_resolved_target(to, tgt, brain_rel_prefix=opts.brain_rel_prefix)
        for lid, tgt in raw_resolved.items()
    }

    if opts.fmt == "raw":
        if missing_ids and opts.warn_raw_trunc:
            sys.stderr.write(f"bf: missing link ids: {', '.join(str(i) for i in missing_ids)}\n")
        if not resolved:
            return ""
        raw_out = "\n".join(f"[{lid}] {models.printable(tgt)}" for lid, tgt in resolved.items()) + "\n"
        return _cap_raw_bytes(raw_out, opts.max_bytes, warn=opts.warn_raw_trunc)

    env: dict[str, Any] = {
        "ok": True,
        "brain": cfg.name,
        "kind": kind,
        "ref": to,
        "path": to,
        **({"anchor": anchor} if anchor else {}),
        **({"title": title} if title else {}),
        "links": resolved,
        **({"missing_ids": missing_ids} if missing_ids else {}),
    }
    return _cap_json_bytes(_with_view(env, opts), opts.max_bytes)


def _resolve_note_path(store: Store, to: str, view: config.ViewSpec | None) -> str:
    if view is not None:
        cands = [c for c in refs.note_candidates(to) if view.allows_note(c)]
        if not cands:
            raise InputError(f"{to}: target is outside view {view.name!r}")
        if (found := next((c for c in cands if store.exists(c)), "")) == "":
            raise Error(f"note {to} not found")
        return found
    if store.exists(to):
        return to
    if (found := next((c for c in refs.note_candidates(to) if store.exists(c)), "")) == "":
        raise Error(f"note {to} not found")
    return found


def _read_note_section(
    cfg: config.Config,
    to: str,
    raw_bytes: bytes,
    *,
    is_note: bool,
    anchor: str,
    opts: _ReadOpts,
    sib_roots: Mapping[str, str],
) -> dict[str, Any] | str:
    if not is_note:
        raise Error(f"{to}: missing anchor #{anchor}")
    sec = markdown.compile_note_section(
        to, raw_bytes, anchor, brain_name=cfg.name, sibling_roots=sib_roots, shallow=opts.shallow
    )
    full_lmap: dict[str, str] | None = None
    full_rdefs: dict[str, str] | None = None
    if opts.link_ids:
        full_body = models.strip_unsafe_text(markdown_syntax.split_frontmatter(to, raw_bytes, parse_yaml=False)[1])
        full_rdefs = extract_ref_defs(full_body)
        full_lmap = extract_link_map(full_body)
    sec_text, match_cnt, links_cnt = _transform_body(str(sec["text"]), opts, link_map=full_lmap, ref_defs=full_rdefs)
    if opts.fmt == "raw":
        if opts.match and match_cnt == 0:
            return _emit_no_match_raw(opts)
        return _cap_raw_bytes(sec_text, opts.max_bytes, warn=opts.warn_raw_trunc)
    sec_env = _with_view(
        {"ok": True, "brain": cfg.name, "kind": "section", "ref": to, "path": to, **sec, "text": sec_text}, opts
    )
    return _cap_json_bytes(_with_filter_meta(sec_env, opts, match_cnt, links_cnt), opts.max_bytes)


def _read_raw_or_plain_file(
    cfg: config.Config,
    to: str,
    raw_bytes: bytes,
    *,
    is_note: bool,
    opts: _ReadOpts,
    sib_roots: Mapping[str, str],
) -> dict[str, Any] | str:
    if opts.shallow and is_note:
        _, sh_body, _, _ = markdown.compile_note_shallow(to, raw_bytes, brain_name=cfg.name, sibling_roots=sib_roots)
        sh_text, match_cnt, _ = _transform_body(sh_body, opts)
        if opts.match and match_cnt == 0:
            return _emit_no_match_raw(opts)
        return _cap_raw_bytes(sh_text, opts.max_bytes, warn=opts.warn_raw_trunc)
    raw_text = raw_bytes.decode("utf-8").removeprefix("\ufeff")
    if opts.fmt == "raw":
        return _read_raw_note_file(to, raw_bytes, raw_text, is_note=is_note, opts=opts)
    file_text, match_cnt, links_cnt = _transform_body(models.strip_unsafe_text(raw_text), opts)
    file_env = _with_view(
        {"ok": True, "brain": cfg.name, "kind": "file", "ref": to, "path": to, "text": file_text}, opts
    )
    return _cap_json_bytes(_with_filter_meta(file_env, opts, match_cnt, links_cnt), opts.max_bytes)


def _read_note_file(store: Store, cfg: config.Config, to: str, *, anchor: str, opts: _ReadOpts) -> dict[str, Any] | str:
    to = _resolve_note_path(store, to, opts.view)
    raw_bytes = store.read(to, MAX_NOTE)
    is_note = markdown.is_authored_note(store, to)
    sib_roots = config.sibling_rel_roots(store.root, cfg.brains)
    if opts.links is not None:
        return _resolve_note_links(
            cfg, to, raw_bytes, is_note=is_note, anchor=anchor, opts=opts, sibling_roots=sib_roots
        )
    if opts.meta:
        env_m = _meta_note_file(cfg, to, raw_bytes, is_note=is_note, max_bytes=opts.max_bytes, sibling_roots=sib_roots)
        return _with_view(env_m, opts)
    if opts.outline:
        text = "" if is_note else raw_bytes.decode("utf-8").removeprefix("\ufeff")
        env = _outline_note_file(cfg, to, raw_bytes, text, is_note=is_note, max_bytes=None, sibling_roots=sib_roots)
        return _cap_json_bytes(_with_view(env, opts), opts.max_bytes)
    if opts.shallow and not is_note:
        raise InputError("--shallow is only supported for Markdown notes")
    if anchor:
        return _read_note_section(cfg, to, raw_bytes, is_note=is_note, anchor=anchor, opts=opts, sib_roots=sib_roots)
    if opts.fmt == "raw" or not is_note:
        return _read_raw_or_plain_file(cfg, to, raw_bytes, is_note=is_note, opts=opts, sib_roots=sib_roots)
    return _compile_note_envelope(cfg, to, raw_bytes, opts, sibling_roots=sib_roots)


def _validate_match_opt(match: str | None) -> str:
    if match is None:
        return ""
    if not (stripped := match.strip()):
        raise InputError("--match must be nonempty")
    cleaned = as_input(clean, stripped, "--match")
    if not index.parse_query_clauses(cleaned, fold=fold_ascii):
        raise InputError("--match must contain at least one search term")
    return cleaned


def _validate_links_opt(links: str | None) -> frozenset[int] | None:
    if links is None:
        return None
    cleaned = as_input(clean, links.strip(), "--links")
    try:
        parsed = parse_link_spec(cleaned)
    except ValueError as err:
        raise InputError(str(err)) from err
    return frozenset(parsed) if parsed is not None else None


def _validate_read_flag_combos(
    *,
    fmt: str,
    meta: bool,
    outline: bool,
    shallow: bool,
    full: bool,
    no_urls: bool,
    link_ids: bool,
    links: str | None,
    match: str | None,
    context: int = 0,
) -> None:
    has_links = links is not None
    has_match = match is not None
    modes = [name for on, name in ((meta, "--meta"), (outline, "--outline"), (has_links, "--links")) if on]
    if len(modes) > 1:
        raise InputError(f"{modes[0]} cannot be combined with {modes[1]}")
    if meta or outline:
        flag = "--meta" if meta else "--outline"
        for bad, other in (
            (fmt == "raw", "--format raw"),
            (full, "--full"),
            (shallow, "--shallow"),
            (no_urls, "--no-urls"),
            (link_ids, "--link-ids"),
            (has_match, "--match"),
            (context > 0, "--context"),
        ):
            if bad:
                raise InputError(f"{other} cannot be combined with {flag}")
        return
    if has_links:
        for bad, other in (
            (full, "--full"),
            (shallow, "--shallow"),
            (no_urls, "--no-urls"),
            (link_ids, "--link-ids"),
            (has_match, "--match"),
            (context > 0, "--context"),
        ):
            if bad:
                raise InputError(f"--links cannot be combined with {other}")
        return
    if link_ids and no_urls:
        raise InputError("--link-ids cannot be combined with --no-urls")
    if shallow and full:
        raise InputError("--shallow cannot be combined with --full")
    if full and fmt != "json":
        raise InputError("--full applies only to --format json")
    if context > 0 and not has_match:
        raise InputError("--context requires --match")


def validate_read_args(
    raw_target: str,
    *,
    fmt: str = "json",
    max_bytes: int | None = None,
    meta: bool = False,
    outline: bool = False,
    shallow: bool = False,
    full: bool = False,
    no_urls: bool = False,
    link_ids: bool = False,
    links: str | None = None,
    match: str | None = None,
    context: int = 0,
) -> str:
    """Validate brain-independent `bf read` arguments and return the stripped, control-free target."""
    if fmt not in {"json", "raw", "text"}:
        raise InputError("format must be 'json', 'raw', or 'text'")
    if type(context) is not int or not (0 <= context <= 20):
        raise InputError("--context must be between 0 and 20")
    _validate_read_flag_combos(
        fmt=fmt,
        meta=meta,
        outline=outline,
        shallow=shallow,
        full=full,
        no_urls=no_urls,
        link_ids=link_ids,
        links=links,
        match=match,
        context=context,
    )
    if max_bytes is not None and (type(max_bytes) is not int or max_bytes < 1):
        raise InputError("--max-bytes must be at least 1")
    _validate_match_opt(match)
    _validate_links_opt(links)
    if not (target := raw_target.strip()):
        raise InputError("target is required; use bf status for brain overview")
    target = as_input(clean, target, "target")
    if target.startswith("#"):
        raise InputError("target cannot be a bare #anchor fragment; include a note path or alias")
    return target


def validate_read_many_args(
    raw_targets: Sequence[str],
    *,
    fmt: str = "json",
    max_bytes: int | None = None,
    meta: bool = False,
    outline: bool = False,
    shallow: bool = False,
    full: bool = False,
    no_urls: bool = False,
    link_ids: bool = False,
    links: str | None = None,
    match: str | None = None,
    context: int = 0,
) -> list[str]:
    """Validate brain-independent multi-target `bf read` arguments and return deduplicated targets in order."""
    if not raw_targets:
        raise InputError("target is required; use bf status for brain overview")
    if len(raw_targets) > MAX_READ_TARGETS:
        raise InputError(f"too many targets ({len(raw_targets)}); maximum is {MAX_READ_TARGETS}")
    if len(raw_targets) > 1 and fmt == "raw":
        raise InputError("--format raw supports only a single target; use --format json or --format text")
    cleaned = [
        validate_read_args(
            raw,
            fmt=fmt,
            max_bytes=max_bytes,
            meta=meta,
            outline=outline,
            shallow=shallow,
            full=full,
            no_urls=no_urls,
            link_ids=link_ids,
            links=links,
            match=match,
            context=context,
        )
        for raw in raw_targets
    ]
    return list(dict.fromkeys(cleaned))


def _record_meta_envelope(
    cfg: config.Config, hp: str, hr: dict[str, Any], rk: str, rr: str, opts: _ReadOpts
) -> dict[str, Any]:
    omit = {"text", "links", "headings", "tasks", "sources"}
    meta_map = {k: v for k, v in hr.items() if k not in omit and v not in ("", {}, [], None)}
    if trust := models.derive_okf_trust(hr):
        meta_map["trust"] = trust
    if isinstance(hr.get("links"), list) and hr["links"]:
        meta_map["links_count"] = len(hr["links"])
    if isinstance(hr.get("sources"), list) and hr["sources"]:
        meta_map["sources_count"] = len(hr["sources"])
    raw_txt = str(hr.get("text") or "")
    env = _with_view(
        {
            "ok": True,
            "brain": cfg.name,
            "kind": "meta",
            "target_kind": rk,
            "ref": rr,
            "path": hp,
            "title": str(hr.get("title") or rr),
            "bytes": len(raw_txt.encode("utf-8")),
            "metadata": meta_map,
        },
        opts,
    )
    return _cap_json_bytes(env, opts.max_bytes)


def _format_record_output(
    store: Store,
    cfg: config.Config,
    hp: str,
    hr: dict[str, Any],
    default_ref: str,
    *,
    anchor: str,
    opts: _ReadOpts,
) -> dict[str, Any] | str:
    rk, rr = str(hr.get("kind", "memory")), str(hr.get("ref", default_ref))
    if rk == "note" and refs.is_allowed_note_path(rr) and store.exists(rr):
        return _read_note_file(store, cfg, rr, anchor=anchor, opts=opts)
    if anchor:
        raise InputError("JSON records do not support #fragments")
    if opts.links is not None:
        raise InputError("--links is only supported for Markdown notes and files, not JSON memory records")
    if opts.shallow:
        raise InputError("--shallow is only supported for Markdown notes")
    if opts.meta:
        return _record_meta_envelope(cfg, hp, hr, rk, rr, opts)
    if opts.outline:
        base = _outline_from_text(cfg.name, rr, hp, str(hr.get("text") or ""), target_kind=rk)
        env = _with_view(
            {
                **base,
                "title": str(hr.get("title") or rr),
                **{k: hr[k] for k in markdown.OUTLINE_META_KEYS if hr.get(k)},
                "links_count": len(hr.get("links") or ()),
            },
            opts,
        )
        return _cap_json_bytes(env, opts.max_bytes)
    if opts.fmt == "raw":
        raw_txt, match_cnt, _ = _transform_body(models.strip_unsafe_text(str(hr.get("text") or "")), opts)
        if opts.match and match_cnt == 0:
            return _emit_no_match_raw(opts)
        return _cap_raw_bytes(raw_txt, opts.max_bytes, warn=opts.warn_raw_trunc)
    rec_out = hr
    match_cnt: int | None = None
    links_cnt: int | None = None
    if opts.no_urls or opts.link_ids or opts.match:
        rec_txt, match_cnt, links_cnt = _transform_body(models.strip_unsafe_text(str(hr.get("text") or "")), opts)
        rec_out = {**hr, "text": rec_txt}
    rec_env = _with_view({"ok": True, "brain": cfg.name, "kind": rk, "ref": rr, "path": hp, "record": rec_out}, opts)
    return _cap_json_bytes(_with_filter_meta(rec_env, opts, match_cnt, links_cnt), opts.max_bytes)


def _read_cross_brain(
    store: Store, cfg: config.Config, to: str, anchor: str, *, opts: _ReadOpts
) -> dict[str, Any] | str:
    if opts.view is not None:
        raise InputError(f"cross-brain reads are not permitted under view {opts.view.name!r}")
    host, _, rest = to.partition("/")
    if not refs.is_cross_brain_note_path(rest):
        raise InputError(
            f"{to}: cross-brain reads target sibling note directories only (concepts/, projects/, actions/)"
        )
    sib = config.resolve_brain(store, cfg, host)
    sib_cfg = config.load(sib)
    sib_roots = config.sibling_rel_roots(store.root, cfg.brains)
    sib_opts = _ReadOpts(
        fmt=opts.fmt,
        max_bytes=opts.max_bytes,
        warn_raw_trunc=opts.warn_raw_trunc,
        meta=opts.meta,
        outline=opts.outline,
        shallow=opts.shallow,
        full=opts.full,
        note_extras=opts.note_extras,
        no_urls=opts.no_urls,
        link_ids=opts.link_ids,
        links=opts.links,
        links_spec=opts.links_spec,
        match=opts.match,
        context=opts.context,
        brain_rel_prefix=sib_roots.get(host, ""),
    )
    resolved = _resolve_note_path(sib, rest, None)
    if not refs.is_cross_brain_note_path(resolved):
        raise InputError(
            f"{to}: cross-brain reads target sibling note directories only (concepts/, projects/, actions/)"
        )
    return _read_note_file(sib, sib_cfg, resolved, anchor=anchor, opts=sib_opts)


def _read_record_target(
    store: Store, cfg: config.Config, ctx: _ReadCtx, to: str, anchor: str, *, opts: _ReadOpts
) -> dict[str, Any] | str:
    parsed_r = refs.parse_record_ref(to)
    src_allowed = opts.view is None or (parsed_r is not None and opts.view.allows_source(parsed_r[0]))
    if not anchor and src_allowed and (found := lookup_direct_record(store, to, _ctx=ctx)) is not None:
        return _format_record_output(store, cfg, found[0], found[1], to, anchor="", opts=opts)
    if (alias_hit := find_by_alias(store, to, _ctx=ctx)) is not None:
        return _format_record_output(store, cfg, alias_hit[0], alias_hit[1], to, anchor=anchor, opts=opts)
    if opts.view is not None and not src_allowed:
        raise InputError(f"{to}: target is outside view {opts.view.name!r}")
    if anchor:
        raise InputError("JSON records do not support #fragments")
    raise Error(f"record {to} not found")


def _try_read_bare_alias(
    store: Store, cfg: config.Config, ctx: _ReadCtx, target: str, opts: _ReadOpts
) -> dict[str, Any] | str | None:
    al_head, has_al_hash, al_anchor = target.partition("#")
    if not (
        al_head and "/" not in al_head and ":" not in al_head and "?" not in al_head and not al_head.endswith(".md")
    ):
        return None
    if has_al_hash and not al_anchor:
        raise InputError("invalid empty #anchor fragment")
    if opts.outline and al_anchor:
        raise InputError("--outline does not support #anchor fragments")
    if opts.meta and al_anchor:
        raise InputError("--meta does not support #anchor fragments")
    if alias_hit := find_by_alias(store, al_head, _ctx=ctx):
        return _format_record_output(store, cfg, alias_hit[0], alias_hit[1], al_head, anchor=al_anchor, opts=opts)
    raise Error(f"target {target} not found")


def _read_one(store: Store, cfg: config.Config, ctx: _ReadCtx, target: str, opts: _ReadOpts) -> dict[str, Any] | str:
    # Resolve bare alias (with optional #anchor) before path/URI parsing.
    if (alias_out := _try_read_bare_alias(store, cfg, ctx, target, opts)) is not None:
        return alias_out

    sib_roots = config.sibling_rel_roots(store.root, cfg.brains)
    parsed = as_input(refs.parse_link, "target", target, cfg.name, relative_base=False, sibling_roots=sib_roots)
    kind, to, anchor = str(parsed["kind"]), str(parsed["to"]), str(parsed["anchor"])
    if opts.outline and anchor:
        raise InputError("--outline does not support #anchor fragments")
    if opts.meta and anchor:
        raise InputError("--meta does not support #anchor fragments")
    if kind == "brain":
        return _read_cross_brain(store, cfg, to, anchor, opts=opts)
    if kind == "url":
        if (hit := find_by_alias(store, to, _ctx=ctx)) is None:
            raise InputError("external URLs are not read offline; pass a note path, source:id, alias, or sibling path")
        return _format_record_output(store, cfg, hit[0], hit[1], to, anchor=anchor, opts=opts)
    if kind == "record":
        return _read_record_target(store, cfg, ctx, to, anchor, opts=opts)
    if not refs.is_allowed_note_path(to):
        raise InputError(f"{to}: only note directories (concepts, projects, actions) are readable via bf read")
    return _read_note_file(store, cfg, to, anchor=anchor, opts=opts)


@overload
def read_target(
    store: Store,
    raw_target: str,
    *,
    fmt: Literal["raw", "text"],
    max_bytes: int | None = None,
    warn_raw_trunc: bool = False,
    color: bool = False,
    meta: bool = False,
    outline: bool = False,
    shallow: bool = False,
    full: bool = False,
    view: str = "",
    no_urls: bool = False,
    link_ids: bool = False,
    links: str | None = None,
    match: str | None = None,
    context: int = 0,
) -> str: ...
@overload
def read_target(
    store: Store,
    raw_target: str,
    *,
    fmt: Literal["json"] = "json",
    max_bytes: int | None = None,
    warn_raw_trunc: bool = False,
    color: bool = False,
    meta: bool = False,
    outline: bool = False,
    shallow: bool = False,
    full: bool = False,
    view: str = "",
    no_urls: bool = False,
    link_ids: bool = False,
    links: str | None = None,
    match: str | None = None,
    context: int = 0,
) -> dict[str, Any]: ...
@overload
def read_target(
    store: Store,
    raw_target: str,
    *,
    fmt: str = "json",
    max_bytes: int | None = None,
    warn_raw_trunc: bool = False,
    color: bool = False,
    meta: bool = False,
    outline: bool = False,
    shallow: bool = False,
    full: bool = False,
    view: str = "",
    no_urls: bool = False,
    link_ids: bool = False,
    links: str | None = None,
    match: str | None = None,
    context: int = 0,
) -> dict[str, Any] | str: ...
def read_target(
    store: Store,
    raw_target: str,
    *,
    fmt: str = "json",
    max_bytes: int | None = None,
    warn_raw_trunc: bool = False,
    color: bool = False,
    meta: bool = False,
    outline: bool = False,
    shallow: bool = False,
    full: bool = False,
    view: str = "",
    no_urls: bool = False,
    link_ids: bool = False,
    links: str | None = None,
    match: str | None = None,
    context: int = 0,
) -> dict[str, Any] | str:
    """Strictly read-only allowlisted resolver for notes, `#anchor` sections, `source:id` records, aliases, or declared sibling notes."""
    target = validate_read_args(
        raw_target,
        fmt=fmt,
        max_bytes=max_bytes,
        meta=meta,
        outline=outline,
        shallow=shallow,
        full=full,
        no_urls=no_urls,
        link_ids=link_ids,
        links=links,
        match=match,
        context=context,
    )
    clean_match = _validate_match_opt(match)
    links_spec = _validate_links_opt(links)
    cfg = config.load(store)
    active_view = config.resolve_view(cfg, view)
    with _ReadCtx(brain_name=cfg.name, view=active_view) as ctx:
        if fmt == "text":
            extras: dict[str, tuple[str, list[str]]] = {}
            opts_t = _ReadOpts(
                fmt="json",
                max_bytes=None,
                warn_raw_trunc=False,
                meta=meta,
                outline=outline,
                shallow=shallow,
                note_extras=extras,
                view=active_view,
                no_urls=no_urls,
                link_ids=link_ids,
                links=links,
                links_spec=links_spec,
                match=clean_match,
                context=context,
            )
            res_doc = _read_one(store, cfg, ctx, target, opts_t)
            if not isinstance(res_doc, dict):
                raise Error("unexpected non-dict read envelope")
            md_body, fm_lks = extras.get(str(res_doc.get("ref") or ""), (None, None))
            rendered = render_read.format_read_text(
                res_doc, color=color, markdown_body=md_body, fm_links=fm_lks, no_urls=no_urls, link_ids=link_ids
            )
            return _cap_text_bytes(rendered, max_bytes, color=color, warn=warn_raw_trunc)
        opts = _ReadOpts(
            fmt=fmt,
            max_bytes=max_bytes,
            warn_raw_trunc=warn_raw_trunc,
            meta=meta,
            outline=outline,
            shallow=shallow,
            full=full,
            view=active_view,
            no_urls=no_urls,
            link_ids=link_ids,
            links=links,
            links_spec=links_spec,
            match=clean_match,
            context=context,
        )
        return _read_one(store, cfg, ctx, target, opts)


def _read_targets_with_extras(
    store: Store,
    raw_targets: Sequence[str],
    *,
    max_bytes: int | None = None,
    meta: bool = False,
    outline: bool = False,
    shallow: bool = False,
    full: bool = False,
    collect_extras: bool = False,
    view: str = "",
    no_urls: bool = False,
    link_ids: bool = False,
    links: str | None = None,
    match: str | None = None,
    context: int = 0,
) -> tuple[dict[str, Any], dict[str, tuple[str, list[str]]]]:
    targets = validate_read_many_args(
        raw_targets,
        fmt="json",
        max_bytes=max_bytes,
        meta=meta,
        outline=outline,
        shallow=shallow,
        full=full,
        no_urls=no_urls,
        link_ids=link_ids,
        links=links,
        match=match,
        context=context,
    )
    clean_match = _validate_match_opt(match)
    links_spec = _validate_links_opt(links)
    cfg = config.load(store)
    active_view = config.resolve_view(cfg, view)
    extras: dict[str, tuple[str, list[str]]] | None = {} if collect_extras else None
    opts = _ReadOpts(
        fmt="json",
        max_bytes=max_bytes,
        warn_raw_trunc=False,
        meta=meta,
        outline=outline,
        shallow=shallow,
        full=full,
        note_extras=extras,
        view=active_view,
        no_urls=no_urls,
        link_ids=link_ids,
        links=links,
        links_spec=links_spec,
        match=clean_match,
        context=context,
    )
    results: list[dict[str, Any]] = []
    found_cnt = missing_cnt = 0
    with _ReadCtx(brain_name=cfg.name, view=active_view) as ctx:
        for target in targets:
            try:
                res = _read_one(store, cfg, ctx, target, opts)
                if not isinstance(res, dict):
                    raise Error("unexpected non-dict read envelope")
                results.append(res)
                found_cnt += 1
            except InputError:
                raise
            except models.FAILURES as err:
                results.append({"ok": False, "target": target, "error": models.safe_error(err)})
                missing_cnt += 1
    batch = {
        "ok": missing_cnt == 0,
        "brain": cfg.name,
        **({"view": active_view.name} if active_view is not None else {}),
        "count": len(results),
        "found": found_cnt,
        "missing": missing_cnt,
        "results": results,
    }
    return batch, extras or {}


def read_targets(
    store: Store,
    raw_targets: Sequence[str],
    *,
    max_bytes: int | None = None,
    meta: bool = False,
    outline: bool = False,
    shallow: bool = False,
    full: bool = False,
    view: str = "",
    no_urls: bool = False,
    link_ids: bool = False,
    links: str | None = None,
    match: str | None = None,
    context: int = 0,
) -> dict[str, Any]:
    """Read multiple targets in order sharing config and SQLite cache, preserving missing targets as per-item errors."""
    batch, _ = _read_targets_with_extras(
        store,
        raw_targets,
        max_bytes=max_bytes,
        meta=meta,
        outline=outline,
        shallow=shallow,
        full=full,
        view=view,
        no_urls=no_urls,
        link_ids=link_ids,
        links=links,
        match=match,
        context=context,
    )
    return batch


def _allocate_budget_caps(sizes: Sequence[int], budget: int) -> list[int | None]:
    """Two-pass fair byte allocation across rendered items; returns per-item caps (`None` if unchanged)."""
    n = len(sizes)
    if n == 0 or sum(sizes) <= budget:
        return [None] * n
    floor = 256
    remaining = budget
    caps: list[int | None] = [None] * n
    oversized = list(range(n))
    while oversized:
        share = max(floor, remaining // len(oversized))
        small = [i for i in oversized if sizes[i] <= share]
        if not small:
            for i in oversized:
                caps[i] = share
            break
        for i in small:
            remaining -= sizes[i]
        oversized = [i for i in oversized if sizes[i] > share]
    return caps


def read_targets_text(
    store: Store,
    raw_targets: Sequence[str],
    *,
    max_bytes: int | None = None,
    budget: int | None = None,
    warn_raw_trunc: bool = False,
    color: bool = False,
    meta: bool = False,
    outline: bool = False,
    shallow: bool = False,
    view: str = "",
    no_urls: bool = False,
    link_ids: bool = False,
    links: str | None = None,
    match: str | None = None,
    context: int = 0,
) -> tuple[bool, str]:
    """Read and render multiple targets for `--format text` with optional per-target `--max-bytes` or total `--budget`."""
    if budget is not None and budget < 256:
        raise InputError("--budget must be at least 256 bytes")
    if budget is not None and max_bytes is not None:
        raise InputError("--budget and --max-bytes are mutually exclusive")
    batch, extras = _read_targets_with_extras(
        store,
        raw_targets,
        max_bytes=None,
        meta=meta,
        outline=outline,
        shallow=shallow,
        collect_extras=True,
        view=view,
        no_urls=no_urls,
        link_ids=link_ids,
        links=links,
        match=match,
        context=context,
    )
    if budget is not None:
        sep = f"\n\n{'\033[90m' if color else ''}---{'\033[0m' if color else ''}\n\n"
        sep_cost = len(sep.encode("utf-8")) * max(0, len(batch.get("results") or ()) - 1)
        rendered_raw = [
            render_read.format_read_text(
                entry,
                color=color,
                markdown_body=extras.get(str(entry.get("ref") or ""), (None, None))[0]
                if entry.get("kind") == "note" and not isinstance(entry.get("links"), Mapping)
                else None,
                fm_links=extras.get(str(entry.get("ref") or ""), (None, None))[1]
                if entry.get("kind") == "note" and not isinstance(entry.get("links"), Mapping)
                else None,
                no_urls=no_urls,
                link_ids=link_ids,
            ).rstrip("\n")
            if entry.get("ok")
            else f"ERROR  {entry.get('target', '')}  {entry.get('error', 'not found')}"
            for entry in (batch.get("results") or ())
            if isinstance(entry, Mapping)
        ]
        avail = max(256, budget - sep_cost)
        caps = _allocate_budget_caps([len(chunk.encode("utf-8")) for chunk in rendered_raw], avail)
        capped = [
            (_cap_text_bytes(chunk, cap, color=color, warn=warn_raw_trunc) if cap is not None else chunk)
            for chunk, cap in zip(rendered_raw, caps, strict=True)
        ]
        return bool(batch["ok"]), (sep.join(capped) + "\n") if capped else ""
    cap = (
        (lambda txt: _cap_text_bytes(txt, max_bytes, color=color, warn=warn_raw_trunc))
        if max_bytes is not None
        else None
    )
    return bool(batch["ok"]), render_read.format_read_batch_text(
        batch, color=color, cap_item=cap, note_extras=extras, no_urls=no_urls, link_ids=link_ids
    )
