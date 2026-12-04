"""Confined `O_NOFOLLOW` file I/O, atomic private `0600` JSON/lock helpers, and strict YAML 1.2 parsing."""

from __future__ import annotations

import errno
import fcntl
import json
import os
import re
import secrets
import stat
from collections.abc import Generator, Mapping
from contextlib import contextmanager, suppress
from pathlib import Path

from bf.models import MAX_FILE, Error
from bf.storage_fs import DIR_FLAGS, atomic_replace, open_dir_chain, open_regular, read_fd, relative
from bf.yaml_io import yaml_object

__all__ = [
    "open_private_dir_fd",
    "parse_frontmatter",
    "private_lock",
    "read_confined_bytes",
    "read_confined_text",
    "read_private_json",
    "write_atomic_bytes",
    "write_private_json",
    "yaml_object",
]

_FRONTMATTER_CLOSE_RE = re.compile(r"\n---(?:\n|\Z)")
_MAX_PRIVATE_JSON_BYTES = 1 << 20


def parse_frontmatter(raw: str, name: str = "") -> tuple[dict[str, object], str]:
    """Split optional YAML 1.2 frontmatter (`---\\n...\\n---`) from a Markdown document."""
    normalized = raw.replace("\r\n", "\n")
    if not normalized.startswith("---\n"):
        return {}, raw
    match = _FRONTMATTER_CLOSE_RE.search(normalized[4:])
    if match is None:
        return {}, raw
    block = normalized[4 : 4 + match.start()]
    body = normalized[4 + match.end() :].lstrip("\n")
    meta = yaml_object(block.encode("utf-8"), name=name, line=2)
    return meta, body


def _relative_inside(root: Path, rel: str | Path) -> tuple[str, ...]:
    root_resolved = root.resolve(strict=True)
    path = Path(rel)
    if path.is_absolute():
        if not path.is_relative_to(root_resolved):
            raise Error("path must be inside root")
        rel_path = path.relative_to(root_resolved)
    else:
        rel_path = path
    return relative(rel_path.as_posix())


def read_confined_bytes(root: Path, rel: str | Path, *, limit: int = MAX_FILE, private: bool = False) -> bytes:
    """Read up to `limit` bytes from a regular file strictly inside `root` without following symlinks."""
    root_resolved = root.resolve(strict=True)
    parts = _relative_inside(root_resolved, rel)
    label = "/".join(parts)
    parent = open_dir_chain(root_resolved, (), parts[:-1])
    try:
        fd = open_regular(parent, parts[-1], label)
    finally:
        os.close(parent)
    return read_fd(fd, label, limit, private=private)


def read_confined_text(root: Path, rel: str | Path, *, limit: int = MAX_FILE, private: bool = False) -> str:
    """Read a UTF-8 regular file strictly inside `root` without following symlinks."""
    raw = read_confined_bytes(root, rel, limit=limit, private=private)
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as err:
        raise Error(f"{rel}: file is not valid UTF-8") from err


def open_private_dir_fd(path: Path, *, create: bool = False, dir_mode: int = 0o700) -> int:
    """Walk `path` via `O_NOFOLLOW`, enforcing owner UID and `dir_mode` (`0700` by default) on the leaf."""
    if dir_mode & 0o077:
        raise Error("private directory mode must not grant group or world permissions")
    uid = os.geteuid()
    dfd = os.open("/" if path.is_absolute() else ".", DIR_FLAGS)
    parts = [part for part in path.parts if part not in {"", "/"}]
    try:
        for idx, part in enumerate(parts):
            is_leaf = idx == len(parts) - 1
            created = False
            try:
                nxt = os.open(part, DIR_FLAGS, dir_fd=dfd)
            except OSError as err:
                if err.errno == errno.ENOENT and create:
                    try:
                        os.mkdir(part, dir_mode, dir_fd=dfd)
                        created = True
                    except FileExistsError:
                        created = False
                    nxt = os.open(part, DIR_FLAGS, dir_fd=dfd)
                elif err.errno in {errno.ELOOP, errno.ENOTDIR}:
                    raise Error(f"{path}: expected a real directory without symlinks") from err
                else:
                    raise
            os.close(dfd)
            dfd = nxt
            if created:
                os.fchmod(dfd, dir_mode)
            if is_leaf:
                info = os.fstat(dfd)
                if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid or (info.st_mode & 0o077):
                    raise Error(f"{path}: directory must be owned by you with mode 0700")
    except BaseException:
        os.close(dfd)
        raise
    return dfd


def write_atomic_bytes(
    path: Path,
    data: bytes,
    *,
    mode: int = 0o600,
    dir_mode: int = 0o700,
    durable: bool = True,
) -> None:
    """Atomically write `data` to `path` via an `O_EXCL | O_NOFOLLOW` sibling inside a private directory."""
    if not path.name or path.name in {".", ".."}:
        raise Error(f"{path}: invalid target file name")
    dfd = open_private_dir_fd(path.parent, create=True, dir_mode=dir_mode)
    tmp_name = f".{path.name}.{secrets.token_hex(8)}.tmp"
    try:
        fd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, mode, dir_fd=dfd)
        try:
            os.fchmod(fd, mode)
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                if durable:
                    os.fsync(stream.fileno())
            atomic_replace(dfd, tmp_name, path.name, str(path), durable=durable)
        except BaseException:
            with suppress(OSError):
                os.unlink(tmp_name, dir_fd=dfd)
            raise
    finally:
        os.close(dfd)


def read_private_json(path: Path, *, limit: int = _MAX_PRIVATE_JSON_BYTES, strict: bool = False) -> dict[str, object]:
    """Read a `0600` owner-only JSON object from `path` inside a `0700` directory via `O_NOFOLLOW`."""
    try:
        dfd = open_private_dir_fd(path.parent, create=False)
    except FileNotFoundError:
        return {}
    except (OSError, Error):
        if strict:
            raise
        return {}
    try:
        try:
            fd = open_regular(dfd, path.name, str(path))
        except FileNotFoundError:
            return {}
        raw = read_fd(fd, str(path), limit, private=True)
    except (OSError, Error):
        if strict:
            raise
        return {}
    finally:
        os.close(dfd)
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as err:
        if strict:
            raise Error(f"{path}: invalid JSON") from err
        return {}
    if not isinstance(parsed, dict):
        if strict:
            raise Error(f"{path}: expected a JSON object")
        return {}
    return parsed


def write_private_json(path: Path, data: Mapping[str, object], *, durable: bool = True) -> None:
    """Atomically write a compact UTF-8 JSON object with mode `0600` inside a `0700` directory."""
    payload = (json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")
    write_atomic_bytes(path, payload, mode=0o600, dir_mode=0o700, durable=durable)


@contextmanager
def private_lock(path: Path) -> Generator[None]:
    """Acquire an exclusive advisory `flock` on a `0600` regular file inside a `0700` directory."""
    dfd = open_private_dir_fd(path.parent, create=True)
    try:
        fd = open_regular(dfd, path.name, str(path), os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or (info.st_mode & 0o077):
                raise Error(f"{path}: lock file must be owned by you with mode 0600")
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        os.close(dfd)
