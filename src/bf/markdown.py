"""CommonMark compiler (`markdown-it-py`) turning Markdown notes into uniform JSON records (`kind: 'note'`)."""

from __future__ import annotations

import re
import stat
from collections.abc import Iterable, Mapping, Sequence
from pathlib import PurePosixPath
from typing import Any

from bf import models, refs
from bf.markdown_syntax import (
    ParsedHeading,
    parse_body,
    split_frontmatter,
    step_fence,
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
    "compile_note_meta",
    "compile_note_outline",
    "compile_note_section",
    "compile_note_shallow",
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
        "resource",
        "license",
        "sources",
        "generated",
        "verified",
        "description",
        "links",
        "headings",
        "tasks",
        "created",
        "updated",
        "url",
    )
)
_HEADING_TAIL_ATTR = re.compile(r"\s+\{:?[^{}\r\n]+\}\s*$")
_ATX_H1 = re.compile(r"^ {0,3}#(?:[ \t]+(.*?))?[ \t]*$")
_SETEXT_H1 = re.compile(r"^ {0,3}=+[ \t]*$")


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


def _attach_okf_read_meta(target: dict[str, Any], comp: Mapping[str, Any]) -> None:
    for key in ("status", "superseded_by", "resource", "updated", "created"):
        if val := comp.get(key):
            target[key] = val
    if not comp.get("updated") and isinstance(gen := comp.get("generated"), Mapping) and (gen_at := gen.get("at")):
        target["generated"] = str(gen_at)
    if trust := models.derive_okf_trust(comp):
        target["trust"] = trust


def _build_subheadings(
    lines: Sequence[str], parsed_headings: Sequence[ParsedHeading], indices: Sequence[int]
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for idx in indices:
        h = parsed_headings[idx]
        m = _text_metrics(_slice_section(lines, h.start_line, _heading_end_line(parsed_headings, idx, len(lines))))
        out.append(h.to_dict(lines=m[0], bytes=m[1]))
    return out


def _section_from_parsed(
    ref: str, body: str, parsed_headings: list[ParsedHeading], anchor: str, *, shallow: bool = False
) -> dict[str, Any]:
    target_idx = next((i for i, h in enumerate(parsed_headings) if h.id == anchor), None)
    if target_idx is None:
        raise Error(f"{ref}: missing anchor #{anchor}")
    target = parsed_headings[target_idx]
    lines = _body_lines(body)
    end_line = _heading_end_line(parsed_headings, target_idx, len(lines))
    if not shallow:
        return {
            "anchor": anchor,
            "heading": target.to_dict(),
            "text": _slice_section(lines, target.start_line, end_line),
        }
    child_idxs = [i for i in range(target_idx + 1, len(parsed_headings)) if parsed_headings[i].start_line < end_line]
    slice_end = parsed_headings[child_idxs[0]].start_line if child_idxs else end_line
    return {
        "anchor": anchor,
        "heading": target.to_dict(),
        "text": _slice_section(lines, target.start_line, slice_end),
        "shallow": True,
        "subheadings": _build_subheadings(lines, parsed_headings, child_idxs),
    }


def _normalize_attribution(path: str, raw: object, label: str) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise Error(f"{path}: {label} must be an object with 'by' and 'at'")
    by, at = raw.get("by"), raw.get("at")
    if not isinstance(by, str) or not by.strip():
        raise Error(f"{path}: {label}.by must be a non-empty string")
    if not isinstance(at, str) or not at.strip():
        raise Error(f"{path}: {label}.at must be an ISO date or timestamp")
    return {
        **raw,
        "by": clean(by.strip(), f"{path}: {label}.by"),
        "at": normalize_iso_date_or_time(at, f"{path}: {label}.at"),
    }


def _reject_legacy_fm_ids(path: str, fm: dict[str, Any]) -> None:
    if isinstance(ent := fm.get("entity"), str):
        refs.reject_bf_uri(ent, f"{path}: entity")
    if isinstance(aliases := fm.get("aliases"), list):
        for al in aliases:
            if isinstance(al, str):
                refs.reject_bf_uri(al, f"{path}: aliases")


def _normalize_frontmatter_fields(path: str, fm: dict[str, Any]) -> None:
    _reject_legacy_fm_ids(path, fm)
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
    if "license" in fm and fm["license"] is not None:
        if not isinstance(lic := fm["license"], str) or not lic.strip():
            raise Error(f"{path}: license must be a non-empty string")
        fm["license"] = clean(lic.strip(), f"{path}: license")
    if "generated" in fm and fm["generated"] is not None:
        fm["generated"] = _normalize_attribution(path, fm["generated"], "generated")
    if "verified" in fm and fm["verified"] is not None:
        if not isinstance(ver := fm["verified"], list) or len(ver) > 200:
            raise Error(f"{path}: verified must be a list of attribution objects")
        fm["verified"] = [_normalize_attribution(path, item, f"verified[{i}]") for i, item in enumerate(ver)]


def _parse_fm_path(
    path: str, target: str, brain_name: str, rel: str, sibling_roots: Mapping[str, str] | None
) -> tuple[str, dict[str, Any]]:
    parsed = refs.parse_link(
        path,
        target,
        brain_name,
        section="",
        attr_meta={"rel": rel},
        relative_base=True,
        allow_root_slash=True,
        allow_brain_root_unprefixed=True,
        sibling_roots=sibling_roots,
    )
    norm = f"{parsed['to']}#{parsed['anchor']}" if parsed["anchor"] else str(parsed["to"])
    return norm, parsed


def _normalize_superseded_by(
    path: str, raw: object, brain_name: str, sibling_roots: Mapping[str, str] | None
) -> tuple[str, dict[str, Any]] | None:
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str) or not (target := raw.strip()):
        raise Error(f"{path}: superseded_by must be a non-empty note path")
    norm, parsed = _parse_fm_path(path, target, brain_name, "superseded-by", sibling_roots)
    is_valid_target = parsed["kind"] == "brain" or (
        parsed["kind"] == "note" and note_role(str(parsed["to"])) is not None
    )
    if not is_valid_target:
        raise Error(f"{path}: superseded_by must target a note under concepts/, projects/, or actions/")
    if parsed["kind"] == "note" and parsed["to"] == path:
        raise Error(f"{path}: superseded_by cannot point to itself")
    return norm, parsed


def _normalize_resource(
    path: str, raw: object, brain_name: str, sibling_roots: Mapping[str, str] | None
) -> tuple[str, dict[str, Any]] | None:
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str) or not (target := raw.strip()):
        raise Error(f"{path}: resource must be a non-empty URL, path, or <source>:<id>")
    return _parse_fm_path(path, target, brain_name, "resource", sibling_roots)


def _normalize_one_source(
    lbl: str,
    item: object,
    seen_ids: set[str],
    path: str,
    brain_name: str,
    sibling_roots: Mapping[str, str] | None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    if not isinstance(item, dict) or not item:
        raise Error(f"{lbl} must be a non-empty object")
    out = dict(item)
    if "id" in out and out["id"] is not None:
        if not isinstance(sid := out["id"], str) or not sid.strip():
            raise Error(f"{lbl}.id must be a non-empty string")
        sid = clean(sid.strip(), f"{lbl}.id")
        if sid in seen_ids:
            raise Error(f"{lbl}.id duplicate source id {sid!r}")
        seen_ids.add(sid)
        out["id"] = sid
    for skey in ("title", "author"):
        if skey in out and out[skey] is not None and not isinstance(out[skey], str):
            raise Error(f"{lbl}.{skey} must be a string")
    if "last_modified" in out and out["last_modified"] is not None:
        if not isinstance(lm := out["last_modified"], str) or not lm.strip():
            raise Error(f"{lbl}.last_modified must be an ISO date or timestamp")
        out["last_modified"] = normalize_iso_date_or_time(lm, f"{lbl}.last_modified")
    parsed: dict[str, Any] | None = None
    if "resource" in out and out["resource"] is not None:
        if not isinstance(res := out["resource"], str) or not res.strip():
            raise Error(f"{lbl}.resource must be a non-empty URL, path, or <source>:<id>")
        norm_res, parsed = _parse_fm_path(path, res.strip(), brain_name, "cites", sibling_roots)
        out["resource"] = norm_res
    return out, parsed


def _normalize_sources(
    path: str, raw: object, brain_name: str, sibling_roots: Mapping[str, str] | None
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if raw is None:
        return [], []
    if not isinstance(raw, list) or len(raw) > 500:
        raise Error(f"{path}: sources must be a list of provenance objects (max 500)")
    norm_sources: list[dict[str, Any]] = []
    src_links: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for idx, item in enumerate(raw):
        out, parsed = _normalize_one_source(f"{path}: sources[{idx}]", item, seen_ids, path, brain_name, sibling_roots)
        norm_sources.append(out)
        if parsed is not None:
            src_links.append(parsed)
    return norm_sources, src_links


def _unpack_fm_link_obj(path: str, item: dict[str, Any], bad_fm: str) -> tuple[str, dict[str, str], str]:
    if not (set(item) <= {"to", "rel", "meta"} and isinstance(to_s := item.get("to"), str)):
        raise Error(bad_fm)
    raw_meta = item.get("meta", {})
    if not isinstance(raw_meta, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in raw_meta.items()
    ):
        raise Error(bad_fm)
    meta: dict[str, str] = {str(k): str(v) for k, v in raw_meta.items()}
    if "rel" in item and item["rel"] is not None:
        if not isinstance(rel_s := item["rel"], str) or not rel_s.strip():
            raise Error(bad_fm)
        rel_clean = rel_s.strip()
        if "rel" in meta and meta["rel"] != rel_clean:
            raise Error(f"{path}: conflicting link rel {rel_clean!r} vs meta.rel {meta['rel']!r}")
        meta["rel"] = rel_clean
    return str(to_s), meta, ""


def _parse_frontmatter_links(path: str, fm_links: object) -> list[tuple[str, dict[str, str], str]]:
    if fm_links is None:
        return []
    bad_fm = f"{path}: frontmatter links must be a list of link targets or {{to, rel?, meta?}} objects"
    if not isinstance(fm_links, list):
        raise Error(bad_fm)
    specs: list[tuple[str, dict[str, str], str]] = []
    for item in fm_links:
        if isinstance(item, str):
            specs.append((item, {}, ""))
        elif isinstance(item, dict):
            specs.append(_unpack_fm_link_obj(path, item, bad_fm))
        else:
            raise Error(bad_fm)
    return specs


def _scan_h1_title(body: str) -> str:
    lines = _body_lines(body)
    fence = ""
    prev = ""
    for line in lines:
        fence, in_fence = step_fence(fence, line)
        if in_fence:
            prev = ""
            continue
        if prev.strip() and _SETEXT_H1.match(line):
            return _HEADING_TAIL_ATTR.sub("", prev.strip()).strip()
        if line.lstrip().startswith("#") and not line.lstrip().startswith("##") and (m := _ATX_H1.match(line)):
            raw_t = (m.group(1) or "").strip()
            raw_t = re.sub(r"[ \t]+#+\s*$", "", raw_t)
            return _HEADING_TAIL_ATTR.sub("", raw_t).strip()
        prev = line
    return ""


def _normalize_note_frontmatter(
    path: str,
    fm: dict[str, Any],
    *,
    brain_name: str,
    sibling_roots: Mapping[str, str] | None,
) -> tuple[str | None, list[dict[str, Any]], list[tuple[str, dict[str, str], str]], int]:
    if (fm_title := fm.pop("title", None)) is not None and not isinstance(fm_title, str):
        raise Error(f"{path}: title must be a string")
    tags = refs.normalize_tags(fm.pop("tags"), path) if "tags" in fm and fm["tags"] is not None else []
    fm["tags"] = tags
    _normalize_frontmatter_fields(path, fm)
    extra_links: list[dict[str, Any]] = []
    if (
        superseded := _normalize_superseded_by(path, fm.pop("superseded_by", None), brain_name, sibling_roots)
    ) is not None:
        fm["superseded_by"] = superseded[0]
        extra_links.append(superseded[1])
    if (resource := _normalize_resource(path, fm.pop("resource", None), brain_name, sibling_roots)) is not None:
        fm["resource"] = resource[0]
        extra_links.append(resource[1])
    sources, src_links = _normalize_sources(path, fm.pop("sources", None), brain_name, sibling_roots)
    if sources:
        fm["sources"] = sources
        extra_links.extend(src_links)
    fm_specs = _parse_frontmatter_links(path, fm.pop("links", None))
    return (fm_title.strip() if isinstance(fm_title, str) else None), extra_links, fm_specs, len(sources)


def compile_note_for_check(
    path: str,
    data: bytes,
    *,
    brain_name: str,
    collect_citations: bool = False,
    sibling_roots: Mapping[str, str] | None = None,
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
    fm_title, extra_links, fm_specs, _ = _normalize_note_frontmatter(
        path, fm, brain_name=brain_name, sibling_roots=sibling_roots
    )
    stem = (PurePosixPath(path).parent.name if is_bundle else PurePosixPath(path).stem).replace("-", " ")
    h1_title = next((h.title for h in parsed_headings if h.level == 1 and h.title.strip()), stem)
    title = clean((fm_title or "") or h1_title, f"{path}: title")

    links: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()
    for lk in extra_links:
        refs.add_link(seen, links, lk)
    for target, link_meta, sec in fm_specs:
        parsed = refs.parse_link(
            path,
            target,
            brain_name,
            section=sec,
            attr_meta=link_meta,
            relative_base=True,
            allow_root_slash=True,
            allow_brain_root_unprefixed=True,
            sibling_roots=sibling_roots,
        )
        refs.add_link(seen, links, parsed)
    for target, link_meta, sec in raw_links:
        parsed = refs.parse_link(
            path,
            target,
            brain_name,
            section=sec,
            attr_meta=link_meta,
            relative_base=True,
            allow_root_slash=False,
            allow_brain_root_unprefixed=False,
            sibling_roots=sibling_roots,
        )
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
    merged = {**fm, **base, **comp, "sha256": digest(data)}
    sanitized = sanitize_record_strings(merged)
    compiled = {k: v for k, v in sanitized.items() if not (k in _OMIT_OPT and v in ("", {}, [], None))}
    encode(compiled)
    return compiled, body, parsed_headings, citations


def compile_note(
    path: str, data: bytes, *, brain_name: str, sibling_roots: Mapping[str, str] | None = None
) -> dict[str, Any]:
    """Compile a Markdown note into a sanitized, schema-ready JSON record (`kind: 'note'`)."""
    return compile_note_for_check(path, data, brain_name=brain_name, sibling_roots=sibling_roots)[0]


def compile_note_meta(
    path: str, data: bytes, *, brain_name: str, sibling_roots: Mapping[str, str] | None = None
) -> dict[str, Any]:
    """Parse frontmatter metadata and file byte size without walking the Markdown body AST."""
    if (role := note_role(path)) is None:
        raise Error(f"{path}: not an authored note path")
    _, is_bundle = role
    frontmatter, body = split_frontmatter(path, data, parse_yaml=True)
    fm = sanitize_record_strings(frontmatter)
    if forbidden := sorted(_RESERVED_FM & fm.keys()):
        raise Error(f"{path}: frontmatter cannot override computed field {', '.join(forbidden)}")
    fm_title, _, fm_specs, sources_n = _normalize_note_frontmatter(
        path, fm, brain_name=brain_name, sibling_roots=sibling_roots
    )
    stem = (PurePosixPath(path).parent.name if is_bundle else PurePosixPath(path).stem).replace("-", " ")
    title = clean((fm_title or "") or _scan_h1_title(body) or stem, f"{path}: title")
    meta: dict[str, Any] = {k: v for k, v in fm.items() if k != "sources" and v not in ("", {}, [], None)}
    if fm_specs:
        meta["frontmatter_links_count"] = len(fm_specs)
    if sources_n:
        meta["sources_count"] = sources_n
    if trust := models.derive_okf_trust(fm):
        meta["trust"] = trust
    encode(meta)
    return {"target_kind": "note", "title": title, "bytes": len(data), "metadata": meta}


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


def compile_note_text_view(
    path: str, data: bytes, *, brain_name: str, sibling_roots: Mapping[str, str] | None = None
) -> tuple[dict[str, Any], str, list[str]]:
    """Compile a note once and return `(record, sanitized_markdown_body, frontmatter_link_targets)`."""
    comp, body, _, _ = compile_note_for_check(path, data, brain_name=brain_name, sibling_roots=sibling_roots)
    fm_links = [
        str(lk["to"])
        for lk in (comp.get("links") or ())
        if isinstance(lk, dict) and not lk.get("section") and isinstance(lk.get("to"), str)
    ]
    return comp, strip_unsafe_text(body).strip(), fm_links


def compile_note_shallow(
    path: str, data: bytes, *, brain_name: str, sibling_roots: Mapping[str, str] | None = None
) -> tuple[dict[str, Any], str, list[str], list[dict[str, Any]]]:
    """Compile a note stopping body text at the first child subheading (level >= 2, or first heading if no H1)."""
    comp, body, parsed_headings, _ = compile_note_for_check(
        path, data, brain_name=brain_name, sibling_roots=sibling_roots
    )
    fm_links = [
        str(lk["to"])
        for lk in (comp.get("links") or ())
        if isinstance(lk, dict) and not lk.get("section") and isinstance(lk.get("to"), str)
    ]
    lines = _body_lines(body)
    split_idx = next((i for i, h in enumerate(parsed_headings) if h.level >= 2), None)
    if split_idx is None:
        return comp, strip_unsafe_text(body).strip(), fm_links, []
    shallow_body = _slice_section(lines, 0, parsed_headings[split_idx].start_line)
    subheadings = _build_subheadings(lines, parsed_headings, range(split_idx, len(parsed_headings)))
    return comp, shallow_body, fm_links, subheadings


def compile_note_section(
    path: str,
    data: bytes,
    anchor: str,
    *,
    brain_name: str,
    sibling_roots: Mapping[str, str] | None = None,
    shallow: bool = False,
) -> dict[str, Any]:
    """Validate and extract `#anchor` from an authored Markdown note in a single frontmatter + AST pass."""
    comp, body, parsed_headings, _ = compile_note_for_check(
        path, data, brain_name=brain_name, sibling_roots=sibling_roots
    )
    sec = _section_from_parsed(path, body, parsed_headings, anchor, shallow=shallow)
    _attach_okf_read_meta(sec, comp)
    return sec


OUTLINE_META_KEYS = (
    "type",
    "status",
    "superseded_by",
    "resource",
    "created",
    "updated",
    "stale_after",
    "entity",
    "description",
    "tags",
    "aliases",
    "url",
)


def outline_headings_from_body(body: str, parsed_headings: Sequence[ParsedHeading]) -> list[dict[str, Any]]:
    """Build outline heading dicts (with per-section `lines` and `bytes`) from a Markdown body and parsed headings."""
    if not parsed_headings:
        return []
    return _build_subheadings(_body_lines(body), parsed_headings, range(len(parsed_headings)))


def compile_note_outline(
    path: str, data: bytes, *, brain_name: str, sibling_roots: Mapping[str, str] | None = None
) -> dict[str, Any]:
    """Compile metadata, heading outline with per-section line/byte sizes, and link/task counts without body text."""
    comp, body, parsed_headings, _ = compile_note_for_check(
        path, data, brain_name=brain_name, sibling_roots=sibling_roots
    )
    lines = _body_lines(body)
    total_lines, total_bytes = _text_metrics(strip_unsafe_text(body).strip())
    outline_headings = _build_subheadings(lines, parsed_headings, range(len(parsed_headings)))
    tasks = comp.get("tasks") or ()
    open_tasks = sum(1 for t in tasks if isinstance(t, dict) and not t.get("done"))
    extra: dict[str, Any] = {}
    if not comp.get("updated") and isinstance(gen := comp.get("generated"), Mapping) and (gen_at := gen.get("at")):
        extra["generated"] = str(gen_at)
    if trust := models.derive_okf_trust(comp):
        extra["trust"] = trust
    return {
        "target_kind": "note",
        "title": comp["title"],
        **{k: comp[k] for k in OUTLINE_META_KEYS if comp.get(k)},
        **extra,
        "lines": total_lines,
        "bytes": total_bytes,
        "headings": outline_headings,
        "links_count": len(comp.get("links") or ()),
        "open_tasks": open_tasks,
    }
