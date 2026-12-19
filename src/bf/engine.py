"""Brain write lifecycle: safe initialization (`bf init`) and incremental note compilation (`bf build`)."""

from __future__ import annotations

import errno
import json
import os
import re
from collections.abc import Callable, Iterable, Mapping
from contextlib import closing, nullcontext, suppress
from dataclasses import dataclass, field
from datetime import datetime
from importlib import resources
from pathlib import Path
from typing import Any

from bf import __version__, config, events, index, index_sync, markdown, models, schemas
from bf.markdown import authored_notes
from bf.models import DEFAULT_NOTES, FORMAT, NOTES_FILE, Error, InputError, digest, encode
from bf.storage import DIR_FLAGS, Store, expand, iter_jsonl, private_dir, valid_memory_sources, writer


@dataclass
class _BuildAccum:
    existing: dict[str, tuple[bytes, str]]
    existing_order: list[str]
    existing_clean: bool
    has_notes_file: bool
    desired: dict[str, bytes] = field(default_factory=dict)
    failed_mtimes: list[int] = field(default_factory=list)
    note_count: int = 0
    written: int = 0
    reused: int = 0


def _starter_bf_yaml(name: str, description: str) -> bytes:
    header = "# yaml-language-server: $schema=https://fmind.github.io/brain-framework/bf.schema.json\n"
    name_json = json.dumps(name, ensure_ascii=False)
    desc_json = json.dumps(description, ensure_ascii=False)
    return f"{header}version: {FORMAT}\nname: {name_json}\ndescription: {desc_json}\nloops: {{}}\n".encode()


def _validate_init_meta(exp: Path, name: str, description: str) -> tuple[str, str]:
    resolved_name = exp.resolve().name if exp.name in {"", ".", ".."} else exp.name
    slug = re.sub(r"-{2,}", "-", re.sub(r"[^a-z0-9-]+", "-", resolved_name.lower()).strip("-"))
    default_name = (f"brain-{slug}" if slug and not slug[0].isalpha() else (slug or "brain"))[:64].rstrip("-")
    brain_name = name or default_name
    if not models.NAME_RE.fullmatch(brain_name):
        raise InputError("brain name must start with a lowercase letter and use lowercase letters, digits, hyphens")
    try:
        stripped = description.strip()
        desc = models.clean_text(stripped, "description") if stripped else "Local-first knowledge brain."
        if len(desc) > 1024:
            raise Error("description exceeds 1024 characters")
    except Error as err:
        raise InputError(str(err)) from err
    return brain_name, desc


def _create_empty_brain_dir(exp: Path, target: Path) -> Store:
    if exp.parent != exp:
        exp.parent.mkdir(parents=True, mode=0o755, exist_ok=True)
    try:
        exp.mkdir(mode=0o755, exist_ok=False)
    except FileExistsError:
        pass
    except OSError as err:
        raise Error(f"{target}: cannot create directory ({err.strerror or type(err).__name__})") from err
    try:
        dir_fd = os.open(exp, DIR_FLAGS)
    except OSError as err:
        if err.errno in {errno.ELOOP, errno.ENOTDIR}:
            raise Error(f"{target}: destination exists and is not a real directory") from err
        raise Error(f"{target}: cannot open destination directory") from err
    try:
        info = os.fstat(dir_fd)
        if info.st_uid != os.geteuid():
            raise Error(f"{target}: directory must be owned by you")
        with os.scandir(dir_fd) as it:
            if any(True for _ in it):
                raise Error(f"{target}: directory is not empty; pass a new or empty folder")
        store = Store(exp)
        post = store.root.lstat()
        if (post.st_dev, post.st_ino) != (info.st_dev, info.st_ino):
            raise Error(f"{target}: destination changed during initialization")
        return store
    finally:
        os.close(dir_fd)


def init_brain(target: Path, *, name: str = "", description: str = "") -> dict[str, Any]:
    """Initialize a new brain directory safely via `O_NOFOLLOW` descriptors, starter schemas, and FTS5 cache."""
    exp = expand(target)
    brain_name, desc = _validate_init_meta(exp, name, description)
    store = _create_empty_brain_dir(exp, target)

    starter = resources.files("bf").joinpath("starter")
    for rel in (".gitignore", "AGENTS.md", "concepts/welcome.md", "evals/smoke.py"):
        src_name = "gitignore" if rel == ".gitignore" else rel
        store.write(rel, starter.joinpath(src_name).read_bytes(), durable=False)
    for folder in DEFAULT_NOTES:
        store.write(f"schemas/{folder}.json", encode(schemas.starter_note_schema(folder)), durable=False)
    store.write("bf.yaml", _starter_bf_yaml(brain_name, desc), durable=False)
    for folder in ("projects", "actions", "sensors", "routines", "agents"):
        store.mkdir(folder, durable=False)
    store.mkdir("memories", mode=0o700, durable=False)
    private_dir(store, "logs", durable=False)
    store.sync_dirs(["", "concepts", "evals", "schemas", "memories"])
    build(store)
    return {"ok": True, "brain": brain_name, "path": str(store.root)}


def _fast_notes_in_sync(store: Store, all_authored: list[str], *, notes_count: int | None = None) -> bool | None:
    try:
        with store.open_for_reads(NOTES_FILE) as (_, info):
            mem_mtime_ns = info.st_mtime_ns
        # Check ctime too: mv renames preserve mtime.
        for p in all_authored:
            st = store.stat(p)
            if max(st.st_mtime_ns, st.st_ctime_ns) >= mem_mtime_ns:
                return False
        if notes_count is not None:
            return notes_count == len(all_authored)
        with closing(store.iter_lines(NOTES_FILE, models.MAX_FILE)) as lines:
            return sum(1 for ln in lines if ln.strip()) == len(all_authored)
    except (Error, OSError):
        return None


def _read_built_shas(store: Store) -> dict[str, str] | None:
    acc = _load_existing_notes(store)
    return {ref: sha for ref, (_, sha) in acc.existing.items()} if acc.existing_clean else None


def _folder_has_changed_note(store: Store, notes: list[str], built: dict[str, str]) -> bool:
    for path in notes:
        try:
            if path not in built or digest(store.read(path, models.MAX_NOTE)) != built[path]:
                return True
        except (Error, OSError):
            return True
    return False


def _dirty_from_built(
    store: Store,
    by_dir: dict[str, list[str]],
    dirs: tuple[str, ...],
    authored_set: set[str],
    built: dict[str, str],
    *,
    allow_note: Callable[[str], bool] | None = None,
) -> list[str]:
    dirty: set[str] = set()
    for ref in built:
        if allow_note is not None and not allow_note(ref):
            continue
        if ref not in authored_set:
            if (d := ref.split("/", 1)[0]) in by_dir:
                dirty.add(d)
            else:
                return sorted(dirs)
    for folder, notes in by_dir.items():
        if _folder_has_changed_note(store, notes, built):
            dirty.add(folder)
    return sorted(dirty)


def _sig_drifted(store: Store, cfg: config.Config | None, build_sig: str | None) -> bool:
    if cfg is None:
        return False
    stored_sig = index.get_meta(store, "build_sig") if build_sig is None else build_sig
    return bool(stored_sig and stored_sig != _schema_fingerprint(store, cfg))


def unbuilt_note_dirs(
    store: Store,
    folders: Iterable[str] = DEFAULT_NOTES,
    authored: Iterable[str] | None = None,
    *,
    fast: bool = False,
    cfg: config.Config | None = None,
    build_sig: str | None = None,
    notes_count: int | None = None,
    allow_note: Callable[[str], bool] | None = None,
) -> list[str]:
    """Return sorted note folders whose compiled entries in `memories/_notes.jsonl` are missing or out of sync."""
    dirs = tuple(dict.fromkeys(folders))
    all_authored = authored_notes(store, dirs, skipped=[]) if authored is None else sorted(authored)
    by_dir: dict[str, list[str]] = {d: [] for d in dirs}
    for path in all_authored:
        if (d := path.split("/", 1)[0]) in by_dir:
            by_dir[d].append(path)
    has_file = store.exists(NOTES_FILE)
    if not all_authored:
        if not has_file:
            return []
        if allow_note is None:
            return sorted(dirs)
        built = _read_built_shas(store)
        return (
            sorted(dirs)
            if built is None
            else _dirty_from_built(store, by_dir, dirs, set(), built, allow_note=allow_note)
        )
    if not has_file or _sig_drifted(store, cfg, build_sig):
        return sorted(d for d, ps in by_dir.items() if ps)
    if fast and allow_note is None:
        fast_ok = _fast_notes_in_sync(store, all_authored, notes_count=notes_count)
        if fast_ok is None:
            return sorted(dirs)
        if fast_ok:
            return []
    if (built := _read_built_shas(store)) is None:
        return sorted(dirs)
    return _dirty_from_built(store, by_dir, dirs, set(all_authored), built, allow_note=allow_note)


def _schema_fingerprint(store: Store, cfg: config.Config) -> str:
    sibs = ",".join(f"{k}={v}" for k, v in sorted(cfg.brains.items()))
    parts: list[str] = [__version__, cfg.name, ",".join(DEFAULT_NOTES), f"brains:{sibs}"]
    for path in (f"schemas/{f}.json" for f in DEFAULT_NOTES):
        try:
            parts.append(f"{path}:{digest(store.read(path, models.MAX_SCHEMA))}")
        except (FileNotFoundError, Error, OSError):
            parts.append(f"{path}:-")
    return digest("|".join(parts).encode("utf-8"))


def _load_existing_notes(store: Store) -> _BuildAccum:
    existing: dict[str, tuple[bytes, str]] = {}
    existing_order: list[str] = []
    existing_clean = True
    has_notes_file = store.exists(NOTES_FILE)
    if has_notes_file:
        try:
            with closing(iter_jsonl(store, NOTES_FILE, check_duplicates=False)) as rows:
                for raw_ln, obj in rows:
                    if isinstance(ref := obj.get("ref"), str) and ref and ref not in existing:
                        existing[ref] = (raw_ln, str(obj.get("sha256") or ""))
                        existing_order.append(ref)
                    else:
                        existing_clean = False
        except (Error, OSError):
            existing_clean = False
    return _BuildAccum(existing, existing_order, existing_clean, has_notes_file)


def _record_failed_note(store: Store, acc: _BuildAccum, path: str) -> None:
    if (prev := acc.existing.get(path)) is not None:
        acc.desired[path] = prev[0]
    with suppress(Error, OSError):
        st_f = store.stat(path)
        acc.failed_mtimes.append(min(st_f.st_mtime_ns, st_f.st_ctime_ns))


def _compile_one_note(
    store: Store,
    cfg: config.Config,
    acc: _BuildAccum,
    path: str,
    user_val: Any,
    problems: list[str],
    *,
    can_reuse: bool,
    sibling_roots: Mapping[str, str] | None = None,
) -> None:
    try:
        raw = store.read(path, models.MAX_NOTE)
        prev = acc.existing.get(path)
        if can_reuse and prev is not None and prev[1] == digest(raw):
            acc.desired[path] = prev[0]
            acc.note_count += 1
            acc.reused += 1
            return
        compiled = markdown.compile_note(path, raw, brain_name=cfg.name, sibling_roots=sibling_roots)
        note_errs = schemas.validate_core_record(compiled, path)
        if user_val is not None:
            note_errs.extend(schemas.validate_instance(user_val, compiled, path))
        if note_errs:
            problems.extend(note_errs)
            _record_failed_note(store, acc, path)
            return
        line_bytes = encode(compiled).rstrip(b"\n")
        acc.desired[path] = line_bytes
        acc.note_count += 1
        if prev is None or prev[0] != line_bytes:
            acc.written += 1
    except (Error, OSError) as err:
        problems.append(str(err) if isinstance(err, Error) else f"{path}: unreadable file")
        _record_failed_note(store, acc, path)


def _write_notes_file(store: Store, acc: _BuildAccum, removed: int) -> bool:
    sorted_refs = sorted(acc.desired)
    already_synced = (
        acc.existing_clean
        and acc.written == 0
        and removed == 0
        and not acc.failed_mtimes
        and acc.existing_order == sorted_refs
        and (bool(acc.desired) == acc.has_notes_file)
    )
    if already_synced:
        return False
    if acc.desired:
        payload = b"".join(acc.desired[ref] + b"\n" for ref in sorted_refs)
        if len(payload) > models.MAX_FILE:
            raise Error(f"{NOTES_FILE}: file exceeds {models.MAX_FILE} bytes")
        cur_bytes = (
            b"".join(acc.existing[ref][0] + b"\n" for ref in acc.existing_order)
            if (acc.has_notes_file and acc.existing_clean)
            else (store.read(NOTES_FILE) if acc.has_notes_file else b"")
        )
        if payload != cur_bytes:
            store.write(NOTES_FILE, payload, mode=0o600, dir_mode=0o700, durable=True)
            if acc.failed_mtimes:
                with suppress(Error, OSError):
                    store.utime(NOTES_FILE, min(acc.failed_mtimes) - 1_000_000)
            return True
    elif acc.has_notes_file:
        store.delete(NOTES_FILE, durable=True)
        return True
    return False


def _sync_build_index(
    store: Store,
    cfg: config.Config,
    *,
    touched: bool,
    cur_sig: str,
    has_problems: bool,
) -> str:
    # Sync disposable cache under corpus.lock; failures stay non-fatal.
    try:
        mem_sources = valid_memory_sources(store)
        meta_upd = {"build_sig": cur_sig} if not has_problems else None
        need_sync = touched
        if not need_sync:
            _, any_stale, stored_sig = index.index_freshness(
                store, mem_sources, brain_name=cfg.name, expected_fts_excluded=cfg.search_exclude
            )
            need_sync = any_stale or (meta_upd is not None and stored_sig != cur_sig)
        if need_sync:
            index_sync.sync_all(
                store, cfg.name, mem_sources, excluded_sources=cfg.search_exclude, meta_updates=meta_upd, locked=True
            )
    except (Error, OSError) as err:
        return models.safe_error(err)
    return ""


def _preserve_failed_folder(store: Store, acc: _BuildAccum, folder: str, folder_paths: list[str]) -> None:
    for p in folder_paths:
        with suppress(Error, OSError):
            st_f = store.stat(p)
            acc.failed_mtimes.append(min(st_f.st_mtime_ns, st_f.st_ctime_ns))
    for ref, (prev_raw, _) in acc.existing.items():
        if ref.startswith(f"{folder}/"):
            acc.desired[ref] = prev_raw


def build(store: Store, *, dry_run: bool = False, now: datetime | None = None) -> dict[str, Any]:
    """Incrementally compile authored notes into `memories/_notes.jsonl`, best-effort sync FTS5, and emit `notes.built`."""
    cfg = config.load(store)
    problems: list[str] = []
    dir_vals: dict[str, Any] = {}
    bad_schema_dirs: set[str] = set()
    for folder in DEFAULT_NOTES:
        try:
            dir_vals[folder] = schemas.load_validator(store, f"schemas/{folder}.json")
        except Error as err:
            bad_schema_dirs.add(folder)
            problems.append(str(err))

    cur_sig = _schema_fingerprint(store, cfg)
    sib_roots = config.sibling_rel_roots(store.root, cfg.brains)
    index_warning = ""
    with nullcontext() if dry_run else writer(store, wait=30.0, name=index.CORPUS_LOCK):
        _, notes_stale, stored_sig = index.index_freshness(
            store, (), include_notes=True, exact_sources=False, brain_name=cfg.name
        )
        can_reuse = not bad_schema_dirs and not notes_stale and stored_sig == cur_sig
        acc = _load_existing_notes(store)
        for folder in DEFAULT_NOTES:
            folder_skips: list[str] = []
            folder_paths = authored_notes(store, (folder,), skipped=folder_skips)
            if folder_skips or folder in bad_schema_dirs:
                problems.extend(folder_skips)
                _preserve_failed_folder(store, acc, folder, folder_paths)
                continue
            for path in folder_paths:
                _compile_one_note(
                    store, cfg, acc, path, dir_vals.get(folder), problems, can_reuse=can_reuse, sibling_roots=sib_roots
                )

        removed = sum(1 for ref in acc.existing if ref not in acc.desired)
        if not dry_run:
            touched = _write_notes_file(store, acc, removed)
            index_warning = _sync_build_index(store, cfg, touched=touched, cur_sig=cur_sig, has_problems=bool(problems))
            if acc.written or removed:
                built_event_data = {"notes": acc.note_count, "written": acc.written, "removed": removed}
                events.append_event(store, "notes.built", "bf", built_event_data, now=now)

    out_doc: dict[str, Any] = {
        "ok": not problems,
        "brain": cfg.name,
        "notes": acc.note_count,
        "written": acc.written,
        "reused": acc.reused,
        "removed": removed,
        "output": NOTES_FILE,
        "dry_run": dry_run,
        "problems": problems,
    }
    if not dry_run and index_warning:
        out_doc["index_warning"] = index_warning
    return out_doc
