"""Private runtime directory, `memories/`, and `actions/*/**/{inputs,outputs}` permission and symlink audits for `bf check`."""

from __future__ import annotations

import errno
import os
import stat
from collections.abc import Generator
from contextlib import contextmanager, suppress

from bf import models, storage
from bf.models import Error
from bf.storage import Store
from bf.verify_links import IssueCollector

_MAX_AUDIT_DEPTH = 64
_BF_MANAGED_SUBDIRS = frozenset(("cache", "state", "locks"))
_ACTION_IO_NAMES = frozenset(("inputs", "outputs"))


def _warn_mode_pair(
    info: os.stat_result, path: str, mode_str: str, issues: IssueCollector, kind: str = "memory"
) -> None:
    if info.st_uid != os.geteuid():
        issues.err(kind, f"{path}: must be owned by you")
    elif mode_str and info.st_mode & 0o077:
        issues.warn(
            kind, f"{path}: warning: permissions should be {mode_str} (run chmod {mode_str.lstrip('0')} {path})"
        )


def warn_file_mode(store: Store, rec_path: str, issues: IssueCollector) -> None:
    """Warn on loose mode (or error on foreign UID) for a managed private JSONL/forgotten file."""
    with suppress(FileNotFoundError, Error, OSError), store.open_for_reads(rec_path) as (_, info):
        _warn_mode_pair(info, rec_path, "0600", issues)


def warn_memories_dir_mode(store: Store, issues: IssueCollector) -> None:
    """Warn on loose mode (or error on foreign UID) for `memories/`."""
    with suppress(FileNotFoundError, Error, OSError):
        if stat.S_ISDIR((mem_st := store.stat("memories")).st_mode):
            _warn_mode_pair(mem_st, "memories", "0700", issues)


@contextmanager
def _opened_dir(
    parent_fd: int,
    name: str,
    rel: str,
    issues: IssueCollector,
    *,
    check_mode: bool = True,
    check_uid: bool = True,
    error_on_nondir: bool = True,
) -> Generator[int | None]:
    """Open directory `name` via `O_NOFOLLOW | O_DIRECTORY` first, then audit `os.fstat(fd)` (zero stat-before-open TOCTOU)."""
    fd: int | None = None
    try:
        fd = os.open(name, storage.DIR_FLAGS, dir_fd=parent_fd)
    except FileNotFoundError:
        yield None
        return
    except OSError as err:
        is_link = err.errno == errno.ELOOP
        if not is_link and err.errno == errno.ENOTDIR:
            with suppress(OSError):
                is_link = stat.S_ISLNK(os.lstat(name, dir_fd=parent_fd).st_mode)
        if is_link:
            issues.err("config", f"{rel}: symlinks are not allowed in private state")
        elif err.errno == errno.ENOTDIR:
            if error_on_nondir:
                issues.err("config", f"{rel}: state directory must be a real directory without symlinks")
        else:
            issues.err("config", f"{rel}: unreadable directory")
        yield None
        return
    try:
        try:
            info = os.fstat(fd)
        except OSError:
            issues.err("config", f"{rel}: unreadable directory")
            yield None
            return
        if check_mode or check_uid:
            _warn_mode_pair(info, rel, "0700" if check_mode else "", issues, kind="config")
        yield fd
    finally:
        os.close(fd)


def _check_private_file(
    parent_fd: int,
    name: str,
    rel: str,
    issues: IssueCollector,
    *,
    check_mode: bool = True,
    audit_log_tail: bool = False,
) -> None:
    try:
        info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    except OSError:
        issues.err("config", f"{rel}: unreadable private path")
        return
    if stat.S_ISLNK(info.st_mode):
        issues.err("config", f"{rel}: symlinks are not allowed in private state")
    elif not stat.S_ISREG(info.st_mode):
        issues.err("config", f"{rel}: expected a regular file in private state")
    else:
        _warn_mode_pair(info, rel, "0600" if check_mode else "", issues, kind="config")
        if audit_log_tail and name.endswith(".jsonl") and info.st_size > 0:
            try:
                fd = storage.open_regular(parent_fd, name, rel)
            except (Error, OSError):
                return
            try:
                if storage.inspect_log_tail(fd, info.st_size):
                    issues.warn(
                        "config",
                        f"{rel}: warning: corrupt or truncated JSONL tail (will self-heal on next append)",
                    )
            finally:
                os.close(fd)


def _classify_entry(entry: os.DirEntry[str], rel: str, issues: IssueCollector) -> str | None:
    """Return `'link'`, `'dir'`, `'file'`, `'other'`, or `None` on transient ENOENT / unreadable stat."""
    try:
        if entry.is_symlink():
            return "link"
        if entry.is_dir(follow_symlinks=False):
            return "dir"
        if entry.is_file(follow_symlinks=False):
            return "file"
        return "other"
    except FileNotFoundError:
        return None
    except OSError:
        issues.err("config", f"{rel}: unreadable private path")
        return None


def _iter_audit_entries(
    dir_fd: int,
    rel_prefix: str,
    issues: IssueCollector,
    *,
    depth: int,
    seen: list[int],
    count_entries: bool = True,
    skip_hidden: bool = False,
) -> Generator[tuple[os.DirEntry[str], str, str]]:
    if depth > _MAX_AUDIT_DEPTH:
        issues.err("config", f"{rel_prefix}: exceeds the {_MAX_AUDIT_DEPTH}-level depth limit")
        return
    if seen[0] >= models.MAX_FILES:
        issues.err("config", f"{rel_prefix}: exceeds the {models.MAX_FILES:,}-entry scan limit")
        return
    try:
        with os.scandir(dir_fd) as it:
            entries = sorted(it, key=lambda e: e.name)
    except OSError:
        issues.err("config", f"{rel_prefix}: unreadable directory")
        return
    for entry in entries:
        if skip_hidden and (entry.name.startswith(".") or storage.shown_unsafe_name(entry.name) is not None):
            continue
        if count_entries:
            seen[0] += 1
            if seen[0] > models.MAX_FILES:
                issues.err("config", f"{rel_prefix}: exceeds the {models.MAX_FILES:,}-entry scan limit")
                return
        child_rel = f"{rel_prefix}/{entry.name}"
        if (kind := _classify_entry(entry, child_rel, issues)) is not None:
            yield entry, child_rel, kind


def _audit_dir_tree(
    dir_fd: int,
    rel_prefix: str,
    issues: IssueCollector,
    *,
    depth: int,
    seen: list[int],
    check_modes: bool = True,
    managed_only: bool = False,
    audit_log_tails: bool = False,
) -> None:
    """Recursively audit a private tree (`.bf/`, `logs/`, or `actions/*/**/{inputs,outputs}`) for safety and modes."""
    for entry, child_rel, kind in _iter_audit_entries(
        dir_fd, rel_prefix, issues, depth=depth, seen=seen, count_entries=not managed_only
    ):
        if kind == "link":
            issues.err("config", f"{child_rel}: symlinks are not allowed in private state")
        elif kind == "dir":
            recurse = not managed_only or entry.name in _BF_MANAGED_SUBDIRS
            with _opened_dir(dir_fd, entry.name, child_rel, issues, check_mode=check_modes and recurse) as sub_fd:
                if sub_fd is not None and recurse:
                    _audit_dir_tree(
                        sub_fd,
                        child_rel,
                        issues,
                        depth=depth + 1,
                        seen=seen,
                        check_modes=check_modes,
                        audit_log_tails=audit_log_tails,
                    )
        elif kind == "file":
            _check_private_file(
                dir_fd, entry.name, child_rel, issues, check_mode=check_modes, audit_log_tail=audit_log_tails
            )
        else:
            issues.err("config", f"{child_rel}: special files are not allowed in private state")


def _has_bundle_index(dir_fd: int) -> bool:
    try:
        return stat.S_ISREG(os.stat("index.md", dir_fd=dir_fd, follow_symlinks=False).st_mode)
    except OSError:
        return False


def _audit_actions_tree(
    dir_fd: int,
    rel_prefix: str,
    issues: IssueCollector,
    *,
    depth: int,
    seen: list[int],
    in_bundle: bool = False,
) -> None:
    """Recursively audit `actions/` so every nested `inputs`/`outputs` dir at depth >= 2 is `0700` and confined."""
    for entry, child_rel, kind in _iter_audit_entries(
        dir_fd, rel_prefix, issues, depth=depth, seen=seen, skip_hidden=True
    ):
        is_io = depth >= 1 and entry.name.lower() in _ACTION_IO_NAMES
        if kind == "link":
            if is_io or not in_bundle:
                msg = "symlinks are not allowed in private state" if is_io else storage.LINKED
                issues.err("config", f"{child_rel}: {msg}")
        elif is_io:
            with _opened_dir(dir_fd, entry.name, child_rel, issues) as io_fd:
                if io_fd is not None:
                    _audit_dir_tree(io_fd, child_rel, issues, depth=depth + 1, seen=seen, check_modes=False)
        elif kind == "dir":
            with _opened_dir(dir_fd, entry.name, child_rel, issues, check_mode=False, check_uid=False) as sub_fd:
                if sub_fd is not None:
                    _audit_actions_tree(
                        sub_fd,
                        child_rel,
                        issues,
                        depth=depth + 1,
                        seen=seen,
                        in_bundle=in_bundle or _has_bundle_index(sub_fd),
                    )
        elif kind != "file" and not in_bundle:
            issues.err("config", f"{child_rel}: special files are not allowed")


def check_private_runtime_dirs(store: Store, issues: IssueCollector) -> None:
    """Audit `.bf/`, `logs/`, and `actions/*/**/{inputs,outputs}` for symlinks, specials, ownership, and `0700`/`0600`."""
    try:
        root_fd = os.open(store.root, storage.DIR_FLAGS)
    except OSError:
        return
    try:
        with _opened_dir(root_fd, ".bf", ".bf", issues) as bf_fd:
            if bf_fd is not None:
                _audit_dir_tree(bf_fd, ".bf", issues, depth=0, seen=[0], managed_only=True)
        with _opened_dir(root_fd, "logs", "logs", issues) as logs_fd:
            if logs_fd is not None:
                _audit_dir_tree(logs_fd, "logs", issues, depth=1, seen=[0], audit_log_tails=True)
        with _opened_dir(
            root_fd, "actions", "actions", issues, check_mode=False, check_uid=False, error_on_nondir=False
        ) as actions_fd:
            if actions_fd is not None:
                _audit_actions_tree(actions_fd, "actions", issues, depth=0, seen=[0])
    finally:
        os.close(root_fd)
