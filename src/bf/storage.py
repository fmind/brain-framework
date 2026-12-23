"""Confined `O_NOFOLLOW` descriptor filesystem store, private `.bf/` and `logs/` directories, and advisory file locks."""

from __future__ import annotations

import errno
import fcntl
import os
import random
import re
import stat
import threading
import time
from collections.abc import Callable, Collection, Generator, Iterable, Sequence
from contextlib import closing, contextmanager, suppress
from pathlib import Path
from typing import Any, NoReturn

from bf.models import MAX_FILE, MAX_FILES, NAME_RE, NOTES_FILE, RESERVED_MEMORY_SOURCES, BusyError, Error, decode

DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
TEMPORARY_RE = re.compile(r"\.write-[0-9a-f]{32}")
UNNAMED = "file name is not valid UTF-8 or contains a backslash; rename it"
LINKED = "symlinks are not followed; replace the link with the file or folder itself"
WRITE_BUSY = "another writer is active for this brain; retry after it finishes"

_LOG_LOCK = threading.Lock()
_LOG_APPENDS: dict[tuple[Path, str], int] = {}


def shown_unsafe_name(name: str) -> str | None:
    """Return a displayable name if `name` is non-UTF-8 or contains a backslash, else `None`."""
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        return os.fsencode(name).decode("utf-8", "backslashreplace")
    return name if "\\" in name else None


def relative(value: str) -> tuple[str, ...]:
    """Validate and split a normalized brain-relative path."""
    parts = value.split("/")
    if any(p in {"", ".", ".."} for p in parts) or "\x00" in value or "\\" in value:
        raise Error("expected a normalized brain-relative path")
    return tuple(parts)


def expand(path: Path) -> Path:
    """Expand `~` in `path`, raising a clean `Error` when HOME or user lookup fails."""
    try:
        return path.expanduser()
    except RuntimeError as error:
        hint = "set HOME" if path.parts[:1] == ("~",) else "check the user name"
        raise Error(f"cannot resolve home directory in path; {hint}") from error


def memory_file(source: str) -> str:
    """Return the JSONL path `memories/<source>.jsonl` for a sensor/memory source."""
    return f"memories/{source}.jsonl"


def tail_lines(lines: Sequence[bytes], max_lines: int, budget: int) -> list[bytes]:
    """Return the newest suffix of `lines` fitting within `max_lines` and `budget` bytes."""
    kept: list[bytes] = []
    for item in reversed(lines[-max_lines:] if max_lines > 0 and budget > 0 else ()):
        if len(item) > budget:
            break
        kept.append(item)
        budget -= len(item)
    kept.reverse()
    return kept


def open_regular(dir_fd: int, leaf: str, name: str, flags: int = os.O_RDONLY, mode: int = 0o600) -> int:
    """Open `leaf` under `dir_fd` with `O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC`, failing closed on symlinks/specials."""
    try:
        return os.open(leaf, flags | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, mode, dir_fd=dir_fd)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise Error(f"{name}: {LINKED}") from error
        if error.errno in {errno.ENXIO, errno.EOPNOTSUPP}:
            raise Error(f"{name}: expected a regular file") from error
        raise


def pread_exact(fd: int, length: int, offset: int) -> bytes:
    """Read up to `length` bytes from `fd` at `offset`, looping across short POSIX `os.pread` returns."""
    chunks: list[bytes] = []
    rem, pos = length, offset
    while rem > 0 and (piece := os.pread(fd, min(rem, 1 << 20), pos)):
        chunks.append(piece)
        pos += len(piece)
        rem -= len(piece)
    return chunks[0] if len(chunks) == 1 else b"".join(chunks)


def fstat_regular(fd: int, name: str, *, private: bool = False) -> os.stat_result:
    """Verify open descriptor `fd` is a regular file (and user-owned `0600` when `private=True`)."""
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        raise Error(f"{name}: expected a regular file")
    if private and (info.st_uid != os.geteuid() or info.st_mode & 0o077):
        raise Error(f"{name} must be owned by you with mode 600")
    return info


def _dir_open_error(error: OSError, fd: int, part: str, parts: tuple[str, ...], number: int, priv_n: int) -> NoReturn:
    if error.errno not in {errno.ELOOP, errno.ENOTDIR}:
        raise error
    if number <= priv_n:
        raise Error("state directory must be a real directory without symlinks") from error
    loc = "/".join(parts[: number - priv_n])
    if stat.S_ISREG(os.stat(part, dir_fd=fd, follow_symlinks=False).st_mode):
        raise Error(f"{loc}: expected a directory, found a file") from error
    raise Error(f"{loc}: expected a directory; symlinks and special files are not followed") from error


def open_dir_chain(
    base: Path,
    private: tuple[str, ...],
    parts: tuple[str, ...],
    *,
    create: bool = False,
    create_private: bool = False,
    dir_mode: int | None = None,
    durable: bool = True,
) -> int:
    """Walk `(*private, *parts)` from `base` via `O_NOFOLLOW`, returning the final directory fd."""
    mkdir_mode = (0o700 if private else 0o755) if dir_mode is None else dir_mode
    if private and (mkdir_mode & 0o077):
        raise Error("private store directories require mode 700")
    fd = os.open(base, DIR_FLAGS)
    all_parts, priv_n = (*private, *parts), len(private)
    try:
        for number, part in enumerate(all_parts, 1):
            is_priv = number <= priv_n
            if (create_private and is_priv) or (create and not is_priv):
                with suppress(FileExistsError):
                    os.mkdir(part, 0o700 if is_priv else mkdir_mode, dir_fd=fd)
                    if durable:
                        os.fsync(fd)
            try:
                child = os.open(part, DIR_FLAGS, dir_fd=fd)
            except OSError as error:
                if is_priv and error.errno not in {errno.ENOENT, errno.ELOOP, errno.ENOTDIR}:
                    extra = f" ({error.strerror})" if error.strerror else ""
                    raise Error(f"state directory {part} is inaccessible{extra}") from error
                _dir_open_error(error, fd, part, parts, number, priv_n)
            prev, fd = fd, child
            os.close(prev)
            if private and ((pinfo := os.fstat(fd)).st_uid != os.geteuid() or pinfo.st_mode & 0o077):
                loc = "/".join(private if is_priv and not parts else all_parts[:number])
                raise Error(f"state directory {loc} must be owned by you with mode 700")
        return fd
    except BaseException:
        os.close(fd)
        raise


def _remove_tree_fd(dir_fd: int, name: str, depth: int = 0) -> None:
    if depth > 32:
        raise Error(f"{name}: directory nesting exceeds limit")
    with os.scandir(dir_fd) as raw_it:
        entries = list(raw_it)
    for entry in entries:
        if not entry.is_dir(follow_symlinks=False):
            os.unlink(entry.name, dir_fd=dir_fd)
        else:
            sub_fd = os.open(entry.name, DIR_FLAGS, dir_fd=dir_fd)
            try:
                _remove_tree_fd(sub_fd, name, depth + 1)
            finally:
                os.close(sub_fd)
            os.rmdir(entry.name, dir_fd=dir_fd)


def remove_tree_at(parent_fd: int, name: str) -> None:
    """Recursively remove real directory `name` under `parent_fd` via `O_NOFOLLOW` descriptors."""
    sub_fd = os.open(name, DIR_FLAGS, dir_fd=parent_fd)
    try:
        _remove_tree_fd(sub_fd, name)
    finally:
        os.close(sub_fd)
    os.rmdir(name, dir_fd=parent_fd)


def iter_lines_fd(
    fd: int, name: str, limit: int, *, private: bool = False, closefd: bool = True
) -> Generator[tuple[int, bytes]]:
    """Stream `(byte_offset, raw_line)` from `fd` enforcing regular-file checks and a `limit`-byte total cap."""
    with os.fdopen(fd, "rb", closefd=closefd) as stream:
        fstat_regular(stream.fileno(), name, private=private)
        total = 0
        while True:
            line_start = total
            chunks: list[bytes] = []
            while piece := stream.readline(min(limit + 1 - total, 1 << 20)):
                total += len(piece)
                if total > limit:
                    raise Error(f"{name}: file exceeds {limit} bytes")
                chunks.append(piece)
                if piece.endswith(b"\n"):
                    break
            if not chunks:
                break
            yield line_start, (chunks[0] if len(chunks) == 1 else b"".join(chunks))


def _same_inode(parent: int, leaf: str, st_fd: os.stat_result) -> bool:
    try:
        st_path = os.stat(leaf, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return (st_fd.st_dev, st_fd.st_ino) == (st_path.st_dev, st_path.st_ino)


def _try_acquire_candidate(parent: int, leaf: str, label: str, deadline: float, busy: str) -> tuple[int | None, bool]:
    cand = open_regular(parent, leaf, label, os.O_RDWR | os.O_CREAT, 0o600)
    keep = False
    try:
        st_fd = os.fstat(cand)
        if not stat.S_ISREG(st_fd.st_mode):
            raise Error("invalid writer lock")
        if st_fd.st_uid != os.geteuid() or (st_fd.st_mode & 0o077):
            raise Error(f"{label} must be owned by you with mode 600")
        try:
            fcntl.flock(cand, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            if time.monotonic() >= deadline:
                raise BusyError(busy) from error
            time.sleep(0.02 + 0.03 * random.random())  # noqa: S311 - lock retry jitter
            return None, False
        if not _same_inode(parent, leaf, st_fd):
            return None, True
        keep = True
        return cand, False
    finally:
        if not keep:
            with suppress(OSError):
                os.close(cand)


def acquire_lock_fd(parent: int, leaf: str, label: str, wait: float, busy: str) -> int:
    """Acquire an exclusive advisory lock on `leaf` under `parent`, verifying inode identity with bounded race retries."""
    deadline = time.monotonic() + max(0.0, wait)
    race_retries = 0
    while True:
        fd, raced = _try_acquire_candidate(parent, leaf, label, deadline, busy)
        if fd is not None:
            return fd
        if raced:
            race_retries += 1
            if race_retries > 1:
                if time.monotonic() >= deadline or race_retries > 50:
                    raise BusyError(busy)
                time.sleep(0.01)


def append_regular(
    store: Store,
    name: str,
    data: bytes,
    *,
    mode: int = 0o600,
    dir_mode: int | None = None,
    label: str = "",
    durable: bool = False,
) -> int:
    """Atomically append `data` to a regular file via `O_APPEND | O_NOFOLLOW`, rolling back via `ftruncate` on failure."""
    tag = label or name
    with store.parent(name, create=True, dir_mode=dir_mode, durable=durable) as (parent, leaf):
        try:
            fd, created = open_regular(parent, leaf, tag, os.O_WRONLY | os.O_APPEND, mode), False
        except FileNotFoundError:
            fd, created = open_regular(parent, leaf, tag, os.O_WRONLY | os.O_CREAT | os.O_APPEND, mode), True
        with os.fdopen(fd, "wb", buffering=0) as stream:
            info = fstat_regular(stream.fileno(), tag, private=(mode & 0o077) == 0)
            if info.st_uid != os.geteuid():
                raise Error(f"{tag} must be owned by you")
            if info.st_nlink > 1:
                raise Error(f"{tag}: refusing to append to hardlinked file")
            os.fchmod(stream.fileno(), mode)
            view = memoryview(data)
            try:
                while view:
                    if not (written := stream.write(view)):
                        raise Error(f"{tag}: short write")
                    view = view[written:]
                if durable:
                    os.fsync(stream.fileno())
                    if created:
                        os.fsync(parent)
            except BaseException:
                with suppress(OSError):
                    os.ftruncate(stream.fileno(), info.st_size)
                raise
            return os.fstat(stream.fileno()).st_size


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

    @contextmanager
    def _dir_fd(
        self, parts: tuple[str, ...], *, create: bool = False, dir_mode: int | None = None, durable: bool = True
    ) -> Generator[int]:
        fd = open_dir_chain(self._base, self._private, parts, create=create, dir_mode=dir_mode, durable=durable)
        try:
            yield fd
        finally:
            os.close(fd)

    @contextmanager
    def parent(
        self, name: str, *, create: bool = False, dir_mode: int | None = None, durable: bool = True
    ) -> Generator[tuple[int, str]]:
        parts = relative(name)
        with self._dir_fd(parts[:-1], create=create, dir_mode=dir_mode, durable=durable) as fd:
            yield fd, parts[-1]

    def mkdir(self, name: str, *, mode: int | None = None, durable: bool = True) -> None:
        """Create a directory path inside the store via `O_NOFOLLOW` descriptors."""
        with self._dir_fd(relative(name), create=True, dir_mode=mode, durable=durable) as fd:
            if durable:
                os.fsync(fd)

    def sync_dirs(self, dirs: Iterable[str]) -> None:
        """Fsync each unique brain-relative directory without following symlinks."""
        for directory in sorted(set(dirs)):
            with self._dir_fd(() if directory == "" else relative(directory)) as fd:
                os.fsync(fd)

    def read(self, name: str, limit: int = MAX_FILE, *, private: bool = False) -> bytes:
        """Read up to `limit` bytes from a regular file without following symlinks."""
        with self.parent(name) as (parent, leaf):
            fd = open_regular(parent, leaf, name)
        try:
            info = fstat_regular(fd, name, private=private or bool(self._private))
            chunks: list[bytes] = []
            total = 0
            while total <= limit and (
                chunk := os.read(fd, min(limit + 1 - total, max(info.st_size - total + 1, 4096)))
            ):
                chunks.append(chunk)
                total += len(chunk)
        finally:
            os.close(fd)
        if total > limit:
            raise Error(f"{name}: file exceeds {limit} bytes")
        return chunks[0] if len(chunks) == 1 else b"".join(chunks)

    @contextmanager
    def open_for_reads(self, name: str, *, label: str = "") -> Generator[tuple[int, os.stat_result]]:
        """Open a confined regular file via `O_NOFOLLOW` and yield `(fd, fstat)` for batched `os.pread` reads."""
        tag = label or name
        with self.parent(name) as (parent, leaf):
            fd = open_regular(parent, leaf, tag)
        try:
            yield fd, fstat_regular(fd, tag, private=bool(self._private))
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
        self,
        name: str,
        data: bytes,
        *,
        mode: int | None = None,
        dir_mode: int | None = None,
        durable: bool = True,
        sync_dir: bool | None = None,
    ) -> None:
        """Write `data` to a temporary sibling and replace `name` atomically."""
        is_mem = name.startswith("memories/")
        eff_mode = (0o600 if self._private or is_mem else 0o644) if mode is None else mode
        eff_dir_mode = (0o700 if is_mem and not self._private else None) if dir_mode is None else dir_mode
        eff_sync_dir = durable if sync_dir is None else sync_dir
        if self._private and (eff_mode & 0o077):
            raise Error(f"{name}: private store files require mode 600")
        with self.parent(name, create=True, dir_mode=eff_dir_mode, durable=eff_sync_dir) as (parent, leaf):
            tmp = ".write-" + os.urandom(16).hex()
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, eff_mode, dir_fd=parent)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(data)
                    stream.flush()
                    if durable:
                        os.fsync(stream.fileno())
                with suppress(FileNotFoundError):
                    if not stat.S_ISREG(os.stat(leaf, dir_fd=parent, follow_symlinks=False).st_mode):
                        raise Error(f"{name}: refusing to replace a non-regular file")
                os.replace(tmp, leaf, src_dir_fd=parent, dst_dir_fd=parent)
                if eff_sync_dir:
                    os.fsync(parent)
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
        with self.parent(name) as (parent, leaf):
            if not stat.S_ISDIR(os.stat(leaf, dir_fd=parent, follow_symlinks=False).st_mode):
                raise Error(f"{name}: refusing to delete a non-directory")
            sub_fd = os.open(leaf, DIR_FLAGS, dir_fd=parent)
            try:
                _remove_tree_fd(sub_fd, name)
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
        with self.open_for_reads(name) as (fd, _):
            os.utime(fd, ns=(ns, ns))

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

    def _open_scan_dir(self, parts: tuple[str, ...], label_dir: str, skipped: list[str] | None) -> int | None:
        try:
            return open_dir_chain(self._base, self._private, parts)
        except FileNotFoundError:
            return None
        except PermissionError as error:
            self._record_skip(skipped, label_dir, "permission denied", error)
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
        parts = () if (directory == "" and self._private) else relative(directory)
        label_dir = directory or "/".join(self._private)
        if (fd := self._open_scan_dir(parts, label_dir, skipped)) is None:
            return dirs, top_files
        prefix = f"{directory}/" if directory else ""
        try:
            entries: list[os.DirEntry[str]] = []
            with os.scandir(fd) as raw_entries:
                for entry in raw_entries:
                    if entry.name.startswith(".write-") and TEMPORARY_RE.fullmatch(entry.name):
                        continue
                    if len(entries) >= MAX_FILES:
                        raise Error(f"{label_dir} exceeds the {MAX_FILES:,}-entry scan limit")
                    entries.append(entry)
            for entry in sorted(entries, key=lambda item: item.name):
                self._classify_dir_entry(entry, prefix, dirs, top_files, skipped)
        finally:
            os.close(fd)
        return dirs, top_files

    def read_tail(self, name: str, span: int, *, label: str = "") -> tuple[bytes, int]:
        """Read up to the last `span` bytes of a regular file, dropping any split leading line."""
        with self.open_for_reads(name, label=label) as (fd, info):
            off = max(0, info.st_size - span)
            tail = pread_exact(fd, info.st_size - off, off)
        return (tail.split(b"\n", 1)[1] if b"\n" in tail else b"") if off else tail, off

    def append_log(self, name: str, line: bytes, *, max_lines: int = 500, max_bytes: int = 2 << 20) -> None:
        """Append one durable private (`0600`) JSONL line to `logs/<name>.jsonl` with tail self-healing and per-loop locking."""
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
        with writer(self, name=f"log-{name}.lock", subdir="locks"):
            logs_store = private_dir(self, "logs", durable=True)
            _heal_log_tail(logs_store, leaf_name, path, max_bytes)
            size_after = append_regular(logs_store, leaf_name, entry, mode=0o600, label=path, durable=True)
            stride = max(1, max_lines // 4)
            check_lines = max_lines <= 16 or count == 1 or count % stride == 0
            if size_after > max_bytes or check_lines:
                _compact_log(logs_store, leaf_name, path, entry, max_lines, max_bytes, size_after)


def _is_valid_log_line(raw: bytes) -> bool:
    if b"\x00" in raw:
        return False
    stripped = raw.strip()
    if not stripped:
        return False
    try:
        return isinstance(decode(stripped, "log", check_duplicates=False), dict)
    except Error:
        return False


def inspect_log_tail(fd: int, size: int) -> bool:
    """Return True if the last 64 KiB of a JSONL log fd has NUL bytes, a missing trailing newline, or a corrupt tail line."""
    if size <= 0:
        return False
    span = min(size, 65536)
    off = size - span
    tail = pread_exact(fd, span, off)
    if b"\x00" in tail:
        return True
    if off > 0:
        if b"\n" not in tail:
            return True
        tail = tail.split(b"\n", 1)[1]
    if tail and not tail.endswith(b"\n"):
        return True
    for raw_ln in reversed(tail.split(b"\n")):
        if raw_ln.strip():
            return not _is_valid_log_line(raw_ln)
    return False


def _heal_log_tail(logs_store: Store, leaf_name: str, path: str, max_bytes: int) -> None:
    try:
        with logs_store.open_for_reads(leaf_name, label=path) as (fd, info):
            if not inspect_log_tail(fd, info.st_size):
                return
    except FileNotFoundError:
        return
    tail, _ = logs_store.read_tail(leaf_name, max_bytes + 1, label=path)
    valid = [ln.rstrip(b"\r") + b"\n" for ln in tail.split(b"\n") if _is_valid_log_line(ln)]
    logs_store.write(leaf_name, b"".join(valid), mode=0o600, durable=True)


def _compact_log(
    logs_store: Store, leaf_name: str, path: str, entry: bytes, max_lines: int, max_bytes: int, size_after: int
) -> None:
    tail, off = logs_store.read_tail(leaf_name, max_bytes + 1, label=path)
    raw_lines = [ln.rstrip(b"\r") + b"\n" for ln in tail.split(b"\n") if _is_valid_log_line(ln)]
    limit = max_lines if max_lines <= 16 else max_lines + max(1, max_lines // 4)
    if off > 0 or size_after > max_bytes or len(raw_lines) > limit:
        byte_budget = max(max_bytes * 3 // 4, len(entry)) if size_after > max_bytes else max_bytes
        kept = tail_lines(raw_lines, max_lines, byte_budget) or ([entry] if max_lines > 0 else [])
        logs_store.write(leaf_name, b"".join(kept), mode=0o600, durable=True)


def private_dir(store: Store, *parts: str, create: bool = True, durable: bool = True) -> Store:
    """Ensure `<brain>/.bf/...` or `logs/` exists with mode `0700` owned by the current user without symlinks."""
    target = parts or (".bf",)
    if any(not p or p in {".", ".."} or "/" in p or "\\" in p or "\x00" in p for p in target):
        raise Error("invalid private state path")
    fd = open_dir_chain(store.root, target, (), create_private=create, durable=durable)
    os.close(fd)
    return Store(store.root, _base=store.root, _private=tuple(target))


def iter_jsonl(store: Store, path: str, *, check_duplicates: bool = False) -> Generator[tuple[bytes, dict[str, Any]]]:
    """Stream `(raw_line_bytes, parsed_dict)` for each non-empty line in JSONL file `path`."""
    with closing(store.iter_lines(path, MAX_FILE)) as lines:
        for idx, raw_line in enumerate(lines, 1):
            if not (stripped := raw_line.strip()):
                continue
            parsed = decode(stripped, f"{path}:{idx}", check_duplicates=check_duplicates)
            if not isinstance(parsed, dict):
                raise Error(f"{path}:{idx}: expected a JSON object")
            yield stripped, parsed


def _record_skip(skipped: list[str] | None, msg: str, err: Exception | None = None) -> None:
    if skipped is None:
        raise Error(msg) from err
    skipped.append(msg)


def _valid_allowlisted_sources(store: Store, allow_sources: Collection[str], skipped: list[str] | None) -> list[str]:
    out: list[str] = []
    for src in sorted(set(allow_sources)):
        if not NAME_RE.fullmatch(src) or src in RESERVED_MEMORY_SOURCES:
            continue
        rel = memory_file(src)
        try:
            info = store.stat(rel)
        except FileNotFoundError:
            continue
        except (Error, OSError) as err:
            _record_skip(skipped, str(err) if isinstance(err, Error) else f"{rel}: unreadable file", err)
            continue
        if stat.S_ISLNK(info.st_mode):
            _record_skip(skipped, f"{rel}: {LINKED}")
        elif not stat.S_ISREG(info.st_mode):
            _record_skip(skipped, f"{rel}: not a regular file")
        else:
            out.append(src)
    return out


def valid_memory_sources(
    store: Store, *, skipped: list[str] | None = None, allow_sources: Collection[str] | None = None
) -> list[str]:
    """Return sorted source names for valid `memories/<source>.jsonl` files (excluding `_notes.jsonl`)."""
    if allow_sources is not None:
        return _valid_allowlisted_sources(store, allow_sources, skipped)
    _, top_files = store.subdirs("memories", skipped=skipped)
    out: list[str] = []
    for rel in top_files:
        if not rel.endswith(".jsonl") or rel == NOTES_FILE:
            continue
        src = rel.removeprefix("memories/").removesuffix(".jsonl")
        if NAME_RE.fullmatch(src) and src not in RESERVED_MEMORY_SOURCES:
            out.append(src)
    return sorted(out)


@contextmanager
def writer(
    store: Store, wait: float = 10.0, *, busy: str = WRITE_BUSY, name: str = "write.lock", subdir: str = ""
) -> Generator[None]:
    """Hold an exclusive advisory lock on `.bf/<name>` (or `.bf/<subdir>/<name>`), verifying inode identity post-flock."""
    lock_dir = private_dir(store, ".bf", subdir, durable=False) if subdir else private_dir(store, durable=False)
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
def loop_lock(store: Store, name: str, wait: float = 0.0) -> Generator[None]:
    """Hold the exclusive per-loop execution lock `.bf/locks/loop-<name>.lock`."""
    with writer(store, wait=wait, busy=f"loop {name!r} is already running", name=f"loop-{name}.lock", subdir="locks"):
        yield


@contextmanager
def source_lock(store: Store, source: str, wait: float = 30.0) -> Generator[None]:
    """Hold the exclusive per-source ingest lock `.bf/locks/source-<source>.lock`."""
    msg = f"another writer is active for source {source!r}; retry after it finishes"
    with writer(store, wait=wait, busy=msg, name=f"source-{source}.lock", subdir="locks"):
        yield


def _open_lock_op(store: Store, lock_name: str, flags: int, op: Callable[[int, int, str], bool]) -> bool:
    try:
        locks_dir = private_dir(store, ".bf", "locks", create=False)
        with locks_dir.parent(lock_name) as (parent, leaf):
            fd = open_regular(parent, leaf, f".bf/locks/{lock_name}", flags)
            try:
                return op(fd, parent, leaf)
            finally:
                os.close(fd)
    except (FileNotFoundError, Error, OSError):
        return False


_ORPHAN_LOCK_PREFIXES = ("loop-", "log-", "source-", "view-")


def is_lock_held(store: Store, lock_name: str) -> bool:
    """Strictly read-only non-blocking shared-lock probe returning True when a live process holds `.bf/locks/<lock_name>`."""

    def _probe(fd: int, _parent: int, leaf: str) -> bool:
        fstat_regular(fd, f".bf/locks/{leaf}", private=True)
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False

    return _open_lock_op(store, lock_name, os.O_RDONLY, _probe)


def is_loop_locked(store: Store, name: str) -> bool:
    """Strictly read-only non-blocking shared-lock probe returning True when a live process holds `.bf/locks/loop-<name>.lock`."""
    return is_lock_held(store, f"loop-{name}.lock")


def try_unlink_orphan_lock(store: Store, lock_name: str, *, wait: float = 0.05) -> bool:
    """Safely unlink an orphaned `.bf/locks/{loop,log,source,view}-*.lock` only if `LOCK_EX` succeeds on the live inode."""
    if not (lock_name.startswith(_ORPHAN_LOCK_PREFIXES) and lock_name.endswith(".lock")):
        return False
    deadline = time.monotonic() + max(0.0, wait)

    def _unlink(fd: int, parent: int, leaf: str) -> bool:
        st_fd = fstat_regular(fd, f".bf/locks/{leaf}")
        if st_fd.st_uid != os.geteuid():
            return False
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    return False
                time.sleep(0.01)
        if not _same_inode(parent, leaf, st_fd):
            return False
        os.unlink(leaf, dir_fd=parent)
        return True

    return _open_lock_op(store, lock_name, os.O_RDWR, _unlink)


def try_unlink_loop_lock(store: Store, lock_name: str, *, wait: float = 0.05) -> bool:
    """Safely unlink an orphaned `.bf/locks/loop-*.lock` only if `LOCK_EX` succeeds on the live inode."""
    if not lock_name.startswith("loop-"):
        return False
    return try_unlink_orphan_lock(store, lock_name, wait=wait)
