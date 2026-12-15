"""CommonMark compiler (`markdown-it-py`) turning Markdown notes into uniform JSON records (`kind: 'note'`)."""

from __future__ import annotations

import stat
from collections.abc import Iterable, Sequence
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
    NOTE_DIRS,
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
    "ParsedHeading",
    "anchor_ids",
    "authored_notes",
    "compile_note",
    "compile_note_for_check",
    "compile_note_outline",
    "compile_note_section",
    "compile_note_text_view",
    "compiled_anchors",
    "is_authored_note",
    "leaf_sections",
    "note_role",
]

_ACTION_IO_DIRS = frozenset(("inputs", "outputs"))
_RESERVED_FM = frozenset(("id", "ref", "source", "kind", "text", "headings", "tasks", "sha256", "ingested_at"))
_OMIT_OPT = frozenset(
    (
        "tags",
        "aliases",
        "entity",
        "stale_after",
        "superseded_by",
        "description",
        "links",
        "headings",
        "tasks",
        "created",
        "updated",
        "url",
    )
)


def note_role(path: str) -> tuple[str, bool] | None:
    """Return `(source_dir, is_bundle)` if `path` matches an authored Markdown note under fixed note dirs (no dotfiles or `actions/*/**/{inputs,outputs}`)."""
    parts = path.split("/")
    if not path.endswith(".md") or len(parts) < 2 or any(p.startswith(".") for p in parts):
        return None
    if parts[0] not in NOTE_DIRS:
        return None
    if parts[0].lower() == "actions" and any(p.lower() in _ACTION_IO_DIRS for p in parts[2:-1]):
        return None
    return parts[0], len(parts) >= 3 and parts[-1] == "index.md"


def is_authored_note(store: Store, path: str) -> bool:
    """Return `True` only if `path` is an authored note (not a sibling/attachment inside an `index.md` bundle)."""
    if note_role(path) is None:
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
    flat_set = {rel for rel in top_files if note_role(rel) is not None}
    paths.extend(flat_set)
    in_action_subdir = directory.startswith("actions/")
    for sub in sub_dirs:
        if sub.startswith(".") or (in_action_subdir and sub.lower() in _ACTION_IO_DIRS):
            continue
        _visit_note_subdir(store, f"{directory}/{sub}", flat_set, paths, seen, skipped)


def _visit_note_subdir(
    store: Store,
    sub_path: str,
    flat_set: set[str],
    paths: list[str],
    seen: list[int],
    skipped: list[str] | None,
) -> None:
    idx_rel = f"{sub_path}/index.md"
    try:
        info = store.stat(idx_rel)
    except FileNotFoundError:
        _scan_note_dir(store, sub_path, paths, seen, skipped)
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
    store: Store, folders: Iterable[str] = DEFAULT_NOTES, *, skipped: list[str] | None = None
) -> list[str]:
    """Return sorted authored Markdown note paths across `folders` (flat `.md` and `<slug>/index.md` bundles)."""
    paths: list[str] = []
    seen = [0]
    for folder in folders:
        _scan_note_dir(store, folder, paths, seen, skipped)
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


def _body_lines(body: str) -> list[str]:
    return body.replace("\r\n", "\n").replace("\r", "\n").split("\n")


def _slice_section(body_lines: Sequence[str], start: int, end: int) -> str:
    return strip_unsafe_text("\n".join(body_lines[start:end])).strip()


def _heading_end_line(parsed_headings: Sequence[ParsedHeading], idx: int, total_lines: int) -> int:
    level = parsed_headings[idx].level
    return next((h.start_line for h in parsed_headings[idx + 1 :] if h.level <= level), total_lines)


def _text_metrics(text: str) -> tuple[int, int]:
    return (len(text.split("\n")), len(text.encode("utf-8"))) if text else (0, 0)


def _section_from_parsed(ref: str, body: str, parsed_headings: list[ParsedHeading], anchor: str) -> dict[str, Any]:
    target_idx = next((i for i, h in enumerate(parsed_headings) if h.id == anchor), None)
    if target_idx is None:
        raise Error(f"{ref}: missing anchor #{anchor}")
    target = parsed_headings[target_idx]
    lines = _body_lines(body)
    end_line = _heading_end_line(parsed_headings, target_idx, len(lines))
    return {
        "anchor": anchor,
        "heading": target.to_dict(),
        "text": _slice_section(lines, target.start_line, end_line),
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


def _normalize_superseded_by(path: str, raw: object, brain_name: str) -> tuple[str, dict[str, Any]] | None:
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str) or not (target := raw.strip()):
        raise Error(f"{path}: superseded_by must be a non-empty note path or bf:// URI")
    parsed = refs.parse_link(path, target, brain_name, section="", attr_meta={"rel": "superseded-by"})
    is_valid_target = parsed["kind"] == "brain" or (
        parsed["kind"] == "note" and note_role(str(parsed["to"])) is not None
    )
    if not is_valid_target:
        raise Error(f"{path}: superseded_by must target a note under concepts/, projects/, or actions/")
    if parsed["kind"] == "note" and parsed["to"] == path:
        raise Error(f"{path}: superseded_by cannot point to itself")
    norm = f"{parsed['to']}#{parsed['anchor']}" if parsed["anchor"] else str(parsed["to"])
    return norm, parsed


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


def compile_note_for_check(
    path: str, data: bytes, *, brain_name: str, collect_citations: bool = False
) -> tuple[dict[str, Any], str, list[ParsedHeading], list[tuple[str, str]]]:
    """Compile a Markdown note in one AST pass, returning `(compiled_record, raw_body, parsed_headings, citations)`."""
    if (role := note_role(path)) is None:
        raise Error(f"{path}: not an authored note path")
    source_dir, is_bundle = role
    frontmatter, body = split_frontmatter(path, data, parse_yaml=True)
    fm = sanitize_record_strings(frontmatter)
    if forbidden := sorted(_RESERVED_FM & fm.keys()):
        raise Error(f"{path}: frontmatter cannot override computed field {', '.join(forbidden)}")
    plain_text, parsed_headings, raw_links, tasks, _, citations = parse_body(
        path, body, collect_citations=collect_citations
    )
    if (fm_title := fm.pop("title", None)) is not None and not isinstance(fm_title, str):
        raise Error(f"{path}: title must be a string")
    stem = (PurePosixPath(path).parent.name if is_bundle else PurePosixPath(path).stem).replace("-", " ")
    h1_title = next((h.title for h in parsed_headings if h.level == 1 and h.title.strip()), stem)
    title = clean((fm_title.strip() if isinstance(fm_title, str) else "") or h1_title, f"{path}: title")
    tags = refs.normalize_tags(fm.pop("tags"), path) if "tags" in fm and fm["tags"] is not None else []
    _normalize_frontmatter_fields(path, fm)
    superseded = _normalize_superseded_by(path, fm.pop("superseded_by", None), brain_name)
    if superseded is not None:
        fm["superseded_by"] = superseded[0]

    fm_specs = _parse_frontmatter_links(path, fm.pop("links", None))
    links: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()
    if superseded is not None:
        refs.add_link(seen, links, superseded[1])
    for target, link_meta, sec in fm_specs:
        parsed = refs.parse_link(path, target, brain_name, section=sec, attr_meta=link_meta)
        refs.add_link(seen, links, parsed)
    for target, link_meta, sec in raw_links:
        parsed = refs.parse_link(path, target, brain_name, section=sec, attr_meta=link_meta)
        # Unmarked inline prose links (non-record) default to lateral cross-navigation so bf review avoids cascade noise.
        if parsed["kind"] != "record" and "rel" not in parsed["meta"]:
            parsed["meta"] = {**parsed["meta"], "rel": "related-to"}
        refs.add_link(seen, links, parsed)

    comp = {
        "headings": [h.to_dict() for h in parsed_headings],
        "links": [
            {fk: fv for fk, fv in item.items() if fk in {"to", "kind"} or fv not in ("", {}, [], None)}
            for item in links
        ],
        "tasks": [
            {fk: fv for fk, fv in item.items() if fk in {"text", "done"} or fv not in ("", {}, [], None)}
            for item in tasks
        ],
    }
    base = {"ref": path, "source": source_dir, "kind": "note", "title": title, "text": plain_text}
    merged = {**fm, **base, "tags": tags, **comp, "sha256": digest(data)}
    sanitized = sanitize_record_strings(merged)
    compiled = {k: v for k, v in sanitized.items() if not (k in _OMIT_OPT and v in ("", {}, [], None))}
    encode(compiled)
    return compiled, body, parsed_headings, citations


def compile_note(path: str, data: bytes, *, brain_name: str) -> dict[str, Any]:
    """Compile a Markdown note into a sanitized, schema-ready JSON record (`kind: 'note'`)."""
    return compile_note_for_check(path, data, brain_name=brain_name)[0]


def leaf_sections(body: str, parsed_headings: Sequence[ParsedHeading]) -> list[tuple[str, int, int]]:
    """Return `(anchor_id, lines, utf8_bytes)` for each un-subdivided section segment (never summing child headings)."""
    if not parsed_headings:
        clean_body = strip_unsafe_text(body).strip()
        return [("", *_text_metrics(clean_body))] if clean_body else []
    lines = _body_lines(body)
    total = len(parsed_headings)
    out: list[tuple[str, int, int]] = []
    if parsed_headings[0].start_line > 0 and (preamble := _slice_section(lines, 0, parsed_headings[0].start_line)):
        out.append(("", *_text_metrics(preamble)))
    for idx, heading in enumerate(parsed_headings):
        end_line = parsed_headings[idx + 1].start_line if idx + 1 < total else len(lines)
        out.append((heading.id, *_text_metrics(_slice_section(lines, heading.start_line, end_line))))
    return out


def compile_note_text_view(path: str, data: bytes, *, brain_name: str) -> tuple[dict[str, Any], str, list[str]]:
    """Compile a note once and return `(record, sanitized_markdown_body, frontmatter_link_targets)`."""
    comp, body, _, _ = compile_note_for_check(path, data, brain_name=brain_name)
    fm_links = [
        str(lk["to"])
        for lk in (comp.get("links") or ())
        if isinstance(lk, dict) and not lk.get("section") and isinstance(lk.get("to"), str)
    ]
    return comp, strip_unsafe_text(body).strip(), fm_links


def compile_note_section(path: str, data: bytes, anchor: str, *, brain_name: str) -> dict[str, Any]:
    """Validate and extract `#anchor` from an authored Markdown note in a single frontmatter + AST pass."""
    comp, body, parsed_headings, _ = compile_note_for_check(path, data, brain_name=brain_name)
    sec = _section_from_parsed(path, body, parsed_headings, anchor)
    for key in ("status", "superseded_by", "updated", "created"):
        if val := comp.get(key):
            sec[key] = val
    return sec


OUTLINE_META_KEYS = (
    "type",
    "status",
    "superseded_by",
    "created",
    "updated",
    "stale_after",
    "entity",
    "description",
    "tags",
    "aliases",
    "url",
)


def compile_note_outline(path: str, data: bytes, *, brain_name: str) -> dict[str, Any]:
    """Compile metadata, heading outline with per-section line/byte sizes, and link/task counts without body text."""
    comp, body, parsed_headings, _ = compile_note_for_check(path, data, brain_name=brain_name)
    lines = _body_lines(body)
    total_lines, total_bytes = _text_metrics(strip_unsafe_text(body).strip())
    outline_headings = [
        h.to_dict(
            lines=(
                m := _text_metrics(
                    _slice_section(lines, h.start_line, _heading_end_line(parsed_headings, idx, len(lines)))
                )
            )[0],
            bytes=m[1],
        )
        for idx, h in enumerate(parsed_headings)
    ]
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
