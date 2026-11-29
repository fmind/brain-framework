"""Terminal I/O, input-reading, and option-validation helpers for the `bf` CLI."""

from __future__ import annotations

import argparse
import os
import stat
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from bf import models
from bf.models import MAX_BATCH, Error, InputError, terminal
from bf.storage import expand


class SigFlag:
    """Signal-safe boolean cancellation flag for `bf run`."""

    __slots__ = ("_val",)

    def __init__(self) -> None:
        self._val = False

    def is_set(self) -> bool:
        return self._val

    def set(self) -> None:
        self._val = True


def check_piped_stdin(hint: str) -> None:
    if sys.stdin is None or getattr(sys.stdin, "closed", False):
        raise InputError(f"stdin is closed; {hint}")
    try:
        if sys.stdin.isatty():
            raise InputError(f"stdin is a terminal; {hint}")
    except ValueError as err:
        raise InputError(f"stdin is closed; {hint}") from err
    if getattr(sys.stdin, "buffer", None) is None:
        raise InputError(f"stdin is closed; {hint}")


def read_in(spec: str) -> bytes:
    try:
        if spec == "-":
            if sys.stdin is None or getattr(sys.stdin, "closed", False) or getattr(sys.stdin, "buffer", None) is None:
                raise InputError("stdin is closed; pipe input or pass a file path")
            data = sys.stdin.buffer.read(MAX_BATCH + 1)
        else:
            path = expand(Path(spec))
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)
            with os.fdopen(fd, "rb") as fh:
                if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                    raise InputError("--input must be a regular file (use '-' for pipes/stdin)")
                data = fh.read(MAX_BATCH + 1)
    except InputError:
        raise
    except (OSError, ValueError) as err:
        detail = getattr(err, "strerror", None)
        raise Error(f"cannot read input file{f' ({detail})' if detail else ''}") from err
    if len(data) > MAX_BATCH:
        raise Error(f"input exceeds {MAX_BATCH} bytes; split the batch")
    return data


def use_color(args: argparse.Namespace) -> bool:
    if getattr(args, "no_color", False) or os.environ.get("NO_COLOR", ""):
        return False
    if os.environ.get("FORCE_COLOR", "") not in {"", "0"} or os.environ.get("CLICOLOR_FORCE", "") not in {"", "0"}:
        return True
    return sys.stdout.isatty() and os.environ.get("TERM", "") not in {"", "dumb"}


def write_text(text: str) -> None:
    sys.stdout.buffer.write(text.encode("utf-8"))
    sys.stdout.flush()


def emit(payload: object) -> None:
    sys.stdout.buffer.write(terminal(payload))
    sys.stdout.flush()


def emit_fmt(res: dict[str, Any], fmt: str, *, review: bool = False) -> None:
    if fmt == "json":
        return emit(res)
    rows = res["stale"] if review else res["items"]
    for row in rows:
        sys.stdout.buffer.write(terminal(row))
    sys.stdout.flush()
    if res.get("truncated"):
        sys.stderr.write(f"bf: warning: truncated to {len(rows)} items; pass -n/--limit or --all for more\n")
    return None


def parse_emit_data(raw: bytes | str, max_bytes: int, *, dedupe: bool, empty_msg: str) -> dict[str, Any]:
    size = len(raw) if isinstance(raw, bytes) else len(raw.encode("utf-8"))
    if size > max_bytes:
        raise Error(f"--data exceeds {max_bytes} bytes")
    if not raw.strip():
        raise InputError(empty_msg)
    try:
        parsed = models.decode(raw, "--data")
    except Error as err:
        raise InputError(str(err)) from err
    if not isinstance(parsed, dict):
        raise InputError("--data must be a JSON object")
    if dedupe and (not isinstance(parsed.get("id"), str) or not str(parsed["id"]).strip()):
        raise InputError("--dedupe requires a non-empty string 'id' in --data")
    return parsed


def nonempty_opts(*pairs: tuple[str, str | None]) -> None:
    for flag, val in pairs:
        if val is not None and not val.strip():
            raise InputError(f"{flag} must be nonempty")


def check_limit(limit: int | None, *, default: int, all_items: bool) -> int:
    lim = default if limit is None else limit
    if not all_items and not (1 <= lim <= 5000):
        raise InputError("limit must be between 1 and 5000")
    return lim


def check_loop_xor(loop_names: Sequence[str], all_loops: bool) -> None:
    if bool(loop_names) == bool(all_loops):
        raise InputError("specify loop names/patterns or --all (mutually exclusive)")
