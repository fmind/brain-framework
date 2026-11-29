"""Fd-safe stderr tail draining with incremental redaction, stdin writing, and process-group teardown."""

from __future__ import annotations

import os
import select
import signal
import subprocess
import threading
from collections.abc import Callable, Iterable
from contextlib import suppress
from typing import IO, Any

from bf import models

type LineHook = Callable[[bytes], str | None]


def _trim_incomplete_utf8(raw_prefix: bytes) -> bytes:
    end = len(raw_prefix)
    for back in range(1, min(4, end) + 1):
        b = raw_prefix[end - back]
        if (b & 0xC0) != 0x80:
            expected = 1 if b < 0x80 else (2 if b < 0xE0 else (3 if b < 0xF0 else 4))
            if back < expected:
                end -= back
            break
    return raw_prefix[:end]


class _TailDrainer:
    def __init__(
        self,
        stream: IO[bytes],
        dup_fd: int | None,
        limit: int,
        stop: threading.Event | None,
        on_line: LineHook | None,
        secrets: Iterable[str],
    ) -> None:
        self._stream = stream
        self._dup_fd = dup_fd
        self._limit = limit
        self._stop = stop
        self._on_line = on_line
        self._buf = bytearray()
        self._buf_lock = threading.Lock()
        self._secrets = tuple(sorted({s for s in secrets if len(s) >= 8}, key=len, reverse=True))
        self._keep_chars = max(8192, max((len(s) for s in self._secrets), default=0))
        self._pem = models.PemFilter()
        self._pending = bytearray()
        self._dropping = False
        self._drop_tail = b""

    def _append_redacted(self, raw_line: bytes) -> None:
        if not raw_line.strip():
            return
        safe_text: str | None = None
        if self._on_line is not None:
            with suppress(*models.FAILURES):
                safe_text = self._on_line(raw_line)
        if safe_text is None:
            safe_text = models.redact_secrets(raw_line.decode("utf-8", "replace").strip(), secrets=self._secrets)
        if not safe_text:
            return
        chunk = (safe_text + "\n").encode("utf-8", "replace")
        with self._buf_lock:
            self._buf.extend(chunk)
            if len(self._buf) > self._limit * 2:
                del self._buf[: -self._limit]

    def _emit_normal(self, raw_line: bytes) -> None:
        action = self._pem.filter_line(raw_line.decode("utf-8", "replace"), len(raw_line))
        if action == "redact":
            self._append_redacted(b"[REDACTED]")
        elif action == "pass":
            self._append_redacted(raw_line)

    def _emit_oversized(self, raw_prefix: bytes) -> None:
        raw_text = _trim_incomplete_utf8(raw_prefix).decode("utf-8", "replace")
        action = self._pem.filter_line(raw_text, len(raw_prefix), oversized=True)
        if action == "drop":
            return
        if action == "redact":
            self._append_redacted(b"[REDACTED]")
            return
        prefix = models.redact_truncated_prefix(raw_text, self._keep_chars, secrets=self._secrets)
        self._append_redacted((f"{prefix} [truncated]" if prefix else "[truncated]").encode("utf-8"))

    def _scan_dropped(self, raw_chunk: bytes) -> None:
        if self._pem.scan_dropped(raw_chunk.decode("utf-8", "replace")):
            self._append_redacted(b"[REDACTED]")

    def _consume_dropping(self) -> bool:
        nl = self._pending.find(b"\n")
        if nl == -1:
            scan_bytes = self._drop_tail + bytes(self._pending)
            self._scan_dropped(scan_bytes)
            self._drop_tail = scan_bytes[-160:]
            self._pending.clear()
            return True
        self._scan_dropped(self._drop_tail + bytes(self._pending[:nl]))
        self._drop_tail = b""
        del self._pending[: nl + 1]
        self._dropping = False
        return False

    def _process_chunk(self, chunk: bytes) -> None:
        self._pending.extend(chunk)
        if self._dropping and self._consume_dropping():
            return
        while (nl := self._pending.find(b"\n")) != -1:
            if nl >= 65536:
                self._emit_oversized(bytes(self._pending[:65536]))
                self._scan_dropped(bytes(self._pending[65536 - 160 : nl]))
            else:
                self._emit_normal(bytes(self._pending[:nl]))
            del self._pending[: nl + 1]
        if len(self._pending) >= 65536:
            # Redact the 64 KiB prefix and scan discarded bytes so PEM blocks stay redacted.
            self._emit_oversized(bytes(self._pending[:65536]))
            self._drop_tail = bytes(self._pending[65536 - 160 :])
            self._scan_dropped(self._drop_tail)
            self._drop_tail = self._drop_tail[-160:]
            self._pending.clear()
            self._dropping = True

    def run(self) -> None:
        poller: select.poll | None = None
        if self._dup_fd is not None:
            with suppress(OSError, ValueError):
                poller = select.poll()
                poller.register(self._dup_fd, select.POLLIN)
        try:
            while True:
                done = bool(self._stop and self._stop.is_set())
                if poller is not None and not poller.poll(0 if done else 200):
                    if done:
                        break
                    continue
                chunk = os.read(self._dup_fd, 8192) if self._dup_fd is not None else self._stream.read(8192)
                if not chunk:
                    break
                self._process_chunk(chunk)
            if self._pending and not self._dropping:
                self._emit_normal(bytes(self._pending))
                self._pending.clear()
            with self._buf_lock:
                del self._buf[: max(0, len(self._buf) - self._limit)]
        except (OSError, ValueError):
            pass
        finally:
            if self._dup_fd is not None:
                with suppress(OSError):
                    os.close(self._dup_fd)

    def snapshot(self) -> str:
        with self._buf_lock:
            return bytes(self._buf[-self._limit :]).decode("utf-8", "replace").strip()


def drain_tail(
    stream: IO[bytes],
    limit: int,
    stop: threading.Event | None = None,
    *,
    on_line: LineHook | None = None,
    secrets: Iterable[str] = (),
) -> tuple[threading.Thread, Callable[[], str]]:
    """Drain a duplicated OS fd of `stream`, redacting lines incrementally before retaining the last `limit` bytes.

    Duplicating the fd eliminates fd-reuse races when `Popen.__exit__` closes the parent pipe after join timeouts,
    and redacting before buffer eviction eliminates boundary-truncation secret leaks.
    """
    dup_fd: int | None = None
    with suppress(OSError, ValueError):
        dup_fd = os.dup(stream.fileno())
    drainer = _TailDrainer(stream, dup_fd, limit, stop, on_line, secrets)
    t = threading.Thread(target=drainer.run, daemon=True)
    try:
        t.start()
    except BaseException:
        if dup_fd is not None:
            with suppress(OSError):
                os.close(dup_fd)
        raise
    return t, drainer.snapshot


def stop_proc(proc: subprocess.Popen[bytes], wait: float = 2.0) -> int:
    """Terminate a subprocess process group (`SIGTERM`, then `SIGKILL` after `wait`s)."""
    for sig, timeout_s in ((signal.SIGTERM, wait), (signal.SIGKILL, 2.0)):
        with suppress(OSError):
            if proc.poll() is None:
                os.killpg(proc.pid, sig)
        with suppress(OSError, subprocess.TimeoutExpired):
            return proc.wait(timeout=timeout_s)
    return -1 if proc.returncode is None else proc.returncode


def write_stdin_fd(dup_fd: int, data: bytes, stop_ev: threading.Event) -> None:
    """Write `data` to non-blocking duplicated stdin fd `dup_fd`, closing it on exit."""
    poller: select.poll | None = None
    with suppress(OSError, ValueError):
        os.set_blocking(dup_fd, False)
        poller = select.poll()
        poller.register(dup_fd, select.POLLOUT)
    try:
        view = memoryview(data)
        off, total = 0, len(view)
        while off < total and not stop_ev.is_set():
            if poller is not None and not poller.poll(200):
                continue
            try:
                written = os.write(dup_fd, view[off : off + 65536])
            except BlockingIOError:
                continue
            if written <= 0:
                break
            off += written
    except (OSError, ValueError):
        pass
    finally:
        with suppress(OSError):
            os.close(dup_fd)


def start_fd_thread(dup_fd: int, target: Callable[..., None], *args: Any) -> threading.Thread:
    """Start a daemon thread owning `dup_fd`, closing `dup_fd` if thread creation fails."""
    t = threading.Thread(target=target, args=(dup_fd, *args), daemon=True)
    try:
        t.start()
    except BaseException:
        with suppress(OSError):
            os.close(dup_fd)
        raise
    return t
