"""Strictly read-only target resolution (`bf read`) for notes, `#anchor` sections, `source:id` records, aliases, and `bf://` URIs."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, overload
from urllib.parse import quote, urlsplit

from bf import config, markdown, models, refs
from bf.models import MAX_NOTE, Error, InputError, as_input, clean
from bf.reader_io import (
    ReadCtx as _ReadCtx,
)
from bf.reader_io import (
    cap_json_bytes as _cap_json_bytes,
)
from bf.reader_io import (
    cap_raw_bytes as _cap_raw_bytes,
)
from bf.reader_io import (
    cap_text_bytes as _cap_text_bytes,
)
from bf.reader_io import (
    find_by_alias as find_by_alias,
)
from bf.reader_io import (
    find_record_scan as find_record_scan,
)
from bf.reader_io import (
    lookup_direct_record as lookup_direct_record,
)
from bf.storage import Store

MAX_READ_TARGETS = 100
_COMPACT_NOTE_OMIT = frozenset(("headings", "links", "tasks", "sha256"))


def _compact_note_record(comp: dict[str, Any], *, full: bool) -> dict[str, Any]:
    return comp if full else {k: v for k, v in comp.items() if k not in _COMPACT_NOTE_OMIT}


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
        ol = markdown.compile_note_outline(to, raw_bytes, brain_name=cfg.name, note_dirs=cfg.notes)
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
    include_markdown: bool = False


def _compile_note_envelope(cfg: config.Config, to: str, raw_bytes: bytes, opts: _ReadOpts) -> dict[str, Any]:
    if opts.include_markdown:
        comp, md_body, fm_links = markdown.compile_note_text_view(
            to, raw_bytes, brain_name=cfg.name, note_dirs=cfg.notes
        )
        out: dict[str, Any] = {
            "ok": True,
            "brain": cfg.name,
            "kind": "note",
            "ref": to,
            "path": to,
            "record": _compact_note_record(comp, full=opts.full),
            "_markdown": md_body,
        }
        if fm_links:
            out["_fm_links"] = fm_links
        return out
    comp = markdown.compile_note(to, raw_bytes, brain_name=cfg.name, note_dirs=cfg.notes)
    out = {
        "ok": True,
        "brain": cfg.name,
        "kind": "note",
        "ref": to,
        "path": to,
        "record": _compact_note_record(comp, full=opts.full),
    }
    return _cap_json_bytes(out, opts.max_bytes)


def _read_note_file(store: Store, cfg: config.Config, to: str, *, anchor: str, opts: _ReadOpts) -> dict[str, Any] | str:
    if not store.exists(to) and not to.endswith(".md"):
        for cand in (f"{to}.md", f"{to}/index.md"):
            if refs.is_allowed_note_path(cand, cfg.notes) and store.exists(cand):
                to = cand
                break
    if not store.exists(to):
        raise Error(f"note {to} not found")
    raw_bytes = store.read(to, MAX_NOTE)
    text = raw_bytes.decode("utf-8").removeprefix("\ufeff")
    is_note = markdown.is_authored_note(store, to, cfg.notes)
    if opts.outline:
        return _outline_note_file(cfg, to, raw_bytes, text, is_note=is_note, max_bytes=opts.max_bytes)
    if anchor:
        if not is_note:
            raise Error(f"{to}: missing anchor #{anchor}")
        sec = markdown.compile_note_section(to, raw_bytes, anchor, brain_name=cfg.name, note_dirs=cfg.notes)
        if opts.fmt == "raw":
            return _cap_raw_bytes(str(sec["text"]), opts.max_bytes, warn=opts.warn_raw_trunc)
        return _cap_json_bytes(
            {"ok": True, "brain": cfg.name, "kind": "section", "ref": to, "path": to, **sec}, opts.max_bytes
        )
    if opts.fmt == "raw":
        return _cap_raw_bytes(models.strip_unsafe_text(text), opts.max_bytes, warn=opts.warn_raw_trunc)
    if not is_note:
        return _cap_json_bytes(
            {
                "ok": True,
                "brain": cfg.name,
                "kind": "file",
                "ref": to,
                "path": to,
                "text": models.strip_unsafe_text(text),
            },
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
    if rk == "note" and refs.is_allowed_note_path(rr, cfg.notes) and store.exists(rr):
        return _read_note_file(store, cfg, rr, anchor=anchor, opts=opts)
    if anchor:
        raise InputError("JSON records do not support #fragments")
    if opts.outline:
        base = _outline_from_text(cfg.name, rr, hp, str(hr.get("text") or ""), target_kind=rk)
        env: dict[str, Any] = {
            **base,
            "title": str(hr.get("title") or rr),
            **{k: hr[k] for k in markdown.OUTLINE_META_KEYS if hr.get(k)},
            "links_count": len(hr.get("links") or ()),
        }
        return _cap_json_bytes(env, opts.max_bytes)
    if opts.fmt == "raw":
        return _cap_raw_bytes(
            models.strip_unsafe_text(str(hr.get("text") or "")), opts.max_bytes, warn=opts.warn_raw_trunc
        )
    return _cap_json_bytes(
        {"ok": True, "brain": cfg.name, "kind": rk, "ref": rr, "path": hp, "record": hr}, opts.max_bytes
    )


def _read_cross_brain(
    store: Store, cfg: config.Config, target: str, to: str, anchor: str, *, opts: _ReadOpts
) -> dict[str, Any] | str:
    host, _, rest = to.removeprefix("bf://").partition("/")
    uri = urlsplit(target.partition("#")[0]) if target.lower().startswith("bf://") else None
    raw_r = uri.path.lstrip("/") if uri else ""
    http_q = uri.query if uri and raw_r.partition(":")[2].lower().startswith(("https://", "http://")) else ""
    fwd = (
        (f"{raw_r}?{http_q}" if http_q else raw_r)
        if uri and refs.is_record_ref(raw_r, models.RESERVED_SOURCES)
        else quote(rest, safe="/:@")
    )
    sub = f"bf:///{fwd}" + (f"#{quote(anchor, safe='')}" if anchor else "")
    sib = config.resolve_brain(store, cfg, host)
    sib_ctx = _ReadCtx(config.load(sib))
    try:
        return _read_one(sib, sib_ctx, sub, opts)
    finally:
        sib_ctx.close()


def _read_record_target(store: Store, ctx: _ReadCtx, to: str, anchor: str, *, opts: _ReadOpts) -> dict[str, Any] | str:
    if not anchor and (found := lookup_direct_record(store, ctx.cfg, to, _ctx=ctx)) is not None:
        return _format_record_output(store, ctx.cfg, found[0], found[1], to, anchor="", opts=opts)
    if (alias_hit := find_by_alias(store, to, _ctx=ctx)) is not None:
        return _format_record_output(store, ctx.cfg, alias_hit[0], alias_hit[1], to, anchor=anchor, opts=opts)
    if anchor:
        raise InputError("JSON records do not support #fragments")
    raise Error(f"record {to} not found")


def _read_one(store: Store, ctx: _ReadCtx, target: str, opts: _ReadOpts) -> dict[str, Any] | str:
    cfg = ctx.cfg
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

    parsed = as_input(refs.parse_link, "target", target, cfg.name, note_dirs=cfg.notes, relative_base=False)
    kind, to, anchor = str(parsed["kind"]), str(parsed["to"]), str(parsed["anchor"])
    if opts.outline and anchor:
        raise InputError("--outline does not support #anchor fragments")
    if kind == "brain":
        return _read_cross_brain(store, cfg, target, to, anchor, opts=opts)
    if kind == "url":
        if (hit := find_by_alias(store, to, _ctx=ctx)) is None:
            raise InputError("external URLs are not read offline; pass a note path, source:id, alias, or bf:// URI")
        return _format_record_output(store, cfg, hit[0], hit[1], to, anchor=anchor, opts=opts)
    if kind == "record":
        return _read_record_target(store, ctx, to, anchor, opts=opts)
    if not refs.is_allowed_note_path(to, cfg.notes):
        raise InputError(f"{to}: only configured note directories are readable via bf read")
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
) -> dict[str, Any] | str:
    """Strictly read-only allowlisted resolver for notes, `#anchor` sections, `source:id` records, aliases, or `bf://` URIs."""
    target = validate_read_args(raw_target, fmt=fmt, max_bytes=max_bytes, outline=outline, full=full)
    ctx = _ReadCtx(config.load(store))
    try:
        if fmt == "text":
            from bf.render_text import format_read_text

            opts_t = _ReadOpts(fmt="json", max_bytes=None, warn_raw_trunc=False, outline=outline, include_markdown=True)
            res_doc = _read_one(store, ctx, target, opts_t)
            assert isinstance(res_doc, dict)  # noqa: S101
            rendered = format_read_text(res_doc, color=color)
            return _cap_text_bytes(rendered, max_bytes, color=color, warn=warn_raw_trunc)
        opts = _ReadOpts(fmt=fmt, max_bytes=max_bytes, warn_raw_trunc=warn_raw_trunc, outline=outline, full=full)
        return _read_one(store, ctx, target, opts)
    finally:
        ctx.close()


def read_targets(
    store: Store,
    raw_targets: Sequence[str],
    *,
    max_bytes: int | None = None,
    outline: bool = False,
    full: bool = False,
    include_markdown: bool = False,
) -> dict[str, Any]:
    """Read multiple targets in order sharing config and SQLite cache, preserving missing targets as per-item errors."""
    targets = validate_read_many_args(raw_targets, fmt="json", max_bytes=max_bytes, outline=outline, full=full)
    ctx = _ReadCtx(config.load(store))
    opts = _ReadOpts(
        fmt="json",
        max_bytes=max_bytes,
        warn_raw_trunc=False,
        outline=outline,
        full=full,
        include_markdown=include_markdown,
    )
    results: list[dict[str, Any]] = []
    found_cnt = 0
    missing_cnt = 0
    try:
        for target in targets:
            try:
                res = _read_one(store, ctx, target, opts)
                assert isinstance(res, dict)  # noqa: S101
                results.append(res)
                found_cnt += 1
            except InputError:
                raise
            except models.FAILURES as err:
                results.append(
                    {
                        "ok": False,
                        "target": target,
                        "error": models.redact_secrets(models.printable(models.failure(err))),
                    }
                )
                missing_cnt += 1
    finally:
        ctx.close()
    return {
        "ok": missing_cnt == 0,
        "brain": ctx.cfg.name,
        "count": len(results),
        "found": found_cnt,
        "missing": missing_cnt,
        "results": results,
    }


def format_read_targets_text(
    batch: Mapping[str, Any],
    *,
    max_bytes: int | None = None,
    warn_raw_trunc: bool = False,
    color: bool = False,
) -> str:
    """Format a multi-target `read_targets` result for `--format text` with optional per-target `--max-bytes`."""
    from bf.render_text import format_read_batch_text

    cap = (
        (lambda txt: _cap_text_bytes(txt, max_bytes, color=color, warn=warn_raw_trunc))
        if max_bytes is not None
        else None
    )
    return format_read_batch_text(batch, color=color, cap_item=cap)
