"""Isolated subprocess execution, least-privilege environment allowlisting, fd-safe stderr draining, and process-group teardown."""

from __future__ import annotations

import os
import select
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Generator, Iterable, Mapping, Sequence
from contextlib import closing, suppress
from pathlib import Path
from typing import IO, Any, Literal, Protocol
from urllib.parse import unquote, urlsplit

from bf import config, models
from bf.models import MAX_BATCH, Error, terminal
from bf.storage import Store, private_dir, relative

type LineHook = Callable[[bytes], str | None]


class StopFlag(Protocol):
    """Lock-free or event-based cancellation flag (`threading.Event` or signal-safe boolean flag)."""

    def is_set(self) -> bool: ...
    def set(self) -> None: ...


_S_XDG = ("CONFIG", "DATA", "CACHE", "STATE")
_PROXY_ENV_KEYS = frozenset(p for k in ("HTTP", "HTTPS", "NO", "ALL") for p in (f"{k}_PROXY", f"{k.lower()}_proxy"))
# Minimal non-credential allowlist; secrets must opt in via env_from.
_ENV_ALLOWLIST = (
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "TMPDIR",
    "SHELL",
    "TERM",
    "TZ",
    "NO_COLOR",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
    *(f"XDG_{k}_HOME" for k in _S_XDG),
    "XDG_RUNTIME_DIR",
    *sorted(_PROXY_ENV_KEYS),
)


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


def _iter_fd_chunks(
    dup_fd: int | None, chunk_size: int, stop_ev: threading.Event | None, *, stream: IO[bytes] | None = None
) -> Generator[bytes]:
    """Yield chunks from `dup_fd` (polling until `stop_ev` drains) or fallback `stream`, closing `dup_fd` on exit."""
    poller: select.poll | None = None
    if dup_fd is not None:
        with suppress(OSError, ValueError):
            poller = select.poll()
            poller.register(dup_fd, select.POLLIN)
    try:
        while True:
            done = bool(stop_ev and stop_ev.is_set())
            if poller is not None and not poller.poll(0 if done else 200):
                if done:
                    break
                continue
            chunk = os.read(dup_fd, chunk_size) if dup_fd is not None else (stream.read(chunk_size) if stream else b"")
            if not chunk:
                break
            yield chunk
    except (OSError, ValueError):
        pass
    finally:
        if dup_fd is not None:
            with suppress(OSError):
                os.close(dup_fd)


def _start_fd_thread(dup_fd: int | None, target: Callable[..., None], *args: Any) -> threading.Thread:
    """Start a daemon thread owning `dup_fd`, closing `dup_fd` if thread creation fails."""
    t = threading.Thread(target=target, args=(dup_fd, *args), daemon=True)
    try:
        t.start()
    except BaseException:
        if dup_fd is not None:
            with suppress(OSError):
                os.close(dup_fd)
        raise
    return t


class _TailDrainer:
    def __init__(
        self,
        stream: IO[bytes],
        limit: int,
        stop: threading.Event | None,
        on_line: LineHook | None,
        secrets: Iterable[str],
    ) -> None:
        self._stream = stream
        self._limit = limit
        self._stop = stop
        self._on_line = on_line
        self._buf = bytearray()
        self._buf_lock = threading.Lock()
        self._secrets = models.normalize_secrets(secrets)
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

    def _emit_line(self, raw: bytes, *, oversized: bool = False) -> None:
        raw_text = (_trim_incomplete_utf8(raw) if oversized else raw).decode("utf-8", "replace")
        action = self._pem.filter_line(raw_text, len(raw), oversized=oversized)
        if action == "redact":
            self._append_redacted(b"[REDACTED]")
        elif action == "pass":
            if oversized:
                prefix = models.redact_truncated_prefix(raw_text, self._keep_chars, secrets=self._secrets)
                self._append_redacted((f"{prefix} [truncated]" if prefix else "[truncated]").encode("utf-8"))
            else:
                self._append_redacted(raw)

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
                self._emit_line(bytes(self._pending[:65536]), oversized=True)
                self._scan_dropped(bytes(self._pending[65536 - 160 : nl]))
            else:
                self._emit_line(bytes(self._pending[:nl]))
            del self._pending[: nl + 1]
        if len(self._pending) >= 65536:
            # Redact the 64 KiB prefix and scan discarded bytes so PEM blocks stay redacted.
            self._emit_line(bytes(self._pending[:65536]), oversized=True)
            self._drop_tail = bytes(self._pending[65536 - 160 :])
            self._scan_dropped(self._drop_tail)
            self._drop_tail = self._drop_tail[-160:]
            self._pending.clear()
            self._dropping = True

    def run(self, dup_fd: int | None) -> None:
        with closing(_iter_fd_chunks(dup_fd, 8192, self._stop, stream=self._stream)) as chunks:
            for chunk in chunks:
                self._process_chunk(chunk)
        if self._pending and not self._dropping:
            self._emit_line(bytes(self._pending))
            self._pending.clear()
        with self._buf_lock:
            del self._buf[: max(0, len(self._buf) - self._limit)]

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
    drainer = _TailDrainer(stream, limit, stop, on_line, secrets)
    return _start_fd_thread(dup_fd, drainer.run), drainer.snapshot


def _wait_unreaped(pid: int, timeout_s: float) -> Literal["exited", "reaped", "timeout", "unsupported"]:
    """Wait up to `timeout_s` for child `pid` to exit without reaping it (keeps PID pinned for safe `killpg`)."""
    deadline = time.monotonic() + max(0.0, timeout_s)
    waitid = getattr(os, "waitid", None)
    if waitid is None:
        return "unsupported"
    flags = os.WEXITED | os.WNOWAIT | os.WNOHANG
    while True:
        try:
            if waitid(os.P_PID, pid, flags) is not None:
                return "exited"
        except ChildProcessError:
            return "reaped"
        except OSError:
            return "unsupported"
        if (rem := deadline - time.monotonic()) <= 0:
            return "timeout"
        time.sleep(min(0.02, rem))


def stop_proc(proc: subprocess.Popen[bytes], wait: float = 2.0) -> int:
    """Terminate a subprocess process group (`SIGTERM`, then `SIGKILL` after `wait`s, cleaning surviving grandchildren)."""
    if (rc := proc.poll()) is not None:
        return rc
    with suppress(OSError):
        os.killpg(proc.pid, signal.SIGTERM)
    state = _wait_unreaped(proc.pid, wait)
    if state == "exited":
        # Process leader exited while PID is still unreaped; SIGKILL any orphaned grandchildren in its pgrp.
        with suppress(OSError):
            os.killpg(proc.pid, 0)
            time.sleep(0.05)
            os.killpg(proc.pid, signal.SIGKILL)
    elif state == "unsupported":
        try:
            return proc.wait(timeout=max(0.0, wait))
        except subprocess.TimeoutExpired:
            if proc.poll() is None:
                with suppress(OSError):
                    os.killpg(proc.pid, signal.SIGKILL)
    elif state == "timeout" and proc.poll() is None:
        with suppress(OSError):
            os.killpg(proc.pid, signal.SIGKILL)
    with suppress(OSError, subprocess.TimeoutExpired):
        return proc.wait(timeout=2.0)
    return -1 if proc.returncode is None else int(proc.returncode)


def _write_stdin_fd(dup_fd: int, data: bytes, stop_ev: threading.Event) -> None:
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


def _read_stdout_fd(
    dup_fd: int, buf: bytearray, lock: threading.Lock, ov_ev: threading.Event, stop_ev: threading.Event
) -> None:
    with closing(_iter_fd_chunks(dup_fd, 65536, stop_ev)) as chunks:
        for chunk in chunks:
            with lock:
                if len(buf) + len(chunk) > MAX_BATCH:
                    ov_ev.set()
                    return
                buf.extend(chunk)


def _wait_for_proc(
    proc: subprocess.Popen[bytes],
    deadline: float,
    timeout: int,
    stop_event: StopFlag | None,
    ov_ev: threading.Event,
    ov_msg: str,
) -> tuple[int, tuple[int, bytes, str] | None]:
    while True:
        if stop_event is not None and stop_event.is_set():
            stop_proc(proc)
            return 0, (130, b"", "stopped")
        if ov_ev.is_set():
            stop_proc(proc)
            return 0, (1, b"", ov_msg)
        if (rem := deadline - time.monotonic()) <= 0:
            stop_proc(proc)
            return 0, (124, b"", f"timed out after {timeout}s")
        with suppress(subprocess.TimeoutExpired):
            return proc.wait(timeout=min(0.1, rem)), None


def exec_argv(
    argv: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
    timeout: int,
    stdin_data: bytes | None = None,
    stop_event: StopFlag | None = None,
    on_stderr_line: LineHook | None = None,
    secrets: Iterable[str] = (),
) -> tuple[int, bytes, str]:
    """Run literal `argv` in a dedicated process group with optional stdin, bounded stdio, and clean teardown."""
    if not argv:
        raise Error("empty command argv")
    if stop_event is not None and stop_event.is_set():
        return 130, b"", "stopped"
    pipe = subprocess.PIPE
    deadline, out_buf, out_lock = time.monotonic() + timeout, bytearray(), threading.Lock()
    ov_ev, io_stop = threading.Event(), threading.Event()
    ov_msg = f"output exceeds {MAX_BATCH} bytes"
    try:
        proc = subprocess.Popen(  # noqa: S603
            list(argv),
            cwd=cwd,
            env=dict(env),
            stdin=pipe if stdin_data is not None else subprocess.DEVNULL,
            stdout=pipe,
            stderr=pipe,
            start_new_session=True,
        )
    except (OSError, ValueError) as error:
        return 127, b"", models.failure(error)
    with proc:
        in_t: threading.Thread | None = None
        out_t: threading.Thread | None = None
        err_t: threading.Thread | None = None
        err_snap: Callable[[], str] | None = None
        try:
            if stdin_data is not None and proc.stdin is not None:
                in_dup = os.dup(proc.stdin.fileno())
                proc.stdin.close()
                proc.stdin = None
                in_t = _start_fd_thread(in_dup, _write_stdin_fd, stdin_data, io_stop)
            if proc.stderr is not None:
                err_t, err_snap = drain_tail(proc.stderr, 65536, io_stop, on_line=on_stderr_line, secrets=secrets)
            if proc.stdout is not None:
                out_t = _start_fd_thread(
                    os.dup(proc.stdout.fileno()), _read_stdout_fd, out_buf, out_lock, ov_ev, io_stop
                )
            rc, early = _wait_for_proc(proc, deadline, timeout, stop_event, ov_ev, ov_msg)
            if early is not None:
                return early
        except BaseException:
            stop_proc(proc)
            raise
        finally:
            io_stop.set()
            for t in (out_t, in_t, err_t):
                if t is not None:
                    t.join(timeout=2)
        with out_lock:
            out_bytes = bytes(out_buf)
        return (1, b"", ov_msg) if ov_ev.is_set() else (rc, out_bytes, err_snap() if err_snap is not None else "")


def _resolve_unit_argv(
    store: Store,
    name: str,
    base_argv: Sequence[str],
    tokens: Mapping[str, str],
    extra_args: Sequence[str],
) -> list[str]:
    is_self_bf = bool(base_argv and base_argv[0] == "bf")
    config.validate_loop_scripts(store, [*base_argv, *extra_args], name)
    argv = [models.PLACEHOLDER_RE.sub(lambda m: tokens.get(m[1], m[0]), tok) for tok in base_argv]
    if argv != list(base_argv):
        config.validate_loop_scripts(store, argv, name)
    if is_self_bf:
        argv = [sys.executable, "-P", "-E", "-m", "bf", *argv[1:]]
    elif argv and "/" in argv[0] and not Path(argv[0]).is_absolute():
        cleaned = argv[0].removeprefix("./")
        argv[0] = str(store.root.joinpath(*relative(cleaned)))
    return [*argv, *extra_args] if extra_args else argv


def _collect_proxy_secrets(val: str, secret_vals: list[str]) -> None:
    with suppress(ValueError):
        parsed_proxy = urlsplit(val if "://" in val else f"http://{val}")
        if pw := parsed_proxy.password:
            if len(pw) >= 8:
                secret_vals.append(pw)
            if (unq := unquote(pw)) != pw and len(unq) >= 8:
                secret_vals.append(unq)


def _resolve_env_from(store: Store, unit_env_from: Sequence[str]) -> tuple[dict[str, str], list[str]]:
    # Precedence: private .env > host env > bf.yaml env.
    allowed_keys = tuple(dict.fromkeys(unit_env_from))
    if not allowed_keys:
        return {}, []
    dotenv = config.load_dotenv(store)
    found: dict[str, str] = {}
    missing: list[str] = []
    for key in allowed_keys:
        if config.is_blocked_env_key(key):
            continue
        if key in dotenv:
            found[key] = dotenv[key]
        elif (host_val := os.environ.get(key)) is not None:
            found[key] = host_val
        else:
            missing.append(key)
    return found, sorted(missing)


def find_missing_env_from(store: Store, unit_env_from: Sequence[str]) -> list[str]:
    """Return sorted `env_from` keys absent from both `.env` and the host environment (never returning values)."""
    return _resolve_env_from(store, unit_env_from)[1]


def _build_unit_env(
    store: Store,
    base_env: Mapping[str, str] | None,
    unit_env: Mapping[str, str] | None,
    unit_env_from: Sequence[str],
) -> tuple[dict[str, str], tuple[str, ...]]:
    env: dict[str, str] = {}
    secret_vals: list[str] = []
    for key in _ENV_ALLOWLIST:
        if val := os.environ.get(key):
            if key == "PATH":
                # Drop empty or relative segments from inherited PATH so cwd never hijacks bare executables.
                if cleaned := os.pathsep.join(p for p in val.split(os.pathsep) if p and Path(p).is_absolute()):
                    env[key] = cleaned
                continue
            env[key] = val
            if key in _PROXY_ENV_KEYS:
                _collect_proxy_secrets(val, secret_vals)

    # Precedence: loop env > brain env; empty string unsets a key.
    for layer in (base_env or {}, unit_env or {}):
        for k, v in layer.items():
            if not config.is_blocked_env_key(k):
                if v == "":
                    env.pop(k, None)
                else:
                    env[k] = v

    found, _ = _resolve_env_from(store, unit_env_from)
    env.update(found)
    secret_vals.extend(val for val in found.values() if len(val) >= 8)
    return env, tuple(dict.fromkeys(secret_vals))


_MAX_CHANGED_REFS = 512
_MAX_CHANGED_REFS_BYTES = 60_000


def _collect_changed_refs(events: Sequence[dict[str, object]]) -> str | None:
    saw = False
    ordered: list[str] = []
    seen: set[str] = set()
    for ev in events:
        if ev.get("kind") != "records.ingested":
            continue
        saw = True
        data = ev.get("data")
        if not isinstance(data, Mapping) or data.get("refs_truncated") is True:
            return None
        has_lists = isinstance(data.get("added_refs"), list) or isinstance(data.get("updated_refs"), list)
        if not has_lists:
            if data.get("added") == 0 and data.get("updated") == 0:
                continue
            return None
        for key in ("added_refs", "updated_refs"):
            for item in data.get(key) or ():
                if isinstance(item, str) and ":" in item and len(item) <= 512 and item not in seen:
                    seen.add(item)
                    ordered.append(item)
                    if len(ordered) > _MAX_CHANGED_REFS:
                        return None
    if not saw:
        return None
    encoded = terminal(ordered).rstrip(b"\n").decode("utf-8")
    return encoded if len(encoded.encode("utf-8")) <= _MAX_CHANGED_REFS_BYTES else None


def resolve_gate_argv(
    store: Store,
    name: str,
    gate_argv: Sequence[str],
    tokens: Mapping[str, str],
) -> list[str]:
    """Resolve and validate a loop's declarative `gate:` argv against brain confinement rules."""
    return _resolve_unit_argv(store, name, gate_argv, tokens, ())


def _apply_isolated_home(
    store: Store, name: str, state_dir: str, env: dict[str, str], bf_env: dict[str, str], *, create_state: bool
) -> None:
    iso_home = Path(state_dir) / "home"
    if create_state:
        for sub in ((), (".config",), (".cache",), (".local", "share"), (".local", "state")):
            private_dir(store, ".bf", "state", name, "home", *sub, create=True)
    env.pop("XDG_RUNTIME_DIR", None)
    bf_env["HOME"] = str(iso_home)
    bf_env["XDG_CONFIG_HOME"] = str(iso_home / ".config")
    bf_env["XDG_CACHE_HOME"] = str(iso_home / ".cache")
    bf_env["XDG_DATA_HOME"] = str(iso_home / ".local" / "share")
    bf_env["XDG_STATE_HOME"] = str(iso_home / ".local" / "state")


def prepare_unit(
    store: Store,
    name: str,
    base_argv: Sequence[str],
    run_id: str,
    start_iso: str,
    *,
    trigger: str = "manual",
    end_iso: str = "",
    events: Sequence[dict[str, object]] = (),
    events_missed: int = 0,
    base_env: Mapping[str, str] | None = None,
    unit_env: Mapping[str, str] | None = None,
    unit_env_from: Sequence[str] = (),
    unit_view: str = "",
    unit_home: Literal["inherit", "isolated"] = "inherit",
    schedule_names: Sequence[str] = (),
    extra_args: Sequence[str] = (),
    create_state: bool = True,
) -> tuple[list[str], dict[str, str], bytes | None, tuple[str, ...]]:
    """Resolve `argv`, build least-privilege `env` + `BF_*`, encode events-only `stdin` JSONL, and return secret values."""
    effective_end = end_iso or start_iso
    try:
        state_root = private_dir(store, ".bf", "state", create=create_state).root
        with suppress(FileNotFoundError):
            private_dir(store, ".bf", "state", name, create=False)
    except FileNotFoundError:
        state_root = store.root / ".bf" / "state"
    state_dir = str(state_root / name)
    stdin_bytes = b"".join(terminal(ev) for ev in events) if events else None
    tokens = {
        "brain": str(store.root),
        "loop": name,
        "state": state_dir,
        "start": start_iso,
        "end": effective_end,
    }
    argv = _resolve_unit_argv(store, name, base_argv, tokens, extra_args)
    env, secret_vals = _build_unit_env(store, base_env, unit_env, unit_env_from)
    changed_refs_json = _collect_changed_refs(events) if events else None
    bf_env = {
        "LC_ALL": "C.UTF-8",
        "LANG": "C.UTF-8",
        "BF_BRAIN": str(store.root),
        "BF_LOOP": name,
        "BF_STATE": state_dir,
        "BF_START": start_iso,
        "BF_END": effective_end,
        "BF_TRIGGER": trigger,
        "BF_RUN": run_id,
        **({"BF_EVENTS_MISSED": str(events_missed)} if events_missed > 0 else {}),
        **({"BF_CHANGED_REFS": changed_refs_json} if changed_refs_json is not None else {}),
        **({"BF_VIEW": unit_view} if unit_view else {}),
        **({"BF_SCHEDULE": ",".join(schedule_names)} if schedule_names else {}),
    }
    if unit_home == "isolated":
        _apply_isolated_home(store, name, state_dir, env, bf_env, create_state=create_state)
    return argv, {**env, **bf_env}, stdin_bytes, secret_vals
