"""Low-level `O_NOFOLLOW` descriptor, directory traversal, and advisory flock primitives."""

from __future__ import annotations

import errno
import fcntl
import os
import random
import re
import stat
import time
from collections.abc import Generator, Sequence
from contextlib import suppress
from pathlib import Path

from bf.models import BusyError, Error

DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
TEMPORARY_RE = re.compile(r"\.write-[0-9a-f]{32}")
UNNAMED = "file name is not valid UTF-8 or contains a backslash; rename it"
LINKED = "symlinks are not followed; replace the link with the file or folder itself"
WRITE_BUSY = "another writer is active for this brain; retry after it finishes"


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


def pread_exact(fd: int, length: int, offset: int) -> bytes:
    """Read up to `length` bytes from `fd` at `offset`, looping across short POSIX `os.pread` returns."""
    chunks: list[bytes] = []
    rem, pos = length, offset
    while rem > 0:
        piece = os.pread(fd, min(rem, 1 << 20), pos)
        if not piece:
            break
        chunks.append(piece)
        pos += len(piece)
        rem -= len(piece)
    return chunks[0] if len(chunks) == 1 else b"".join(chunks)


def read_fd(fd: int, name: str, limit: int, *, private: bool = False) -> bytes:
    """Read up to `limit` bytes from an already-opened regular-file descriptor and close it."""
    try:
        if not stat.S_ISREG((info := os.fstat(fd)).st_mode):
            raise Error(f"{name}: expected a regular file")
        if private and (info.st_uid != os.geteuid() or info.st_mode & 0o077):
            raise Error(f"{name} must be owned by you with mode 600")
        chunks, total = [], 0
        while total <= limit and (chunk := os.read(fd, min(limit + 1 - total, max(info.st_size - total + 1, 4096)))):
            chunks.append(chunk)
            total += len(chunk)
    finally:
        os.close(fd)
    if total > limit:
        raise Error(f"{name}: file exceeds {limit} bytes")
    return chunks[0] if len(chunks) == 1 else b"".join(chunks)


def atomic_replace(parent: int, temporary: str, leaf: str, name: str, *, durable: bool = True) -> None:
    """Atomically replace regular file `leaf` in `parent` with `temporary`."""
    with suppress(FileNotFoundError):
        if not stat.S_ISREG(os.stat(leaf, dir_fd=parent, follow_symlinks=False).st_mode):
            raise Error(f"{name}: refusing to replace a non-regular file")
    os.replace(temporary, leaf, src_dir_fd=parent, dst_dir_fd=parent)
    if durable:
        os.fsync(parent)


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


def _dir_open_error(error: OSError, fd: int, part: str, parts: tuple[str, ...], number: int, priv_n: int) -> None:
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
    dir_mode: int | None = None,
) -> int:
    """Walk `(*private, *parts)` from `base` via `O_NOFOLLOW`, returning the final directory fd."""
    fd = os.open(base, DIR_FLAGS)
    all_parts = (*private, *parts)
    priv_n = len(private)
    mkdir_mode = (0o700 if private else 0o755) if dir_mode is None else dir_mode
    if private and (mkdir_mode & 0o077):
        os.close(fd)
        raise Error("private store directories require mode 700")
    try:
        for number, part in enumerate(all_parts, 1):
            if create and number > priv_n:
                with suppress(FileExistsError):
                    os.mkdir(part, mkdir_mode, dir_fd=fd)
                    os.fsync(fd)
            try:
                child = os.open(part, DIR_FLAGS, dir_fd=fd)
            except OSError as error:
                _dir_open_error(error, fd, part, parts, number, priv_n)
            prev, fd = fd, child
            os.close(prev)
            if private and ((pinfo := os.fstat(fd)).st_uid != os.geteuid() or pinfo.st_mode & 0o077):
                loc = "/".join(all_parts[:number])
                raise Error(f"state directory {loc} must be owned by you with mode 700")
        return fd
    except BaseException:
        os.close(fd)
        raise


def open_private_dir_fd(root: Path, target: tuple[str, ...], *, create: bool = True) -> None:
    """Validate and optionally create a private `0700` directory chain under `root`."""
    fd = os.open(root, DIR_FLAGS)
    try:
        for part in target:
            try:
                if create:
                    with suppress(FileExistsError):
                        os.mkdir(part, 0o700, dir_fd=fd)
                        os.fsync(fd)
                child = os.open(part, DIR_FLAGS, dir_fd=fd)
            except OSError as error:
                if error.errno == errno.ENOENT and not create:
                    raise
                if error.errno in {errno.ELOOP, errno.ENOTDIR}:
                    raise Error("state directory must be a real directory without symlinks") from error
                extra = f" ({error.strerror})" if error.strerror else ""
                raise Error(f"state directory {part} is inaccessible{extra}") from error
            prev, fd = fd, child
            os.close(prev)
            if (info := os.fstat(fd)).st_uid != os.geteuid() or info.st_mode & 0o077:
                raise Error(f"state directory {'/'.join(target)} must be owned by you with mode 700")
    finally:
        os.close(fd)


def remove_tree_fd(dir_fd: int, name: str, depth: int = 0) -> None:
    """Recursively unlink entries inside `dir_fd` via `O_NOFOLLOW` descriptors."""
    if depth > 32:
        raise Error(f"{name}: directory nesting exceeds limit")
    with os.scandir(dir_fd) as raw_it:
        entries = list(raw_it)
    for entry in entries:
        if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
            os.unlink(entry.name, dir_fd=dir_fd)
        else:
            sub_fd = os.open(entry.name, DIR_FLAGS, dir_fd=dir_fd)
            try:
                remove_tree_fd(sub_fd, name, depth + 1)
            finally:
                os.close(sub_fd)
            os.rmdir(entry.name, dir_fd=dir_fd)


def iter_lines_fd(
    fd: int, name: str, limit: int, *, private: bool = False, closefd: bool = True
) -> Generator[tuple[int, bytes]]:
    """Stream `(byte_offset, raw_line)` from `fd` enforcing regular-file checks and a `limit`-byte total cap."""
    with os.fdopen(fd, "rb", closefd=closefd) as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise Error(f"{name}: expected a regular file")
        if private and (info.st_uid != os.geteuid() or info.st_mode & 0o077):
            raise Error(f"{name} must be owned by you with mode 600")
        total = 0
        while True:
            line_start = total
            chunks: list[bytes] = []
            while True:
                rem = limit + 1 - total
                piece = stream.readline(min(rem, 1 << 20))
                if not piece:
                    break
                total += len(piece)
                if total > limit:
                    raise Error(f"{name}: file exceeds {limit} bytes")
                chunks.append(piece)
                if piece.endswith(b"\n"):
                    break
            if not chunks:
                break
            yield line_start, (chunks[0] if len(chunks) == 1 else b"".join(chunks))


def append_to_fd(parent: int, leaf: str, data: bytes, *, mode: int, tag: str, durable: bool) -> int:
    """Atomically append `data` to `leaf` under `parent`, rolling back via `ftruncate` on failure."""
    try:
        fd, created = open_regular(parent, leaf, tag, os.O_WRONLY | os.O_APPEND, mode), False
    except FileNotFoundError:
        fd, created = open_regular(parent, leaf, tag, os.O_WRONLY | os.O_CREAT | os.O_APPEND, mode), True
    with os.fdopen(fd, "wb", buffering=0) as stream:
        if not stat.S_ISREG((info := os.fstat(stream.fileno())).st_mode):
            raise Error(f"{tag}: expected a regular file")
        if info.st_uid != os.geteuid():
            raise Error(f"{tag} must be owned by you")
        if (mode & 0o077) == 0 and (info.st_mode & 0o077):
            raise Error(f"{tag} must be owned by you with mode 600")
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
        return info.st_size + len(data)


def scan_dir_entries(fd: int, label_dir: str, max_files: int) -> list[os.DirEntry[str]]:
    """Collect sorted non-temporary entries from directory descriptor `fd`, enforcing `max_files`."""
    visited = 0
    raw: list[os.DirEntry[str]] = []
    with os.scandir(fd) as raw_entries:
        for entry in raw_entries:
            if entry.name.startswith(".write-") and TEMPORARY_RE.fullmatch(entry.name):
                continue
            visited += 1
            if visited > max_files:
                raise Error(f"{label_dir} exceeds the {max_files:,}-entry scan limit")
            raw.append(entry)
    return sorted(raw, key=lambda item: item.name)


def _try_acquire_candidate(parent: int, leaf: str, label: str, deadline: float, busy: str) -> int | None:
    cand = open_regular(parent, leaf, label, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        st_fd = os.fstat(cand)
        if not stat.S_ISREG(st_fd.st_mode):
            raise Error("invalid writer lock")
        if st_fd.st_uid != os.geteuid() or (st_fd.st_mode & 0o077):
            raise Error(f"{label} must be owned by you with mode 600")
        try:
            fcntl.flock(cand, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            os.close(cand)
            cand = -1
            if time.monotonic() >= deadline:
                raise BusyError(busy) from error
            time.sleep(0.02 + 0.03 * random.random())  # noqa: S311 - lock retry jitter
            return None
        try:
            st_path = os.stat(leaf, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            os.close(cand)
            cand = -1
            return None
        if (st_fd.st_dev, st_fd.st_ino) != (st_path.st_dev, st_path.st_ino):
            os.close(cand)
            cand = -1
            return None
        return cand
    except BaseException:
        if cand >= 0:
            with suppress(OSError):
                os.close(cand)
        raise


def acquire_lock_fd(parent: int, leaf: str, label: str, wait: float, busy: str) -> int:
    """Acquire an exclusive advisory lock on `leaf` under `parent`, verifying inode identity."""
    deadline = time.monotonic() + wait
    while True:
        if (fd := _try_acquire_candidate(parent, leaf, label, deadline, busy)) is not None:
            return fd


def probe_lock_fd(parent: int, leaf: str, label: str) -> bool:
    """Return True when another live process holds an exclusive lock on `leaf` under `parent`."""
    fd = open_regular(parent, leaf, label, os.O_RDONLY)
    try:
        st_fd = os.fstat(fd)
        if not stat.S_ISREG(st_fd.st_mode) or st_fd.st_uid != os.geteuid() or (st_fd.st_mode & 0o077):
            return False
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False
    except OSError:
        return False
    finally:
        os.close(fd)


def unlink_lock_fd(parent: int, leaf: str, label: str, wait: float) -> bool:
    """Unlink `leaf` under `parent` only after acquiring `LOCK_EX` on the live inode."""
    deadline = time.monotonic() + max(0.0, wait)
    fd = open_regular(parent, leaf, label, os.O_RDWR)
    try:
        st_fd = os.fstat(fd)
        if not stat.S_ISREG(st_fd.st_mode) or st_fd.st_uid != os.geteuid():
            return False
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    return False
                time.sleep(0.01)
        st_path = os.stat(leaf, dir_fd=parent, follow_symlinks=False)
        if (st_fd.st_dev, st_fd.st_ino) != (st_path.st_dev, st_path.st_ino):
            return False
        os.unlink(leaf, dir_fd=parent)
        return True
    finally:
        os.close(fd)
