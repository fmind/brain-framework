"""Read-only private directory and file permission auditing for `bf check`."""

from __future__ import annotations

import errno
import os
import stat
from contextlib import suppress

from bf import storage_fs
from bf.models import Error
from bf.storage import Store
from bf.verify_links import IssueCollector


def warn_file_mode(store: Store, rec_path: str, issues: IssueCollector) -> None:
    """Warn when a managed memory file is not user-owned `0600`."""
    with suppress(FileNotFoundError, Error, OSError), store.open_for_reads(rec_path) as (_, info):
        if info.st_uid != os.geteuid() or (info.st_mode & 0o077):
            issues.add(
                issues.warnings,
                "memory",
                f"{rec_path}: warning: permissions should be 0600 (run chmod 600 {rec_path})",
            )


def warn_memories_dir_mode(store: Store, issues: IssueCollector) -> None:
    """Warn when `memories/` is not user-owned `0700`."""
    with suppress(FileNotFoundError, Error, OSError):
        mem_st = store.stat("memories")
        if stat.S_ISDIR(mem_st.st_mode) and (mem_st.st_uid != os.geteuid() or (mem_st.st_mode & 0o077)):
            issues.add(
                issues.warnings,
                "memory",
                "memories: warning: permissions should be 0700 (run chmod 700 memories)",
            )


def _check_private_dir_entry(
    parent_fd: int, name: str, rel: str, issues: IssueCollector, *, expected_dir: bool
) -> os.stat_result | None:
    try:
        info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    except OSError:
        issues.add(issues.errors, "config", f"{rel}: unreadable private path")
        return None
    if stat.S_ISLNK(info.st_mode):
        issues.add(issues.errors, "config", f"{rel}: symlinks are not allowed in private state")
        return None
    if expected_dir and not stat.S_ISDIR(info.st_mode):
        issues.add(issues.errors, "config", f"{rel}: state directory must be a real directory without symlinks")
        return None
    if not expected_dir and not stat.S_ISREG(info.st_mode):
        issues.add(issues.errors, "config", f"{rel}: expected a regular file in private state")
        return None
    if info.st_uid != os.geteuid() or (info.st_mode & 0o077):
        mode_str, chmod_str = ("0700", "700") if expected_dir else ("0600", "600")
        issues.add(
            issues.warnings,
            "config",
            f"{rel}: warning: permissions should be {mode_str} (run chmod {chmod_str} {rel})",
        )
    return info


def _scan_private_entries(
    dir_fd: int,
    rel_prefix: str,
    issues: IssueCollector,
    *,
    check_subdirs: bool = False,
    suffixes: tuple[str, ...] = (),
) -> None:
    try:
        with os.scandir(dir_fd) as it:
            entries = sorted(it, key=lambda e: e.name)
    except OSError:
        issues.add(issues.errors, "config", f"{rel_prefix}: unreadable directory")
        return
    for entry in entries:
        child_rel = f"{rel_prefix}/{entry.name}"
        if entry.is_symlink():
            issues.add(issues.errors, "config", f"{child_rel}: symlinks are not allowed in private state")
        elif entry.is_dir(follow_symlinks=False):
            if check_subdirs:
                _check_private_dir_entry(dir_fd, entry.name, child_rel, issues, expected_dir=True)
        elif entry.is_file(follow_symlinks=False) and (not suffixes or entry.name.endswith(suffixes)):
            _check_private_dir_entry(dir_fd, entry.name, child_rel, issues, expected_dir=False)


def _open_private_dir_checked(parent_fd: int, name: str, rel: str, issues: IssueCollector) -> int | None:
    try:
        return os.open(name, storage_fs.DIR_FLAGS, dir_fd=parent_fd)
    except OSError as err:
        msg = (
            f"{rel}: symlinks are not allowed in private state"
            if err.errno == errno.ELOOP
            else f"{rel}: unreadable directory"
        )
        issues.add(issues.errors, "config", msg)
        return None


def _check_private_subdir(
    parent_fd: int,
    name: str,
    rel: str,
    issues: IssueCollector,
    *,
    check_subdirs: bool = False,
    suffixes: tuple[str, ...] = (),
) -> None:
    if _check_private_dir_entry(parent_fd, name, rel, issues, expected_dir=True) is None:
        return
    if (sub_fd := _open_private_dir_checked(parent_fd, name, rel, issues)) is not None:
        try:
            _scan_private_entries(sub_fd, rel, issues, check_subdirs=check_subdirs, suffixes=suffixes)
        finally:
            os.close(sub_fd)


def check_private_runtime_dirs(store: Store, issues: IssueCollector) -> None:
    """Audit `.bf/` (including top-level locks and subdirs) and `logs/` for symlinks, readability, and `0700`/`0600`."""
    try:
        root_fd = os.open(store.root, storage_fs.DIR_FLAGS)
    except OSError:
        return
    try:
        if (
            _check_private_dir_entry(root_fd, ".bf", ".bf", issues, expected_dir=True) is not None
            and (bf_fd := _open_private_dir_checked(root_fd, ".bf", ".bf", issues)) is not None
        ):
            try:
                _scan_private_entries(bf_fd, ".bf", issues, check_subdirs=False, suffixes=(".lock",))
                for sub, chk_sub, sfxs in (
                    ("cache", False, (".sqlite3",)),
                    ("state", True, (".json", ".jsonl")),
                    ("locks", False, (".lock",)),
                ):
                    _check_private_subdir(bf_fd, sub, f".bf/{sub}", issues, check_subdirs=chk_sub, suffixes=sfxs)
            finally:
                os.close(bf_fd)
        _check_private_subdir(root_fd, "logs", "logs", issues, suffixes=(".jsonl",))
    finally:
        os.close(root_fd)
