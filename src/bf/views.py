"""Materialize an isolated, read-only standalone brain projection from a declared `views.<name>` allowlist."""

from __future__ import annotations

import fcntl
import hashlib
import os
import re
import stat
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

import yaml

from bf import config, engine, markdown, markdown_syntax, models
from bf.models import NOTE_DIRS, Error, InputError, decode, encode
from bf.storage import Store, expand, memory_file, private_dir

_MARKER_FILE = ".bf-view-export.json"
_MARKER_VERSION = 1
_ATX_HEADING_RE = re.compile(r"^(#{1,6})\s+")
_MAX_EXPORT_MEM_BYTES = 64 << 20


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


def _resolve_export_dest(store: Store, raw_dest: str) -> Path:
    cleaned = models.as_input(models.clean, raw_dest.strip(), "DEST")
    if not cleaned:
        raise InputError("DEST must be nonempty")
    candidate = expand(Path(cleaned))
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
    if dest_abs.exists():
        info = dest_abs.lstat()
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise InputError(f"{dest_abs}: destination must be a real directory")
        entries = list(dest_abs.iterdir())
        if entries:
            marker = dest_abs / _MARKER_FILE
            if not marker.exists() or marker.is_symlink() or not marker.is_file():
                raise InputError(f"{dest_abs}: refusing to overwrite non-empty directory without {_MARKER_FILE}")
            try:
                meta = decode(marker.read_bytes(), _MARKER_FILE, check_duplicates=False)
            except (Error, OSError) as err:
                raise InputError(f"{dest_abs}: invalid {_MARKER_FILE}") from err
            if not isinstance(meta, dict) or meta.get("bf_view_export") != _MARKER_VERSION:
                raise InputError(f"{dest_abs}: invalid {_MARKER_FILE}")
    return dest_abs


def _attrs_match(attrs: Mapping[str, Any], exclude_attrs: Mapping[str, tuple[str, ...]]) -> bool:
    for key, blocked in exclude_attrs.items():
        if key not in attrs:
            continue
        raw_val = attrs[key]
        if raw_val is None:
            continue
        norm = str(raw_val).strip().lower()
        if norm in blocked:
            return True
    return False


def _line_has_excluded_attr(line: str, exclude_attrs: Mapping[str, tuple[str, ...]]) -> bool:
    attrs = markdown_syntax.parse_tail_attrs(line, "note")
    return attrs is not None and _attrs_match(attrs, exclude_attrs)


def _scrub_note_text(raw: str, exclude_attrs: Mapping[str, tuple[str, ...]]) -> str:
    if not exclude_attrs:
        return raw
    lines = raw.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: list[str] = []
    fence = ""
    skip_level: int | None = None
    for line in lines:
        fence, in_fence = markdown_syntax.step_fence(fence, line)
        if in_fence:
            if skip_level is None:
                out.append(line)
            continue
        if h_match := _ATX_HEADING_RE.match(line):
            level = len(h_match.group(1))
            if skip_level is not None and level <= skip_level:
                skip_level = None
            if skip_level is None and _line_has_excluded_attr(line, exclude_attrs):
                skip_level = level
                continue
        if skip_level is not None:
            continue
        if _line_has_excluded_attr(line, exclude_attrs):
            continue
        out.append(line)
    collapsed = re.sub(r"\n{3,}", "\n\n", "\n".join(out)).rstrip("\n")
    return f"{collapsed}\n" if collapsed else ""


def _filter_memory_jsonl(raw: bytes, exclude_attrs: Mapping[str, tuple[str, ...]]) -> bytes:
    if not exclude_attrs:
        return raw
    kept: list[bytes] = []
    for raw_ln in raw.split(b"\n"):
        stripped = raw_ln.strip()
        if not stripped:
            continue
        try:
            obj = decode(stripped, "memory", check_duplicates=False)
        except Error:
            continue
        if not isinstance(obj, dict):
            continue
        attrs = obj.get("attributes")
        if isinstance(attrs, Mapping) and _attrs_match(attrs, exclude_attrs):
            continue
        kept.append(stripped + b"\n")
    return b"".join(kept)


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
        "exclude_attrs": {k: list(v) for k, v in sorted(view.exclude_attrs.items())},
        "note_sigs": [(p, _stat_sig(store, p)) for p in note_paths],
        "mem_sigs": [(s, _stat_sig(store, memory_file(s))) for s in src_names],
    }
    return hashlib.sha256(encode(payload)).hexdigest()


def _render_export_bf_yaml(cfg: config.Config, view: config.ViewSpec, exported_sources: Sequence[str]) -> bytes:
    doc: dict[str, Any] = {
        "version": models.FORMAT,
        "name": f"{cfg.name}-{view.name}"[:64].rstrip("-"),
        "description": view.description or f"Read-only exported view '{view.name}' from {cfg.name}.",
        "timezone": cfg.timezone,
    }
    if exported_sources:
        doc["sources"] = {src: {} for src in exported_sources}
    return yaml.safe_dump(doc, sort_keys=False, allow_unicode=True).encode("utf-8")


@contextmanager
def _export_lock(store: Store, view_name: str) -> Generator[None]:
    locks = private_dir(store, ".bf", "locks", create=True)
    lock_path = locks.root / f"view-{view_name}.lock"
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        with suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _prune_stale_under(base: Path, expected_rels: set[str]) -> None:
    if not base.is_dir():
        return
    for item in list(base.rglob("*")):
        if not item.is_file() or item.is_symlink():
            continue
        rel = item.relative_to(base).as_posix()
        if rel not in expected_rels:
            with suppress(OSError):
                item.unlink(missing_ok=True)


def _is_reusable(dest_path: Path, fingerprint: str) -> bool:
    marker = dest_path / _MARKER_FILE
    cache_db = dest_path / ".bf" / "cache" / "index.sqlite3"
    if not marker.is_file() or marker.is_symlink() or not cache_db.is_file():
        return False
    try:
        meta = decode(marker.read_bytes(), _MARKER_FILE, check_duplicates=False)
    except (Error, OSError):
        return False
    return (
        isinstance(meta, dict)
        and meta.get("bf_view_export") == _MARKER_VERSION
        and meta.get("fingerprint") == fingerprint
    )


def _write_exported_files(
    store: Store,
    dest_store: Store,
    cfg: config.Config,
    view: config.ViewSpec,
    note_paths: Sequence[str],
    src_names: Sequence[str],
) -> None:
    dest_path = dest_store.root
    dest_path.mkdir(parents=True, exist_ok=True)
    dest_path.chmod(0o700)
    dest_store.write("bf.yaml", _render_export_bf_yaml(cfg, view, src_names), mode=0o600, durable=True)

    expected_notes = set(note_paths)
    for rel in note_paths:
        raw_txt = store.read(rel, models.MAX_NOTE).decode("utf-8")
        scrubbed = _scrub_note_text(raw_txt, view.exclude_attrs)
        parent = dest_path / Path(rel).parent
        parent.mkdir(parents=True, exist_ok=True)
        parent.chmod(0o700)
        dest_store.write(rel, scrubbed.encode("utf-8"), mode=0o600, durable=True)
    for folder in NOTE_DIRS:
        expected_in = {r.removeprefix(f"{folder}/") for r in expected_notes if r.startswith(f"{folder}/")}
        _prune_stale_under(dest_path / folder, expected_in)

    mem_dir = dest_path / "memories"
    mem_dir.mkdir(parents=True, exist_ok=True)
    mem_dir.chmod(0o700)
    expected_mems = {"_notes.jsonl"}
    for src in src_names:
        rel_mem = memory_file(src)
        raw_bytes = store.read(rel_mem, _MAX_EXPORT_MEM_BYTES)
        filtered = _filter_memory_jsonl(raw_bytes, view.exclude_attrs)
        dest_store.write(rel_mem, filtered, mode=0o600, durable=True)
        expected_mems.add(f"{src}.jsonl")
    _prune_stale_under(mem_dir, expected_mems)


def export_view(
    store: Store,
    view_name: str,
    dest: str,
    *,
    force: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Export a declared `views.<name>` allowlist as a standalone, scrubbed, indexed `version: 22` brain."""
    cfg = config.load(store)
    clean_name = models.as_input(models.clean, view_name.strip(), "VIEW")
    if (view := cfg.views.get(clean_name)) is None:
        raise InputError(f"unknown view {clean_name!r} in bf.yaml")
    dest_path = _resolve_export_dest(store, dest)

    note_paths = (
        sorted(
            p for p in markdown.authored_notes(store, folders=view.note_folders(), skipped=[]) if view.allows_note(p)
        )
        if view.notes
        else []
    )
    src_names = sorted(src for src in view.sources if store.exists(memory_file(src)))
    fingerprint = _export_fingerprint(cfg, view, note_paths, src_names, store)
    reused = (not force) and _is_reusable(dest_path, fingerprint)

    if dry_run or reused:
        return {
            "ok": True,
            "brain": cfg.name,
            "view": view.name,
            "dest": str(dest_path),
            "notes": len(note_paths),
            "sources": len(src_names),
            "reused": reused,
            "dry_run": dry_run,
        }

    with _export_lock(store, view.name):
        dest_path.mkdir(parents=True, exist_ok=True)
        dest_path.chmod(0o700)
        dest_store = Store(dest_path)
        _write_exported_files(store, dest_store, cfg, view, note_paths, src_names)
        engine.build(dest_store)
        marker_doc = {
            "bf_view_export": _MARKER_VERSION,
            "source_brain": cfg.name,
            "view": view.name,
            "fingerprint": fingerprint,
        }
        dest_store.write(_MARKER_FILE, encode(marker_doc), mode=0o600, durable=True)

    return {
        "ok": True,
        "brain": cfg.name,
        "view": view.name,
        "dest": str(dest_path),
        "notes": len(note_paths),
        "sources": len(src_names),
        "reused": False,
        "dry_run": False,
    }
