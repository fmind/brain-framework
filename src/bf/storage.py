"""Confined O_NOFOLLOW filesystem access, private `.bf/` and `logs/` directories, and advisory file locks."""

from __future__ import annotations

import os
import stat
import threading
from collections.abc import Callable, Generator, Iterable
from contextlib import contextmanager, suppress
from pathlib import Path

from bf.models import DEFAULT_NOTES, MAX_FILE, MAX_FILES, NAME_RE, NOTES_FILE, RESERVED_SOURCES, Error
from bf.storage_fs import (
    DIR_FLAGS as _DIR,
)
from bf.storage_fs import (
    LINKED as LINKED,
)
from bf.storage_fs import (
    UNNAMED,
    acquire_lock_fd,
    append_to_fd,
    atomic_replace,
    iter_lines_fd,
    open_dir_chain,
    open_private_dir_fd,
    probe_lock_fd,
    read_fd,
    remove_tree_fd,
    scan_dir_entries,
    shown_unsafe_name,
    unlink_lock_fd,
)
from bf.storage_fs import (
    WRITE_BUSY as _WRITE_BUSY,
)
from bf.storage_fs import (
    expand as expand,
)
from bf.storage_fs import (
    memory_file as memory_file,
)
from bf.storage_fs import (
    open_regular as open_regular,
)
from bf.storage_fs import (
    pread_exact as pread_exact,
)
from bf.storage_fs import (
    relative as relative,
)
from bf.storage_fs import (
    tail_lines as tail_lines,
)

_LOG_LOCK = threading.Lock()
_LOG_APPENDS: dict[tuple[Path, str], int] = {}


def append_regular(
    store: Store, name: str, data: bytes, *, mode: int = 0o600, label: str = "", durable: bool = False
) -> int:
    """Atomically append `data` to a regular file via `O_APPEND | O_NOFOLLOW`, rolling back on write errors."""
    tag = label or name
    with store.parent(name, create=True) as (parent, leaf):
        return append_to_fd(parent, leaf, data, mode=mode, tag=tag, durable=durable)


class Store:
    """Confined directory store opening every descendant through `O_NOFOLLOW` descriptors."""

    def __init__(self, root: Path, *, _base: Path | None = None, _private: tuple[str, ...] = ()) -> None:
        if _base is not None:
            self._base, self._private, self.root = _base, _private, _base.joinpath(*_private)
            return
        try:
            self.root = root.resolve(strict=True)
            info = self.root.stat()
        except OSError as error:
            raise Error("brain directory does not exist; pass an existing --brain or BF_BRAIN") from error
        if not stat.S_ISDIR(info.st_mode):
            raise Error("brain must be a directory")
        self._base, self._private = self.root, ()

    def _open_dir(self, parts: tuple[str, ...], *, create: bool = False, dir_mode: int | None = None) -> int:
        return open_dir_chain(self._base, self._private, parts, create=create, dir_mode=dir_mode)

    @contextmanager
    def parent(self, name: str, *, create: bool = False, dir_mode: int | None = None) -> Generator[tuple[int, str]]:
        parts = relative(name)
        fd = self._open_dir(parts[:-1], create=create, dir_mode=dir_mode)
        try:
            yield fd, parts[-1]
        finally:
            os.close(fd)

    def mkdir(self, name: str, *, mode: int | None = None, durable: bool = True) -> None:
        """Create a directory path inside the store via `O_NOFOLLOW` descriptors."""
        fd = self._open_dir(relative(name), create=True, dir_mode=mode)
        try:
            if durable:
                os.fsync(fd)
        finally:
            os.close(fd)

    def sync_dirs(self, dirs: Iterable[str]) -> None:
        """Fsync each unique brain-relative directory without following symlinks."""
        for directory in sorted(set(dirs)):
            fd = self._open_dir(() if directory == "" else relative(directory))
            try:
                os.fsync(fd)
            finally:
                os.close(fd)

    def read(self, name: str, limit: int = MAX_FILE, *, private: bool = False) -> bytes:
        """Read up to `limit` bytes from a regular file without following symlinks."""
        with self.parent(name) as (parent, leaf):
            fd = open_regular(parent, leaf, name)
        return read_fd(fd, name, limit, private=private or bool(self._private))

    @contextmanager
    def open_for_reads(self, name: str) -> Generator[tuple[int, os.stat_result]]:
        """Open a confined regular file via `O_NOFOLLOW` and yield `(fd, fstat)` for batched `os.pread` reads."""
        with self.parent(name) as (parent, leaf):
            fd = open_regular(parent, leaf, name)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise Error(f"{name}: expected a regular file")
            if self._private and (info.st_uid != os.geteuid() or info.st_mode & 0o077):
                raise Error(f"{name} must be owned by you with mode 600")
            yield fd, info
        finally:
            os.close(fd)

    def iter_lines(self, name: str, limit: int = MAX_FILE) -> Generator[bytes]:
        """Stream full lines from a confined regular file without mid-line splits, enforcing a `limit`-byte total cap."""
        for _, raw_line in self.iter_lines_with_offsets(name, limit):
            yield raw_line

    def iter_lines_with_offsets(self, name: str, limit: int = MAX_FILE) -> Generator[tuple[int, bytes]]:
        """Stream `(byte_offset, raw_line)` from a confined regular file enforcing a `limit`-byte total cap."""
        with self.parent(name) as (parent, leaf):
            fd = open_regular(parent, leaf, name)
        yield from iter_lines_fd(fd, name, limit, private=bool(self._private))

    def write(
        self, name: str, data: bytes, *, mode: int | None = None, dir_mode: int | None = None, durable: bool = True
    ) -> None:
        """Write `data` to a temporary sibling and replace `name` atomically."""
        is_mem = name.startswith("memories/")
        eff_mode = (0o600 if self._private or is_mem else 0o644) if mode is None else mode
        eff_dir_mode = (0o700 if is_mem and not self._private else None) if dir_mode is None else dir_mode
        if self._private and (eff_mode & 0o077):
            raise Error(f"{name}: private store files require mode 600")
        with self.parent(name, create=True, dir_mode=eff_dir_mode) as (parent, leaf):
            tmp = ".write-" + os.urandom(16).hex()
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, eff_mode, dir_fd=parent)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(data)
                    stream.flush()
                    if durable:
                        os.fsync(stream.fileno())
                atomic_replace(parent, tmp, leaf, name, durable=durable)
            finally:
                with suppress(FileNotFoundError):
                    os.unlink(tmp, dir_fd=parent)

    def delete(self, name: str, *, durable: bool = True) -> None:
        """Delete a regular file without following symlinks."""
        with self.parent(name) as (parent, leaf):
            if not stat.S_ISREG(os.stat(leaf, dir_fd=parent, follow_symlinks=False).st_mode):
                raise Error(f"{name}: refusing to delete a non-regular file")
            os.unlink(leaf, dir_fd=parent)
            if durable:
                os.fsync(parent)

    def delete_tree(self, name: str, *, durable: bool = True) -> None:
        """Recursively delete a subdirectory inside a private store via `O_NOFOLLOW` descriptors."""
        if not self._private:
            raise Error("delete_tree is restricted to private stores")
        relative(name)
        with self.parent(name) as (parent, leaf):
            info = os.stat(leaf, dir_fd=parent, follow_symlinks=False)
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                raise Error(f"{name}: refusing to delete a non-directory")
            sub_fd = os.open(leaf, _DIR, dir_fd=parent)
            try:
                remove_tree_fd(sub_fd, name)
            finally:
                os.close(sub_fd)
            os.rmdir(leaf, dir_fd=parent)
            if durable:
                os.fsync(parent)

    def _is(self, name: str, pred: Callable[[int], bool]) -> bool:
        with suppress(Error, OSError):
            return bool(pred(self.stat(name).st_mode))
        return False

    def utime(self, name: str, ns: int) -> None:
        """Set access/modification timestamps on a confined regular file via `O_NOFOLLOW` descriptor."""
        with self.parent(name) as (parent, leaf):
            fd = open_regular(parent, leaf, name, os.O_RDONLY)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise Error(f"{name}: expected a regular file")
            os.utime(fd, ns=(ns, ns))
        finally:
            os.close(fd)

    def exists(self, name: str) -> bool:
        return self._is(name, stat.S_ISREG)

    def is_dir(self, name: str) -> bool:
        return self._is(name, stat.S_ISDIR)

    def stat(self, name: str) -> os.stat_result:
        with self.parent(name) as (parent, leaf):
            return os.stat(leaf, dir_fd=parent, follow_symlinks=False)

    def _record_skip(self, skipped: list[str] | None, path: str, message: str, err: Exception | None = None) -> None:
        if skipped is None:
            raise Error(message) from err
        skipped.append(f"{path}: {message}")

    def _open_scan_dir(self, directory: str, skipped: list[str] | None) -> int | None:
        try:
            parts = () if (directory == "" and self._private) else relative(directory)
            return self._open_dir(parts)
        except FileNotFoundError:
            return None
        except PermissionError as error:
            self._record_skip(skipped, directory or "/".join(self._private), "permission denied", error)
            return None
        except Error as error:
            if skipped is None:
                raise
            skipped.append(str(error))
            return None

    def _classify_dir_entry(
        self,
        entry: os.DirEntry[str],
        prefix: str,
        dirs: list[str],
        top_files: list[str],
        skipped: list[str] | None,
    ) -> None:
        if (shown := shown_unsafe_name(entry.name)) is not None:
            self._record_skip(skipped, f"{prefix}{shown}", UNNAMED)
            return
        path = f"{prefix}{entry.name}"
        try:
            if entry.is_symlink():
                self._record_skip(skipped, path, LINKED)
            elif entry.is_dir(follow_symlinks=False):
                dirs.append(entry.name)
            elif entry.is_file(follow_symlinks=False):
                top_files.append(path)
            else:
                self._record_skip(skipped, path, "special files are not allowed")
        except FileNotFoundError:
            return
        except PermissionError as error:
            self._record_skip(skipped, path, "permission denied", error)

    def subdirs(self, directory: str, *, skipped: list[str] | None = None) -> tuple[list[str], list[str]]:
        """Return `(sorted_subdir_names, sorted_top_file_paths)` directly under `directory` without following links."""
        dirs: list[str] = []
        top_files: list[str] = []
        if not (directory == "" and self._private):
            relative(directory)
        if (fd := self._open_scan_dir(directory, skipped)) is None:
            return dirs, top_files
        prefix = f"{directory}/" if directory else ""
        label_dir = directory or "/".join(self._private)
        try:
            for entry in scan_dir_entries(fd, label_dir, MAX_FILES):
                self._classify_dir_entry(entry, prefix, dirs, top_files, skipped)
        finally:
            os.close(fd)
        return dirs, top_files

    def read_tail(self, name: str, span: int, *, label: str = "") -> tuple[bytes, int]:
        """Read up to the last `span` bytes of a regular file, dropping any split leading line."""
        tag = label or name
        with self.parent(name) as (parent, leaf), os.fdopen(open_regular(parent, leaf, tag), "rb") as stream:
            if not stat.S_ISREG((info := os.fstat(stream.fileno())).st_mode):
                raise Error(f"{tag}: expected a regular file")
            if self._private and (info.st_uid != os.geteuid() or info.st_mode & 0o077):
                raise Error(f"{tag} must be owned by you with mode 600")
            stream.seek(off := max(0, info.st_size - span))
            tail = stream.read(span)
        return (tail.split(b"\n", 1)[1] if b"\n" in tail else b"") if off else tail, off

    def append_log(self, name: str, line: bytes, *, max_lines: int = 500, max_bytes: int = 2 << 20) -> None:
        """Append one private (`0600`) JSONL line to `logs/<name>.jsonl` via `O_APPEND` with amortized compaction."""
        leaf_name, path = f"{name}.jsonl", f"logs/{name}.jsonl"
        entry = line if line.endswith(b"\n") else line + b"\n"
        if len(entry) > max_bytes:
            raise Error(f"{path}: log entry exceeds {max_bytes} bytes")
        key = (self.root, leaf_name)
        with _LOG_LOCK:
            if key not in _LOG_APPENDS and len(_LOG_APPENDS) >= 256:
                _LOG_APPENDS.pop(next(iter(_LOG_APPENDS)))
            count = _LOG_APPENDS.get(key, 0) + 1
            _LOG_APPENDS[key] = count
        with writer(self, name="logs.lock"):
            logs_store = private_dir(self, "logs")
            size_after = append_regular(logs_store, leaf_name, entry, mode=0o600, label=path)
            stride = max(1, max_lines // 4)
            limit = max_lines if max_lines <= 16 else max_lines + stride
            check_lines = max_lines <= 16 or count == 1 or count % stride == 0
            if size_after > max_bytes or check_lines:
                tail, off = logs_store.read_tail(leaf_name, max_bytes + 1, label=path)
                raw_lines = tail.splitlines(keepends=True)
                if off > 0 or size_after > max_bytes or len(raw_lines) > limit:
                    byte_budget = max(max_bytes * 3 // 4, len(entry)) if size_after > max_bytes else max_bytes
                    kept = tail_lines(raw_lines, max_lines, byte_budget) or ([entry] if max_lines > 0 else [])
                    logs_store.write(leaf_name, b"".join(kept), mode=0o600, durable=False)


def private_dir(store: Store, *parts: str, create: bool = True) -> Store:
    """Ensure `<brain>/.bf/...` or `logs/` exists with mode `0700` owned by the current user without symlinks."""
    target = parts or (".bf",)
    if any(not p or p in {".", ".."} or "/" in p or "\\" in p or "\x00" in p for p in target):
        raise Error("invalid private state path")
    open_private_dir_fd(store.root, target, create=create)
    return Store(store.root, _base=store.root, _private=tuple(target))


def valid_memory_sources(
    store: Store, *, reserved: frozenset[str] | None = None, skipped: list[str] | None = None
) -> list[str]:
    """Return sorted source names for valid `memories/<source>.jsonl` files (excluding `_notes.jsonl`)."""
    res = (RESERVED_SOURCES | frozenset(DEFAULT_NOTES)) if reserved is None else reserved
    _, top_files = store.subdirs("memories", skipped=skipped)
    out: list[str] = []
    for rel in top_files:
        if not rel.endswith(".jsonl") or rel == NOTES_FILE:
            continue
        src = rel.removeprefix("memories/").removesuffix(".jsonl")
        if NAME_RE.fullmatch(src) and src not in res:
            out.append(src)
    return sorted(out)


@contextmanager
def writer(
    store: Store, wait: float = 10.0, *, busy: str = _WRITE_BUSY, name: str = "write.lock", subdir: str = ""
) -> Generator[None]:
    """Hold an exclusive advisory lock on `.bf/<name>` (or `.bf/<subdir>/<name>`), verifying inode identity post-flock."""
    lock_dir = private_dir(store, ".bf", subdir) if subdir else private_dir(store)
    label = f".bf/{subdir}/{name}" if subdir else f".bf/{name}"
    fd = -1
    try:
        with lock_dir.parent(name) as (parent, leaf):
            fd = acquire_lock_fd(parent, leaf, label, wait, busy)
        yield
    finally:
        if fd >= 0:
            os.close(fd)


@contextmanager
def loop_lock(store: Store, name: str, wait: float = 0.0, *, busy: str = "") -> Generator[None]:
    """Hold the exclusive per-loop execution lock `.bf/locks/loop-<name>.lock`."""
    msg = busy or f"loop {name!r} is already running"
    with writer(store, wait=wait, busy=msg, name=f"loop-{name}.lock", subdir="locks"):
        yield


@contextmanager
def source_lock(store: Store, source: str, wait: float = 30.0, *, busy: str = "") -> Generator[None]:
    """Hold the exclusive per-source ingest lock `.bf/locks/source-<source>.lock`."""
    msg = busy or f"another writer is active for source {source!r}; retry after it finishes"
    with writer(store, wait=wait, busy=msg, name=f"source-{source}.lock", subdir="locks"):
        yield


def is_loop_locked(store: Store, name: str) -> bool:
    """Strictly read-only non-blocking shared-lock probe returning True when a live process holds `.bf/locks/loop-<name>.lock`."""
    try:
        locks_dir = private_dir(store, ".bf", "locks", create=False)
        with locks_dir.parent(f"loop-{name}.lock") as (parent, leaf):
            return probe_lock_fd(parent, leaf, f".bf/locks/loop-{name}.lock")
    except (FileNotFoundError, Error, OSError):
        return False


def try_unlink_loop_lock(store: Store, lock_name: str, *, wait: float = 0.05) -> bool:
    """Safely unlink an orphaned `.bf/locks/loop-*.lock` only if `LOCK_EX` succeeds on the live inode."""
    if not (lock_name.startswith("loop-") and lock_name.endswith(".lock")):
        return False
    try:
        locks_dir = private_dir(store, ".bf", "locks", create=False)
        with locks_dir.parent(lock_name) as (parent, leaf):
            return unlink_lock_fd(parent, leaf, f".bf/locks/{lock_name}", wait)
    except (FileNotFoundError, Error, OSError):
        return False
