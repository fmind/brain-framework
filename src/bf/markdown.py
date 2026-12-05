"""CommonMark compiler (`markdown-it-py`) turning Markdown notes into uniform JSON records (`kind: 'note'`)."""

from __future__ import annotations

import stat
from collections.abc import Iterable
from pathlib import PurePosixPath
from typing import Any

from bf import models, refs
from bf.markdown_syntax import (
    ParsedHeading,
    parse_body,
    split_frontmatter,
)
from bf.models import (
    DEFAULT_NOTES,
    Error,
    clean,
    digest,
    encode,
    normalize_iso_date_or_time,
    sanitize_record_strings,
    strip_unsafe_text,
)
from bf.storage import LINKED, Store

__all__ = [
    "OUTLINE_META_KEYS",
    "anchor_ids",
    "authored_notes",
    "compile_note",
    "compile_note_outline",
    "compile_note_section",
    "compile_note_text_view",
    "compiled_anchors",
    "is_authored_note",
    "note_role",
]

_RESERVED_FM = frozenset(("id", "ref", "source", "kind", "text", "headings", "tasks", "sha256", "ingested_at"))
_OMIT_OPT = frozenset(
    (
        "tags",
        "aliases",
        "entity",
        "stale_after",
        "description",
        "links",
        "headings",
        "tasks",
        "created",
        "updated",
        "url",
    )
)


def note_role(path: str, note_dirs: Iterable[str] = DEFAULT_NOTES) -> tuple[str, bool] | None:
    """Return `(source_dir, is_bundle)` if `path` matches an authored Markdown note under `note_dirs` (no dotfiles)."""
    parts = path.split("/")
    if not path.endswith(".md") or len(parts) < 2 or any(p.startswith(".") for p in parts):
        return None
    if parts[0] not in set(note_dirs):
        return None
    return parts[0], len(parts) >= 3 and parts[-1] == "index.md"


def is_authored_note(store: Store, path: str, note_dirs: Iterable[str] = DEFAULT_NOTES) -> bool:
    """Return `True` only if `path` is an authored note (not a sibling/attachment inside an `index.md` bundle)."""
    if note_role(path, note_dirs) is None:
        return False
    parts = path.split("/")
    for depth in range(2, len(parts)):
        anc_idx = "/".join((*parts[:depth], "index.md"))
        if anc_idx != path and store.exists(anc_idx):
            return False
    return True


def _record_note_issue(skipped: list[str] | None, msg: str, err: Exception | None = None) -> None:
    if skipped is None:
        raise Error(msg) from err
    skipped.append(msg)


def _scan_note_dir(
    store: Store,
    directory: str,
    dirs: tuple[str, ...],
    paths: list[str],
    seen: list[int],
    skipped: list[str] | None,
) -> None:
    if directory.count("/") >= 64:
        raise Error(f"{directory}: exceeds the 64-level depth limit")
    sub_dirs, top_files = store.subdirs(directory, skipped=skipped)
    seen[0] += len(sub_dirs) + len(top_files)
    if seen[0] > models.MAX_FILES:
        raise Error(f"{directory}: exceeds the {models.MAX_FILES:,}-entry scan limit")
    flat_set = {rel for rel in top_files if note_role(rel, dirs) is not None}
    paths.extend(flat_set)
    for sub in sub_dirs:
        if sub.startswith("."):
            continue
        _visit_note_subdir(store, f"{directory}/{sub}", dirs, flat_set, paths, seen, skipped)


def _visit_note_subdir(
    store: Store,
    sub_path: str,
    dirs: tuple[str, ...],
    flat_set: set[str],
    paths: list[str],
    seen: list[int],
    skipped: list[str] | None,
) -> None:
    idx_rel = f"{sub_path}/index.md"
    try:
        info = store.stat(idx_rel)
    except FileNotFoundError:
        _scan_note_dir(store, sub_path, dirs, paths, seen, skipped)
        return
    except PermissionError as err:
        _record_note_issue(skipped, f"{idx_rel}: permission denied", err)
        return
    except Error as err:
        if skipped is None:
            raise
        skipped.append(str(err))
        return
    if not stat.S_ISREG(info.st_mode):
        msg = LINKED if stat.S_ISLNK(info.st_mode) else "expected a regular file"
        _record_note_issue(skipped, f"{idx_rel}: {msg}")
    elif (flat_rel := f"{sub_path}.md") in flat_set:
        _record_note_issue(skipped, f"{idx_rel}: collides with {flat_rel}")
    else:
        paths.append(idx_rel)


def authored_notes(
    store: Store, note_dirs: Iterable[str] = DEFAULT_NOTES, *, skipped: list[str] | None = None
) -> list[str]:
    """Return sorted authored Markdown note paths across `note_dirs` (flat `.md` and `<slug>/index.md` bundles)."""
    dirs, paths, seen = tuple(note_dirs), [], [0]
    for folder in dirs:
        _scan_note_dir(store, folder, dirs, paths, seen, skipped)
    return sorted(paths)


def anchor_ids(path: str, data: bytes) -> set[str]:
    """Extract all heading `#id` anchors from any UTF-8 Markdown file."""
    _, body = split_frontmatter(path, data, parse_yaml=False)
    return parse_body(path, body)[4]


def compiled_anchors(item: dict[str, Any]) -> set[str]:
    """Return every heading `#id` anchor recorded on a compiled note."""
    return {
        str(h["id"])
        for h in (item.get("headings") or ())
        if isinstance(h, dict) and isinstance(h.get("id"), str) and h["id"]
    }


def _section_from_parsed(ref: str, body: str, parsed_headings: list[ParsedHeading], anchor: str) -> dict[str, Any]:
    target_idx = next((i for i, h in enumerate(parsed_headings) if h.id == anchor), None)
    if target_idx is None:
        raise Error(f"{ref}: missing anchor #{anchor}")
    target = parsed_headings[target_idx]
    body_lines = body.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    end_line = next(
        (h.start_line for h in parsed_headings[target_idx + 1 :] if h.level <= target.level),
        len(body_lines),
    )
    heading_obj: dict[str, Any] = {"id": target.id, "title": target.title, "level": target.level}
    if target.meta:
        heading_obj["meta"] = target.meta
    return {
        "anchor": anchor,
        "heading": heading_obj,
        "text": models.strip_unsafe_text("\n".join(body_lines[target.start_line : end_line])).strip(),
    }


def _normalize_frontmatter_fields(path: str, fm: dict[str, Any]) -> None:
    for dt_key in ("created", "updated"):
        if dt_key in fm and (dt_val := fm[dt_key]) is not None:
            if not isinstance(dt_val, str) or not dt_val:
                raise Error(f"{path}: {dt_key} must be an ISO date (YYYY-MM-DD) or timestamp with timezone")
            fm[dt_key] = normalize_iso_date_or_time(dt_val, f"{path}: {dt_key}")
    if "url" in fm and fm["url"] is not None:
        if not isinstance(fm["url"], str):
            raise Error(f"{path}: url must be a string")
        fm["url"] = refs.validate_url(fm["url"], f"{path}: url")
    if "stale_after" in fm and fm["stale_after"] is not None:
        fm["stale_after"] = models.validate_stale_after(fm["stale_after"], f"{path}: stale_after")


def _parse_frontmatter_links(path: str, fm_links: object) -> list[tuple[str, dict[str, str], str]]:
    if fm_links is None:
        return []
    bad_fm = f"{path}: frontmatter links must be a list of link targets or {{to, meta}} objects"
    if not isinstance(fm_links, list):
        raise Error(bad_fm)
    specs: list[tuple[str, dict[str, str], str]] = []
    for item in fm_links:
        if isinstance(item, str):
            specs.append((item, {}, ""))
        elif isinstance(item, dict) and set(item) <= {"to", "meta"} and isinstance(to_s := item.get("to"), str):
            meta = item.get("meta", {})
            if not isinstance(meta, dict) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in meta.items()
            ):
                raise Error(bad_fm)
            specs.append((to_s, dict(meta), ""))
        else:
            raise Error(bad_fm)
    return specs


def _compile_note_parts(
    path: str, data: bytes, *, brain_name: str, note_dirs: Iterable[str] = DEFAULT_NOTES
) -> tuple[dict[str, Any], str, list[ParsedHeading]]:
    """Compile a Markdown note in one AST pass, returning `(compiled_record, raw_body, parsed_headings)`."""
    if (role := note_role(path, note_dirs)) is None:
        raise Error(f"{path}: not an authored note path")
    source_dir, is_bundle = role
    frontmatter, body = split_frontmatter(path, data, parse_yaml=True)
    frontmatter = sanitize_record_strings(frontmatter)
    if forbidden := sorted(_RESERVED_FM & frontmatter.keys()):
        raise Error(f"{path}: frontmatter cannot override computed field {', '.join(forbidden)}")
    plain_text, parsed_headings, raw_links, tasks, _ = parse_body(path, body)
    fm = dict(frontmatter)
    if (fm_title := fm.pop("title", None)) is not None and not isinstance(fm_title, str):
        raise Error(f"{path}: title must be a string")
    stem = (PurePosixPath(path).parent.name if is_bundle else PurePosixPath(path).stem).replace("-", " ")
    h1_title = next((h.title for h in parsed_headings if h.level == 1 and h.title.strip()), stem)
    title = clean(
        strip_unsafe_text(fm_title.strip() if isinstance(fm_title, str) else "") or h1_title, f"{path}: title"
    )
    tags = refs.normalize_tags(fm.pop("tags"), path) if "tags" in fm and fm["tags"] is not None else []
    _normalize_frontmatter_fields(path, fm)

    fm_specs = _parse_frontmatter_links(path, fm.pop("links", None))
    links: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()
    for target, link_meta, sec in [*fm_specs, *raw_links]:
        parsed = refs.parse_link(path, target, brain_name, note_dirs=note_dirs, section=sec, attr_meta=link_meta)
        refs.add_link(seen, links, parsed)

    headings_dicts = [
        {"id": h.id, "title": h.title, "level": h.level, **({"meta": h.meta} if h.meta else {})}
        for h in parsed_headings
    ]
    specs = (
        ("headings", headings_dicts, {"id", "title", "level"}),
        ("links", links, {"to", "kind"}),
        ("tasks", tasks, {"text", "done"}),
    )
    comp = {
        key: [{fk: fv for fk, fv in item.items() if fk in keep or fv not in ("", {}, [], None)} for item in seq]
        for key, seq, keep in specs
    }
    base = {"ref": path, "source": source_dir, "kind": "note", "title": title, "text": plain_text}
    merged = {**fm, **base, "tags": tags, **comp, "sha256": digest(data)}
    sanitized = sanitize_record_strings(merged)
    compiled = {k: v for k, v in sanitized.items() if not (k in _OMIT_OPT and v in ("", {}, [], None))}
    encode(compiled)
    return compiled, body, parsed_headings


def compile_note(
    path: str, data: bytes, *, brain_name: str, note_dirs: Iterable[str] = DEFAULT_NOTES
) -> dict[str, Any]:
    """Compile a Markdown note into a sanitized, schema-ready JSON record (`kind: 'note'`)."""
    return _compile_note_parts(path, data, brain_name=brain_name, note_dirs=note_dirs)[0]


def compile_note_text_view(
    path: str, data: bytes, *, brain_name: str, note_dirs: Iterable[str] = DEFAULT_NOTES
) -> tuple[dict[str, Any], str, list[str]]:
    """Compile a note once and return `(record, sanitized_markdown_body, frontmatter_link_targets)`."""
    comp, body, _ = _compile_note_parts(path, data, brain_name=brain_name, note_dirs=note_dirs)
    fm_links = [
        str(lk["to"])
        for lk in (comp.get("links") or ())
        if isinstance(lk, dict) and not lk.get("section") and isinstance(lk.get("to"), str)
    ]
    return comp, strip_unsafe_text(body).strip(), fm_links


def compile_note_section(
    path: str, data: bytes, anchor: str, *, brain_name: str, note_dirs: Iterable[str] = DEFAULT_NOTES
) -> dict[str, Any]:
    """Validate and extract `#anchor` from an authored Markdown note in a single frontmatter + AST pass."""
    comp, body, parsed_headings = _compile_note_parts(path, data, brain_name=brain_name, note_dirs=note_dirs)
    sec = _section_from_parsed(path, body, parsed_headings, anchor)
    for key in ("status", "updated", "created"):
        if val := comp.get(key):
            sec[key] = val
    return sec


OUTLINE_META_KEYS = (
    "type",
    "status",
    "created",
    "updated",
    "stale_after",
    "entity",
    "description",
    "tags",
    "aliases",
    "url",
)


def compile_note_outline(
    path: str, data: bytes, *, brain_name: str, note_dirs: Iterable[str] = DEFAULT_NOTES
) -> dict[str, Any]:
    """Compile metadata, heading outline with per-section line/byte sizes, and link/task counts without body text."""
    comp, body, parsed_headings = _compile_note_parts(path, data, brain_name=brain_name, note_dirs=note_dirs)
    body_lines = body.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    clean_body = strip_unsafe_text(body).strip()
    total_lines = len(clean_body.splitlines()) if clean_body else 0
    total_bytes = len(clean_body.encode("utf-8"))
    outline_headings: list[dict[str, Any]] = []
    for idx, h in enumerate(parsed_headings):
        end_line = next(
            (nxt.start_line for nxt in parsed_headings[idx + 1 :] if nxt.level <= h.level),
            len(body_lines),
        )
        sec_text = strip_unsafe_text("\n".join(body_lines[h.start_line : end_line])).strip()
        h_obj: dict[str, Any] = {
            "id": h.id,
            "title": h.title,
            "level": h.level,
            "lines": len(sec_text.split("\n")) if sec_text else 0,
            "bytes": len(sec_text.encode("utf-8")),
        }
        if h.meta:
            h_obj["meta"] = h.meta
        outline_headings.append(h_obj)
    tasks = comp.get("tasks") or ()
    open_tasks = sum(1 for t in tasks if isinstance(t, dict) and not t.get("done"))
    return {
        "target_kind": "note",
        "title": comp["title"],
        **{k: comp[k] for k in OUTLINE_META_KEYS if comp.get(k)},
        "lines": total_lines,
        "bytes": total_bytes,
        "headings": outline_headings,
        "links_count": len(comp.get("links") or ()),
        "open_tasks": open_tasks,
    }
