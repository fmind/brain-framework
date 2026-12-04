"""Harness-agnostic UNIX primitives for brain loop runners and conversational assistants."""

from __future__ import annotations

import json
import os
import re
import selectors
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import IO

from bf.models import NAME_RE, Error
from bf.proc_io import stop_proc
from bf.safe_io import private_lock, read_private_json, write_private_json

__all__ = [
    "CONV_ID_RE",
    "DEFAULT_RESUME_MAX_TURNS",
    "DEFAULT_RESUME_TTL",
    "ThreadStore",
    "parse_duration",
    "parse_invocation_stdin",
    "read_invocation_stdin",
    "render_prompt_template",
    "resolve_state_dir",
    "run_subprocess_bounded",
]

CONV_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{7,127}")
_DUR_RE = re.compile(r"^(\d+)([smhd])$")
_PLACEHOLDER_RE = re.compile(r"\{\{([a-zA-Z0-9_.-]+)\}\}")
_ENV_FIELDS = (
    ("BF_LOOP", "loop"),
    ("BF_RUN", "run"),
    ("BF_TRIGGER", "trigger"),
    ("BF_START", "start"),
    ("BF_END", "end"),
)
DEFAULT_RESUME_TTL = 86_400
DEFAULT_RESUME_MAX_TURNS = 12
MAX_STDIN_BYTES = 2 << 20
MAX_THREADS_BYTES = 1 << 20
MAX_STDOUT_BYTES = 16 << 20
MAX_STDERR_BYTES = 256 << 10


def parse_duration(raw: object, default: int) -> int:
    """Parse a compact duration (`30s`, `12m`, `24h`, `7d`) or non-negative integer seconds."""
    if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
        return raw
    if isinstance(raw, str) and (match := _DUR_RE.fullmatch(raw.strip().lower())):
        mult = {"s": 1, "m": 60, "h": 3600, "d": 86_400}[match.group(2)]
        return int(match.group(1)) * mult
    return default


def _env_context(env: Mapping[str, str] | None) -> dict[str, object]:
    source = os.environ if env is None else env
    base: dict[str, object] = {}
    for env_key, ctx_key in _ENV_FIELDS:
        if val := source.get(env_key, "").strip():
            base[ctx_key] = val
    if (missed := source.get("BF_EVENTS_MISSED", "").strip()) and missed.isdigit():
        base["events_missed"] = int(missed)
    return base


def _classify_single_dict(base: dict[str, object], loaded: dict[str, object]) -> dict[str, object]:
    if type(loaded.get("seq")) is int and isinstance(loaded.get("kind"), str) and isinstance(loaded.get("source"), str):
        return {**base, "trigger": str(base.get("trigger") or "event"), "events": [loaded]}
    return {**base, **loaded}


def parse_invocation_stdin(raw: str, *, env: Mapping[str, str] | None = None) -> dict[str, object]:
    """Parse either a single JSON context object or a `bf` JSONL event batch merged with `BF_*` env vars."""
    base = _env_context(env)
    stripped = raw.strip()
    if not stripped:
        return base
    lines = [ln for ln in stripped.split("\n") if ln.strip()]
    if len(lines) == 1:
        try:
            loaded = json.loads(lines[0])
        except ValueError as err:
            raise Error("invocation stdin is not valid JSON") from err
        if not isinstance(loaded, dict):
            raise Error("invocation stdin must contain a JSON object")
        return _classify_single_dict(base, loaded)
    try:
        whole = json.loads(stripped)
        if isinstance(whole, dict):
            return _classify_single_dict(base, whole)
    except ValueError:
        pass
    events: list[dict[str, object]] = []
    for line in lines:
        try:
            item = json.loads(line)
        except ValueError as err:
            raise Error("invocation stdin event line is not valid JSON") from err
        if not isinstance(item, dict):
            raise Error("invocation stdin event line must be a JSON object")
        events.append(item)
    return {**base, "trigger": str(base.get("trigger") or "event"), "events": events}


def read_invocation_stdin(
    *,
    limit: int = MAX_STDIN_BYTES,
    stream: IO[str] | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, object]:
    """Read at most `limit` UTF-8 bytes from `stream` (default `sys.stdin`) and parse the loop invocation."""
    source = sys.stdin if stream is None else stream
    raw = source.read(limit + 1)
    if len(raw.encode("utf-8")) > limit:
        raise Error(f"invocation stdin exceeds {limit} bytes")
    return parse_invocation_stdin(raw, env=env)


def resolve_state_dir(
    brain: str | Path,
    loop_name: str,
    *,
    env: Mapping[str, str] | None = None,
) -> Path | None:
    """Resolve a loop state directory strictly confined inside `<brain>/.bf/`."""
    brain_text = str(brain).strip()
    if not brain_text:
        return None
    brain_root = Path(brain_text).resolve()
    brain_bf = (brain_root / ".bf").resolve()
    source = os.environ if env is None else env
    if raw_state := source.get("BF_STATE", "").strip():
        cand = Path(raw_state)
        if cand.is_absolute() and not cand.is_symlink():
            with suppress(OSError):
                if cand.resolve().is_relative_to(brain_bf):
                    return cand
    if NAME_RE.fullmatch(loop_name):
        return brain_root / ".bf" / "state" / loop_name
    return None


def render_prompt_template(
    template: str,
    variables: Mapping[str, str],
    *,
    escape_tag: str = "untrusted_data",
) -> str:
    """Render `{{key}}` placeholders in a single pass while neutralizing closing `</escape_tag>` tags."""
    close_re = re.compile(rf"</\s*{re.escape(escape_tag)}\s*>", re.IGNORECASE) if escape_tag else None

    def _substitute(match: re.Match[str]) -> str:
        key = match.group(1)
        if key not in variables:
            return match.group(0)
        value = variables[key]
        return close_re.sub(f"&lt;/{escape_tag}&gt;", value) if close_re is not None else value

    return _PLACEHOLDER_RE.sub(_substitute, template)


class ThreadStore:
    """Locked `0700`/`0600` per-conversation resume state stored under `<state_dir>/threads.json`."""

    def __init__(
        self,
        state_dir: Path,
        *,
        filename: str = "threads.json",
        max_entries: int = 200,
        max_bytes: int = MAX_THREADS_BYTES,
    ) -> None:
        self._path = state_dir / filename
        self._lock_path = state_dir / f".{Path(filename).stem}.lock"
        self._max_entries = max(1, max_entries)
        self._max_bytes = max_bytes

    def _load(self, *, strict: bool = False) -> dict[str, dict[str, object]]:
        raw = read_private_json(self._path, limit=self._max_bytes, strict=strict)
        return {k: v for k, v in raw.items() if isinstance(v, dict)}

    def _save(self, data: dict[str, dict[str, object]]) -> None:
        if len(data) > self._max_entries:
            ordered = sorted(
                data.items(),
                key=lambda item: str(item[1].get("updated") or ""),
                reverse=True,
            )
            data = dict(ordered[: self._max_entries])
        write_private_json(self._path, data)

    def lookup(
        self,
        conversation: str,
        *,
        ttl_seconds: int = DEFAULT_RESUME_TTL,
        max_turns: int = DEFAULT_RESUME_MAX_TURNS,
        now: datetime | None = None,
    ) -> tuple[str, int] | None:
        """Return `(conversation_id, turns)` when an entry is valid and within TTL/turn bounds."""
        if not conversation or ttl_seconds <= 0 or max_turns <= 0:
            return None
        entry = self._load().get(conversation)
        if not isinstance(entry, dict):
            return None
        cid, raw_turns, raw_ts = entry.get("conversation_id"), entry.get("turns"), entry.get("updated")
        if (
            not isinstance(cid, str)
            or not CONV_ID_RE.fullmatch(cid)
            or not isinstance(raw_turns, int)
            or isinstance(raw_turns, bool)
            or raw_turns < 0
            or raw_turns >= max_turns
            or not isinstance(raw_ts, str)
        ):
            return None
        try:
            updated = datetime.fromisoformat(raw_ts)
        except ValueError:
            return None
        if updated.tzinfo is None:
            return None
        current = datetime.now(UTC) if now is None else now.astimezone(UTC)
        if current - updated.astimezone(UTC) > timedelta(seconds=ttl_seconds):
            return None
        return cid, raw_turns

    def record(
        self,
        conversation: str,
        conversation_id: str,
        *,
        turns: int,
        now: datetime | None = None,
    ) -> None:
        """Persist or refresh a validated thread resume entry under an exclusive lock."""
        if not conversation or not CONV_ID_RE.fullmatch(conversation_id):
            return
        stamp = (datetime.now(UTC) if now is None else now.astimezone(UTC)).isoformat().replace("+00:00", "Z")
        with private_lock(self._lock_path):
            threads = self._load(strict=True)
            threads[conversation] = {"conversation_id": conversation_id, "turns": max(1, turns), "updated": stamp}
            self._save(threads)

    def clear(self, conversation: str) -> None:
        """Remove a conversation's resume entry under an exclusive lock."""
        if not conversation:
            return
        with private_lock(self._lock_path):
            threads = self._load(strict=True)
            if threads.pop(conversation, None) is not None:
                self._save(threads)


def _step_selector_io(
    key: selectors.SelectorKey,
    sel: selectors.BaseSelector,
    proc: subprocess.Popen[bytes],
    in_view: memoryview,
    in_offset: int,
    exe_name: str,
) -> int:
    if key.data == "stdin":
        if proc.stdin is None:
            return in_offset
        try:
            written = os.write(key.fd, in_view[in_offset : in_offset + 65_536])
        except BlockingIOError:
            return in_offset
        except BrokenPipeError:
            sel.unregister(key.fileobj)
            with suppress(OSError):
                proc.stdin.close()
            return in_offset
        in_offset += written
        if in_offset >= len(in_view):
            sel.unregister(key.fileobj)
            with suppress(OSError):
                proc.stdin.close()
        return in_offset
    _tag, buf, bound = key.data
    try:
        chunk = os.read(key.fd, 65_536)
    except BlockingIOError:
        return in_offset
    if not chunk:
        sel.unregister(key.fileobj)
        return in_offset
    buf.extend(chunk)
    if len(buf) > bound:
        raise Error(f"{exe_name} output exceeded {bound} bytes")
    return in_offset


def run_subprocess_bounded(
    argv: Sequence[str],
    *,
    payload: bytes = b"",
    cwd: Path,
    env: Mapping[str, str],
    timeout: float,
    stdout_limit: int = MAX_STDOUT_BYTES,
    stderr_limit: int = MAX_STDERR_BYTES,
) -> subprocess.CompletedProcess[bytes]:
    """Run `argv` with bounded stdin/stdout/stderr pipes, wall-clock timeout, and process-group teardown."""
    cmd = list(argv)
    if not cmd:
        raise Error("argv must not be empty")
    exe_name = Path(cmd[0]).name
    proc = subprocess.Popen(  # noqa: S603
        cmd,
        cwd=str(cwd),
        env=dict(env),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    if proc.stdin is None or proc.stdout is None or proc.stderr is None:
        stop_proc(proc)
        raise Error(f"{exe_name}: failed to open subprocess pipes")
    out_buf, err_buf = bytearray(), bytearray()
    in_view, in_offset = memoryview(payload), 0
    deadline = time.monotonic() + max(0.05, timeout)
    try:
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            os.set_blocking(stream.fileno(), False)
        with selectors.DefaultSelector() as sel:
            if payload:
                sel.register(proc.stdin, selectors.EVENT_WRITE, "stdin")
            else:
                proc.stdin.close()
            sel.register(proc.stdout, selectors.EVENT_READ, ("stdout", out_buf, stdout_limit))
            sel.register(proc.stderr, selectors.EVENT_READ, ("stderr", err_buf, stderr_limit))
            while sel.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(cmd, timeout, output=bytes(out_buf), stderr=bytes(err_buf))
                for key, _ in sel.select(timeout=min(0.25, remaining)):
                    in_offset = _step_selector_io(key, sel, proc, in_view, in_offset, exe_name)
        rem = max(0.05, deadline - time.monotonic())
        rc = proc.wait(timeout=rem)
        return subprocess.CompletedProcess(cmd, rc, bytes(out_buf), bytes(err_buf))
    except BaseException:
        stop_proc(proc)
        raise
    finally:
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            with suppress(OSError):
                stream.close()
