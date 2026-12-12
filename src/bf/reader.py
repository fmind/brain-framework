"""Strictly read-only target resolution (`bf read`) for notes, `#anchor` sections, `source:id` records, aliases, and `bf://` URIs."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal, overload

from bf import config, markdown, models, refs, render_read
from bf.models import MAX_NOTE, Error, InputError, as_input, clean, terminal
from bf.reader_io import ReadCtx as _ReadCtx
from bf.reader_io import find_by_alias, lookup_direct_record
from bf.render_text import cap_ansi_bytes as _cap_text_bytes
from bf.render_text import cap_raw_bytes as _cap_raw_bytes
from bf.storage import Store

MAX_READ_TARGETS = 100
_COMPACT_NOTE_OMIT = frozenset(("headings", "links", "tasks", "sha256"))
_DROP_RECORD_KEYS = ("text", "links", "headings", "tasks", "attributes", "description", "aliases", "tags", "sha256")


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
    slice_key = "headings" if (not is_rec and is_outline) else "text"
    if (
        isinstance(target_map.get(slice_key), (str, list))
        and target_map[slice_key]
        and _binary_search_slice(cand, target_map, slice_key, max_bytes)
    ):
        return cand
    drop_keys = (
        _DROP_RECORD_KEYS
        if is_rec
        else (("aliases", "tags", "description", "headings") if is_outline else ("text", "heading", "anchor"))
    )
    for drop_k in drop_keys:
        if target_map.pop(drop_k, None) is not None and len(terminal(cand)) <= max_bytes:
            return cand
    if len(terminal(cand)) > max_bytes:
        raise InputError(f"--max-bytes {max_bytes} is too small for JSON envelope")
    return cand


def _outline_from_text(brain: str, ref: str, path: str, text: str, *, target_kind: str) -> dict[str, Any]:
    clean_body = models.strip_unsafe_text(text).strip()
    return {
        "ok": True,
        "brain": brain,
        "kind": "outline",
        "target_kind": target_kind,
        "ref": ref,
        "path": path,
        "lines": len(clean_body.splitlines()) if clean_body else 0,
        "bytes": len(clean_body.encode("utf-8")),
        "headings": [],
        "links_count": 0,
        "open_tasks": 0,
    }


def _outline_note_file(
    cfg: config.Config, to: str, raw_bytes: bytes, text: str, *, is_note: bool, max_bytes: int | None
) -> dict[str, Any]:
    if is_note:
        ol = markdown.compile_note_outline(to, raw_bytes, brain_name=cfg.name)
        out: dict[str, Any] = {"ok": True, "brain": cfg.name, "kind": "outline", "ref": to, "path": to, **ol}
    else:
        out = _outline_from_text(cfg.name, to, to, text, target_kind="file")
    return _cap_json_bytes(out, max_bytes)


@dataclass(frozen=True, slots=True)
class _ReadOpts:
    fmt: str = "json"
    max_bytes: int | None = None
    warn_raw_trunc: bool = False
    outline: bool = False
    full: bool = False
    note_extras: dict[str, tuple[str, list[str]]] | None = None
    view: config.ViewSpec | None = None


def _with_view(out: dict[str, Any], opts: _ReadOpts) -> dict[str, Any]:
    return {**out, "view": opts.view.name} if opts.view is not None else out


def _compile_note_envelope(cfg: config.Config, to: str, raw_bytes: bytes, opts: _ReadOpts) -> dict[str, Any]:
    if opts.note_extras is not None:
        comp, md_body, fm_links = markdown.compile_note_text_view(to, raw_bytes, brain_name=cfg.name)
        opts.note_extras[to] = (md_body, fm_links)
    else:
        comp = markdown.compile_note(to, raw_bytes, brain_name=cfg.name)
    out = _with_view(
        {
            "ok": True,
            "brain": cfg.name,
            "kind": "note",
            "ref": to,
            "path": to,
            "record": comp if opts.full else {k: v for k, v in comp.items() if k not in _COMPACT_NOTE_OMIT},
        },
        opts,
    )
    return _cap_json_bytes(out, opts.max_bytes)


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


def _read_note_file(store: Store, cfg: config.Config, to: str, *, anchor: str, opts: _ReadOpts) -> dict[str, Any] | str:
    to = _resolve_note_path(store, to, opts.view)
    raw_bytes = store.read(to, MAX_NOTE)
    is_note = markdown.is_authored_note(store, to)
    if opts.outline:
        text = "" if is_note else raw_bytes.decode("utf-8").removeprefix("\ufeff")
        env = _outline_note_file(cfg, to, raw_bytes, text, is_note=is_note, max_bytes=None)
        return _cap_json_bytes(_with_view(env, opts), opts.max_bytes)
    if anchor:
        if not is_note:
            raise Error(f"{to}: missing anchor #{anchor}")
        sec = markdown.compile_note_section(to, raw_bytes, anchor, brain_name=cfg.name)
        if opts.fmt == "raw":
            return _cap_raw_bytes(str(sec["text"]), opts.max_bytes, warn=opts.warn_raw_trunc)
        return _cap_json_bytes(
            _with_view({"ok": True, "brain": cfg.name, "kind": "section", "ref": to, "path": to, **sec}, opts),
            opts.max_bytes,
        )
    if opts.fmt == "raw" or not is_note:
        text = models.strip_unsafe_text(raw_bytes.decode("utf-8").removeprefix("\ufeff"))
        if opts.fmt == "raw":
            return _cap_raw_bytes(text, opts.max_bytes, warn=opts.warn_raw_trunc)
        return _cap_json_bytes(
            _with_view({"ok": True, "brain": cfg.name, "kind": "file", "ref": to, "path": to, "text": text}, opts),
            opts.max_bytes,
        )
    return _compile_note_envelope(cfg, to, raw_bytes, opts)


def validate_read_args(
    raw_target: str,
    *,
    fmt: str = "json",
    max_bytes: int | None = None,
    outline: bool = False,
    full: bool = False,
) -> str:
    """Validate brain-independent `bf read` arguments and return the stripped, control-free target."""
    if fmt not in {"json", "raw", "text"}:
        raise InputError("format must be 'json', 'raw', or 'text'")
    if outline and full:
        raise InputError("--outline cannot be combined with --full")
    if outline and fmt == "raw":
        raise InputError("--outline cannot be combined with --format raw")
    if full and fmt != "json":
        raise InputError("--full applies only to --format json")
    if max_bytes is not None and (type(max_bytes) is not int or max_bytes < 1):
        raise InputError("--max-bytes must be at least 1")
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
    outline: bool = False,
    full: bool = False,
) -> list[str]:
    """Validate brain-independent multi-target `bf read` arguments and return deduplicated targets in order."""
    if not raw_targets:
        raise InputError("target is required; use bf status for brain overview")
    if len(raw_targets) > MAX_READ_TARGETS:
        raise InputError(f"too many targets ({len(raw_targets)}); maximum is {MAX_READ_TARGETS}")
    if len(raw_targets) > 1 and fmt == "raw":
        raise InputError("--format raw supports only a single target; use --format json or --format text")
    cleaned = [validate_read_args(raw, fmt=fmt, max_bytes=max_bytes, outline=outline, full=full) for raw in raw_targets]
    return list(dict.fromkeys(cleaned))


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
    if opts.outline:
        base = _outline_from_text(cfg.name, rr, hp, str(hr.get("text") or ""), target_kind=rk)
        env: dict[str, Any] = _with_view(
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
        return _cap_raw_bytes(
            models.strip_unsafe_text(str(hr.get("text") or "")), opts.max_bytes, warn=opts.warn_raw_trunc
        )
    return _cap_json_bytes(
        _with_view({"ok": True, "brain": cfg.name, "kind": rk, "ref": rr, "path": hp, "record": hr}, opts),
        opts.max_bytes,
    )


def _read_cross_brain(
    store: Store, cfg: config.Config, to: str, anchor: str, *, opts: _ReadOpts
) -> dict[str, Any] | str:
    if opts.view is not None:
        raise InputError(f"cross-brain reads are not permitted under view {opts.view.name!r}")
    host, _, rest = to.removeprefix("bf://").partition("/")
    if not refs.is_cross_brain_note_path(rest):
        raise InputError(
            f"{to}: cross-brain reads target sibling note directories only (concepts/, projects/, actions/)"
        )
    sib = config.resolve_brain(store, cfg, host)
    sib_cfg = config.load(sib)
    sib_opts = _ReadOpts(
        fmt=opts.fmt,
        max_bytes=opts.max_bytes,
        warn_raw_trunc=opts.warn_raw_trunc,
        outline=opts.outline,
        full=opts.full,
        note_extras=opts.note_extras,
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


def _read_one(store: Store, cfg: config.Config, ctx: _ReadCtx, target: str, opts: _ReadOpts) -> dict[str, Any] | str:
    # Resolve bare alias (with optional #anchor) before path/URI parsing.
    al_head, has_al_hash, al_anchor = target.partition("#")
    if al_head and "/" not in al_head and ":" not in al_head and "?" not in al_head and not al_head.endswith(".md"):
        if has_al_hash and not al_anchor:
            raise InputError("invalid empty #anchor fragment")
        if opts.outline and al_anchor:
            raise InputError("--outline does not support #anchor fragments")
        if alias_hit := find_by_alias(store, al_head, _ctx=ctx):
            return _format_record_output(store, cfg, alias_hit[0], alias_hit[1], al_head, anchor=al_anchor, opts=opts)
        raise Error(f"target {target} not found")

    parsed = as_input(refs.parse_link, "target", target, cfg.name, relative_base=False)
    kind, to, anchor = str(parsed["kind"]), str(parsed["to"]), str(parsed["anchor"])
    if opts.outline and anchor:
        raise InputError("--outline does not support #anchor fragments")
    if kind == "brain":
        return _read_cross_brain(store, cfg, to, anchor, opts=opts)
    if kind == "url":
        if (hit := find_by_alias(store, to, _ctx=ctx)) is None:
            raise InputError("external URLs are not read offline; pass a note path, source:id, alias, or bf:// URI")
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
    outline: bool = False,
    full: bool = False,
    view: str = "",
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
    outline: bool = False,
    full: bool = False,
    view: str = "",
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
    outline: bool = False,
    full: bool = False,
    view: str = "",
) -> dict[str, Any] | str: ...
def read_target(
    store: Store,
    raw_target: str,
    *,
    fmt: str = "json",
    max_bytes: int | None = None,
    warn_raw_trunc: bool = False,
    color: bool = False,
    outline: bool = False,
    full: bool = False,
    view: str = "",
) -> dict[str, Any] | str:
    """Strictly read-only allowlisted resolver for notes, `#anchor` sections, `source:id` records, aliases, or `bf://` URIs."""
    target = validate_read_args(raw_target, fmt=fmt, max_bytes=max_bytes, outline=outline, full=full)
    cfg = config.load(store)
    active_view = config.resolve_view(cfg, view)
    with _ReadCtx(brain_name=cfg.name, view=active_view) as ctx:
        if fmt == "text":
            extras: dict[str, tuple[str, list[str]]] = {}
            opts_t = _ReadOpts(
                fmt="json", max_bytes=None, warn_raw_trunc=False, outline=outline, note_extras=extras, view=active_view
            )
            res_doc = _read_one(store, cfg, ctx, target, opts_t)
            if not isinstance(res_doc, dict):
                raise Error("unexpected non-dict read envelope")
            md_body, fm_lks = extras.get(str(res_doc.get("ref") or ""), (None, None))
            rendered = render_read.format_read_text(res_doc, color=color, markdown_body=md_body, fm_links=fm_lks)
            return _cap_text_bytes(rendered, max_bytes, color=color, warn=warn_raw_trunc)
        opts = _ReadOpts(
            fmt=fmt, max_bytes=max_bytes, warn_raw_trunc=warn_raw_trunc, outline=outline, full=full, view=active_view
        )
        return _read_one(store, cfg, ctx, target, opts)


def _read_targets_with_extras(
    store: Store,
    raw_targets: Sequence[str],
    *,
    max_bytes: int | None = None,
    outline: bool = False,
    full: bool = False,
    collect_extras: bool = False,
    view: str = "",
) -> tuple[dict[str, Any], dict[str, tuple[str, list[str]]]]:
    targets = validate_read_many_args(raw_targets, fmt="json", max_bytes=max_bytes, outline=outline, full=full)
    cfg = config.load(store)
    active_view = config.resolve_view(cfg, view)
    extras: dict[str, tuple[str, list[str]]] | None = {} if collect_extras else None
    opts = _ReadOpts(
        fmt="json",
        max_bytes=max_bytes,
        warn_raw_trunc=False,
        outline=outline,
        full=full,
        note_extras=extras,
        view=active_view,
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
    outline: bool = False,
    full: bool = False,
    view: str = "",
) -> dict[str, Any]:
    """Read multiple targets in order sharing config and SQLite cache, preserving missing targets as per-item errors."""
    batch, _ = _read_targets_with_extras(store, raw_targets, max_bytes=max_bytes, outline=outline, full=full, view=view)
    return batch


def read_targets_text(
    store: Store,
    raw_targets: Sequence[str],
    *,
    max_bytes: int | None = None,
    warn_raw_trunc: bool = False,
    color: bool = False,
    outline: bool = False,
    view: str = "",
) -> tuple[bool, str]:
    """Read and render multiple targets for `--format text` with optional per-target `--max-bytes`."""
    batch, extras = _read_targets_with_extras(
        store, raw_targets, max_bytes=None, outline=outline, collect_extras=True, view=view
    )
    cap = (
        (lambda txt: _cap_text_bytes(txt, max_bytes, color=color, warn=warn_raw_trunc))
        if max_bytes is not None
        else None
    )
    return bool(batch["ok"]), render_read.format_read_batch_text(batch, color=color, cap_item=cap, note_extras=extras)
