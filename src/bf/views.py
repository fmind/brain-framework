"""Materialize an isolated, read-only standalone brain projection from a declared `views.<name>` allowlist."""

from __future__ import annotations

import errno
import hashlib
import os
import re
import stat
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

import yaml

from bf import config, engine, markdown, markdown_syntax, models, storage
from bf.models import Error, InputError, decode, encode
from bf.storage import Store, expand, memory_file

_MARKER_FILE = ".bf-view-export.json"
_MARKER_VERSION = 1
_MAX_MARKER_BYTES = 65536
_COPY_CHUNK = 1 << 20


def _reject_symlink_ancestors(target: Path) -> None:
    cur = Path(target.anchor) if target.is_absolute() else Path.cwd()
    parts = target.parts[1:] if target.is_absolute() else target.parts
    for part in parts:
        cur = cur / part
        try:
            info = cur.lstat()
        except FileNotFoundError:
            return
        except OSError as err:
            raise Error(f"{target}: cannot inspect path ({err.strerror or type(err).__name__})") from err
        if stat.S_ISLNK(info.st_mode):
            raise InputError(f"{target}: destination must not traverse or target a symlink")


def _validate_existing_dest_dir(dest_abs: Path) -> None:
    try:
        info = dest_abs.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise InputError(f"{dest_abs}: destination must be a real directory")
    if not any(dest_abs.iterdir()):
        return
    dest_store = Store(dest_abs)
    try:
        raw_marker = dest_store.read(_MARKER_FILE, _MAX_MARKER_BYTES)
    except (FileNotFoundError, Error, OSError) as err:
        raise InputError(f"{dest_abs}: refusing to overwrite non-empty directory without valid {_MARKER_FILE}") from err
    try:
        meta = decode(raw_marker, _MARKER_FILE, check_duplicates=False)
    except Error as err:
        raise InputError(f"{dest_abs}: invalid {_MARKER_FILE}") from err
    if not isinstance(meta, dict) or meta.get("bf_view_export") != _MARKER_VERSION:
        raise InputError(f"{dest_abs}: invalid {_MARKER_FILE}")


def _resolve_export_dest(store: Store, raw_dest: str) -> Path:
    cleaned = models.as_input(models.clean, raw_dest.strip(), "DEST")
    if not cleaned:
        raise InputError("DEST must be nonempty")
    candidate = expand(Path(cleaned))
    if ".." in candidate.parts:
        raise InputError("DEST must not contain '..' segments")
    if not candidate.is_absolute():
        candidate = Path.cwd() / candidate
    _reject_symlink_ancestors(candidate)
    dest_abs = candidate.resolve()
    root = store.root.resolve()
    if dest_abs == root or root.is_relative_to(dest_abs):
        raise InputError("DEST must not equal or enclose the source brain root")
    if dest_abs.is_relative_to(root):
        cache_root = root / ".bf" / "cache"
        if dest_abs == cache_root or not dest_abs.is_relative_to(cache_root):
            raise InputError("DEST inside source brain must live under .bf/cache/")
    _validate_existing_dest_dir(dest_abs)
    return dest_abs


def _scalar_attr_matches(key: str, val: Any, blocked: tuple[str, ...]) -> bool:
    norm = str(val).strip().lower()
    if norm in blocked:
        return True
    return key == "class" and any(tok in blocked for tok in norm.split())


def _attrs_match(attrs: Mapping[str, Any], exclude_attrs: Mapping[str, tuple[str, ...]]) -> bool:
    for key, blocked in exclude_attrs.items():
        if key not in attrs:
            continue
        raw_val = attrs[key]
        if raw_val is None:
            continue
        if isinstance(raw_val, (list, tuple, set)):
            if any(item is not None and _scalar_attr_matches(key, item, blocked) for item in raw_val):
                return True
        elif _scalar_attr_matches(key, raw_val, blocked):
            return True
    return False


def _token_has_excluded_attr(inline_tok: Any, path: str, exclude_attrs: Mapping[str, tuple[str, ...]]) -> bool:
    if (tail := markdown_syntax.inline_tail_attrs(inline_tok, path)) is not None and _attrs_match(tail, exclude_attrs):
        return True
    return any(_attrs_match(attrs, exclude_attrs) for attrs in markdown_syntax.inline_line_tail_attrs(inline_tok, path))


def _section_end_line(tokens: Sequence[Any], start_idx: int, level: int, total_lines: int) -> int:
    bq_depth = 0
    for tok in tokens[start_idx + 1 :]:
        if tok.type == "blockquote_open":
            bq_depth += 1
        elif tok.type == "blockquote_close":
            bq_depth = max(0, bq_depth - 1)
        elif tok.type == "heading_open" and bq_depth == 0 and int(tok.tag[1]) <= level and tok.map:
            return int(tok.map[0])
    return total_lines


def _merge_ranges(ranges: Sequence[tuple[int, int]]) -> list[tuple[int, int]]:
    if not ranges:
        return []
    ordered = sorted((s, e) for s, e in ranges if e > s)
    merged: list[tuple[int, int]] = []
    for start, end in ordered:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _tok_span(tok: Any) -> tuple[int, int] | None:
    return (int(tok.map[0]), int(tok.map[1])) if tok.map else None


def _heading_drop_span(
    tokens: Sequence[Any],
    idx: int,
    total: int,
    bq_depth: int,
    total_lines: int,
    path: str,
    exclude_attrs: Mapping[str, tuple[str, ...]],
) -> tuple[int, int] | None:
    tok = tokens[idx]
    inline_tok = tokens[idx + 1] if idx + 1 < total and tokens[idx + 1].type == "inline" else None
    if inline_tok is None or not _token_has_excluded_attr(inline_tok, path, exclude_attrs):
        return None
    start_ln = int(tok.map[0]) if tok.map else 0
    end_ln = (
        _section_end_line(tokens, idx, int(tok.tag[1]), total_lines)
        if bq_depth == 0
        else (int(tok.map[1]) if tok.map else start_ln + 1)
    )
    return (start_ln, end_ln)


def _collect_ast_drop_ranges(
    tokens: Sequence[Any], total_lines: int, path: str, exclude_attrs: Mapping[str, tuple[str, ...]]
) -> list[tuple[int, int]]:
    drop_ranges: list[tuple[int, int]] = []
    bq_depth = 0
    stacks: dict[str, list[tuple[int, int] | None]] = {"list_item": [], "tr": [], "paragraph": []}
    idx, total = 0, len(tokens)
    while idx < total:
        tok = tokens[idx]
        ttype = tok.type
        if ttype == "blockquote_open":
            bq_depth += 1
        elif ttype == "blockquote_close":
            bq_depth = max(0, bq_depth - 1)
        elif ttype.endswith("_open") and (key := ttype[:-5]) in stacks:
            stacks[key].append(_tok_span(tok))
        elif ttype.endswith("_close") and (key := ttype[:-6]) in stacks and stacks[key]:
            stacks[key].pop()
        elif ttype == "heading_open":
            if (
                h_span := _heading_drop_span(tokens, idx, total, bq_depth, total_lines, path, exclude_attrs)
            ) is not None:
                drop_ranges.append(h_span)
            idx += 2
        elif ttype == "inline" and _token_has_excluded_attr(tok, path, exclude_attrs):
            span = (
                (stacks["list_item"][-1] if stacks["list_item"] else None)
                or (stacks["tr"][-1] if stacks["tr"] else None)
                or (stacks["paragraph"][-1] if stacks["paragraph"] else None)
                or _tok_span(tok)
            )
            if span is not None:
                drop_ranges.append(span)
        idx += 1
    return drop_ranges


def _scrub_note_text(raw: str, exclude_attrs: Mapping[str, tuple[str, ...]], *, path: str = "note") -> str | None:
    if not exclude_attrs:
        return raw
    raw_bytes = raw.encode("utf-8")
    frontmatter, body = markdown_syntax.split_frontmatter(path, raw_bytes, parse_yaml=True)
    if _attrs_match(frontmatter, exclude_attrs):
        return None
    norm = raw.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    fm_prefix = norm[: len(norm) - len(body)]
    body_lines = body.split("\n")
    tokens = markdown_syntax.parse_tokens(body)
    drop_ranges = _collect_ast_drop_ranges(tokens, len(body_lines), path, exclude_attrs)
    code_ranges = [(int(t.map[0]), int(t.map[1])) for t in tokens if t.type in {"fence", "code_block"} and t.map]

    # Catch standalone non-fenced, non-code-block lines outside AST block inline spans (e.g., footnote lines).
    fence = ""
    for line_idx, line in enumerate(body_lines):
        fence, in_fence = markdown_syntax.step_fence(fence, line)
        if in_fence or any(s <= line_idx < e for s, e in code_ranges):
            continue
        attrs = markdown_syntax.parse_tail_attrs(line, path)
        if (
            attrs is not None
            and _attrs_match(attrs, exclude_attrs)
            and not any(s <= line_idx < e for s, e in drop_ranges)
        ):
            drop_ranges.append((line_idx, line_idx + 1))

    merged = _merge_ranges(drop_ranges)
    kept_lines: list[str] = []
    r_idx = 0
    for line_idx, line in enumerate(body_lines):
        while r_idx < len(merged) and line_idx >= merged[r_idx][1]:
            r_idx += 1
        if r_idx < len(merged) and merged[r_idx][0] <= line_idx < merged[r_idx][1]:
            continue
        kept_lines.append(line)
    collapsed = re.sub(r"\n{3,}", "\n\n", "\n".join(kept_lines)).rstrip("\n")
    scrubbed_body = f"{collapsed}\n" if collapsed else ""
    return f"{fm_prefix}{scrubbed_body}"


def _stream_export_memory(
    store: Store,
    stage_store: Store,
    rel_mem: str,
    exclude_attrs: Mapping[str, tuple[str, ...]],
) -> None:
    with stage_store.parent(rel_mem, create=True, dir_mode=0o700, durable=True) as (parent_fd, leaf):
        tmp_name = ".write-" + os.urandom(16).hex()
        out_fd = os.open(
            tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=parent_fd
        )
        try:
            with os.fdopen(out_fd, "wb") as out_fh:
                if not exclude_attrs:
                    total = 0
                    with store.open_for_reads(rel_mem) as (in_fd, _):
                        while chunk := os.read(in_fd, _COPY_CHUNK):
                            total += len(chunk)
                            if total > models.MAX_FILE:
                                raise Error(f"{rel_mem}: file exceeds {models.MAX_FILE} bytes")
                            out_fh.write(chunk)
                else:
                    for idx, raw_ln in enumerate(store.iter_lines(rel_mem, models.MAX_FILE), 1):
                        stripped = raw_ln.strip()
                        if not stripped:
                            continue
                        obj = decode(stripped, f"{rel_mem}:{idx}", check_duplicates=False)
                        if not isinstance(obj, dict):
                            raise Error(f"{rel_mem}:{idx}: invalid JSON record (expected object)")
                        attrs = obj.get("attributes")
                        if isinstance(attrs, Mapping) and _attrs_match(attrs, exclude_attrs):
                            continue
                        out_fh.write(stripped + b"\n")
                out_fh.flush()
                os.fsync(out_fh.fileno())
            os.replace(tmp_name, leaf, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
            os.fsync(parent_fd)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(tmp_name, dir_fd=parent_fd)


def _stat_sig(store: Store, rel: str) -> tuple[int, int] | None:
    try:
        info = store.stat(rel)
    except (FileNotFoundError, Error, OSError):
        return None
    return (info.st_size, info.st_mtime_ns)


def _export_fingerprint(
    cfg: config.Config,
    view: config.ViewSpec,
    note_paths: Sequence[str],
    src_names: Sequence[str],
    store: Store,
) -> str:
    payload = {
        "v": _MARKER_VERSION,
        "brain": cfg.name,
        "timezone": cfg.timezone,
        "view": view.name,
        "description": view.description,
        "notes": list(view.notes),
        "sources": list(view.sources),
        "search_exclude": sorted(set(cfg.search_exclude) & set(src_names)),
        "exclude_attrs": {k: list(v) for k, v in sorted(view.exclude_attrs.items())},
        "note_sigs": [(p, _stat_sig(store, p)) for p in note_paths],
        "mem_sigs": [(s, _stat_sig(store, memory_file(s))) for s in src_names],
    }
    return hashlib.sha256(encode(payload)).hexdigest()


def _render_export_bf_yaml(cfg: config.Config, view: config.ViewSpec, exported_sources: Sequence[str]) -> bytes:
    excl = set(cfg.search_exclude)
    doc: dict[str, Any] = {
        "version": models.FORMAT,
        "name": f"{cfg.name}-{view.name}"[:64].rstrip("-"),
        "description": view.description or f"Read-only exported view '{view.name}' from {cfg.name}.",
        "timezone": cfg.timezone,
    }
    if exported_sources:
        doc["sources"] = {src: ({"search": "exclude"} if src in excl else {}) for src in exported_sources}
    dumped = yaml.safe_dump(doc, sort_keys=False, allow_unicode=True)
    return dumped if isinstance(dumped, bytes) else str(dumped).encode("utf-8")


@contextmanager
def _export_lock(store: Store, dest_path: Path) -> Generator[None]:
    dest_key = hashlib.sha256(str(dest_path).encode("utf-8")).hexdigest()[:16]
    with storage.writer(
        store,
        wait=10.0,
        busy=f"another view export is active for {dest_path}",
        name=f"view-{dest_key}.lock",
        subdir="locks",
    ):
        yield


def _is_reusable(dest_path: Path, fingerprint: str) -> bool:
    try:
        dest_store = Store(dest_path)
        if not dest_store.exists(".bf/cache/index.sqlite3"):
            return False
        raw_marker = dest_store.read(_MARKER_FILE, _MAX_MARKER_BYTES)
        meta = decode(raw_marker, _MARKER_FILE, check_duplicates=False)
    except (FileNotFoundError, Error, OSError):
        return False
    return bool(
        isinstance(meta, dict)
        and meta.get("bf_view_export") == _MARKER_VERSION
        and meta.get("fingerprint") == fingerprint
    )


def _open_or_create_parent_private(parent: Path) -> int:
    fd = os.open(parent.anchor, storage.DIR_FLAGS)
    try:
        for part in parent.parts[1:]:
            try:
                os.mkdir(part, 0o700, dir_fd=fd)
                os.fsync(fd)
            except FileExistsError:
                pass
            try:
                child = os.open(part, storage.DIR_FLAGS, dir_fd=fd)
            except OSError as err:
                if err.errno == errno.ELOOP:
                    raise InputError(f"{parent}: destination must not traverse or target a symlink") from err
                raise Error(f"{parent}: cannot open destination parent ({err.strerror or type(err).__name__})") from err
            prev, fd = fd, child
            os.close(prev)
        return fd
    except BaseException:
        os.close(fd)
        raise


def _write_staged_export(
    store: Store,
    stage_store: Store,
    cfg: config.Config,
    view: config.ViewSpec,
    note_paths: Sequence[str],
    src_names: Sequence[str],
) -> int:
    stage_store.write("bf.yaml", _render_export_bf_yaml(cfg, view, src_names), mode=0o600, durable=True)
    exported_notes = 0
    for rel in note_paths:
        raw_txt = store.read(rel, models.MAX_NOTE).decode("utf-8")
        scrubbed = _scrub_note_text(raw_txt, view.exclude_attrs, path=rel)
        if scrubbed is None:
            continue
        stage_store.write(rel, scrubbed.encode("utf-8"), mode=0o600, dir_mode=0o700, durable=True)
        exported_notes += 1
    if src_names:
        stage_store.mkdir("memories", mode=0o700, durable=True)
        for src in src_names:
            _stream_export_memory(store, stage_store, memory_file(src), view.exclude_attrs)
    return exported_notes


def _swap_staged_dir(parent_fd: int, dest_path: Path, stage_name: str) -> None:
    leaf = dest_path.name
    _validate_existing_dest_dir(dest_path)
    backup_name = ""
    has_existing = False
    try:
        os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
        has_existing = True
    except FileNotFoundError:
        pass
    if has_existing:
        backup_name = f".bf-export-old-{os.urandom(8).hex()}"
        os.rename(leaf, backup_name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
    try:
        os.rename(stage_name, leaf, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
    except BaseException:
        if backup_name:
            with suppress(OSError):
                os.rename(backup_name, leaf, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        raise
    if backup_name:
        with suppress(OSError):
            storage.remove_tree_at(parent_fd, backup_name)
    os.fsync(parent_fd)


def _export_response(
    cfg: config.Config,
    view: config.ViewSpec,
    dest_path: Path,
    *,
    notes_n: int,
    sources_n: int,
    reused: bool,
    dry_run: bool,
) -> dict[str, Any]:
    return {
        "ok": True,
        "brain": cfg.name,
        "view": view.name,
        "dest": str(dest_path),
        "notes": notes_n,
        "sources": sources_n,
        "reused": reused,
        "dry_run": dry_run,
    }


def export_view(
    store: Store,
    view_name: str,
    dest: str,
    *,
    force: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Export a declared `views.<name>` allowlist as a standalone, scrubbed, indexed brain."""
    cfg = config.load(store)
    clean_name = models.as_input(models.clean, view_name.strip(), "VIEW")
    if (view := cfg.views.get(clean_name)) is None:
        raise InputError(f"unknown view {clean_name!r} in bf.yaml")
    dest_path = _resolve_export_dest(store, dest)

    note_paths = (
        sorted(
            p for p in markdown.authored_notes(store, folders=view.note_folders(), skipped=None) if view.allows_note(p)
        )
        if view.notes
        else []
    )
    src_names = sorted(src for src in view.sources if store.exists(memory_file(src)))
    fingerprint = _export_fingerprint(cfg, view, note_paths, src_names, store)
    reused = (not force) and _is_reusable(dest_path, fingerprint)

    if dry_run or reused:
        return _export_response(
            cfg, view, dest_path, notes_n=len(note_paths), sources_n=len(src_names), reused=reused, dry_run=dry_run
        )

    with _export_lock(store, dest_path):
        if (not force) and _is_reusable(dest_path, fingerprint):
            return _export_response(
                cfg, view, dest_path, notes_n=len(note_paths), sources_n=len(src_names), reused=True, dry_run=False
            )
        parent_fd = _open_or_create_parent_private(dest_path.parent)
        stage_name = f".bf-export-{os.urandom(8).hex()}"
        stage_created = False
        try:
            os.mkdir(stage_name, 0o700, dir_fd=parent_fd)
            stage_created = True
            stage_store = Store(dest_path.parent / stage_name)
            exported_notes = _write_staged_export(store, stage_store, cfg, view, note_paths, src_names)
            build_res = engine.build(stage_store)
            if not build_res.get("ok") or build_res.get("index_warning"):
                detail = str(
                    build_res.get("index_warning") or "; ".join(build_res.get("problems") or ()) or "build failed"
                )
                raise Error(f"view export build failed: {detail}")
            marker_doc = {
                "bf_view_export": _MARKER_VERSION,
                "source_brain": cfg.name,
                "view": view.name,
                "fingerprint": fingerprint,
            }
            stage_store.write(_MARKER_FILE, encode(marker_doc), mode=0o600, durable=True)
            _swap_staged_dir(parent_fd, dest_path, stage_name)
            stage_created = False
        finally:
            if stage_created:
                with suppress(OSError):
                    storage.remove_tree_at(parent_fd, stage_name)
            os.close(parent_fd)

    return _export_response(
        cfg, view, dest_path, notes_n=exported_notes, sources_n=len(src_names), reused=False, dry_run=False
    )
