"""Isolated subprocess execution, least-privilege environment allowlisting, fd-safe stderr draining, and process-group teardown."""

from __future__ import annotations

import os
import select
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Protocol
from urllib.parse import unquote, urlsplit

from bf import config, models
from bf.models import MAX_BATCH, Error, encode
from bf.proc_io import LineHook as _LineHook
from bf.proc_io import drain_tail as drain_tail
from bf.proc_io import start_fd_thread, write_stdin_fd
from bf.proc_io import stop_proc as stop_proc
from bf.storage import Store, private_dir, relative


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
    *(p for k in ("HTTP", "HTTPS", "NO", "ALL") for p in (f"{k}_PROXY", f"{k.lower()}_proxy")),
)


def _read_stdout_fd(
    dup_fd: int, buf: bytearray, lock: threading.Lock, ov_ev: threading.Event, stop_ev: threading.Event
) -> None:
    poller: select.poll | None = None
    with suppress(OSError, ValueError):
        poller = select.poll()
        poller.register(dup_fd, select.POLLIN)
    try:
        while True:
            done = stop_ev.is_set()
            if poller is not None and not poller.poll(0 if done else 200):
                if done:
                    break
                continue
            chunk = os.read(dup_fd, 65536)
            if not chunk:
                break
            with lock:
                if len(buf) + len(chunk) > MAX_BATCH:
                    ov_ev.set()
                    return
                buf.extend(chunk)
    except (OSError, ValueError):
        pass
    finally:
        with suppress(OSError):
            os.close(dup_fd)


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
    on_stderr_line: _LineHook | None = None,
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
                in_t = start_fd_thread(in_dup, write_stdin_fd, stdin_data, io_stop)
            if proc.stderr is not None:
                err_t, err_snap = drain_tail(proc.stderr, 65536, io_stop, on_line=on_stderr_line, secrets=secrets)
            if proc.stdout is not None:
                out_t = start_fd_thread(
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
    if not is_self_bf:
        config.validate_loop_scripts(store, [*base_argv, *extra_args], name)
    argv = [models.PLACEHOLDER_RE.sub(lambda m: tokens.get(m[1], m[0]), tok) for tok in base_argv]
    if not is_self_bf and argv != list(base_argv):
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


def find_missing_env_from(store: Store, unit_env_from: Sequence[str]) -> list[str]:
    """Return sorted `env_from` keys absent from both `.env` and the host environment (never returning values)."""
    allowed_keys = tuple(dict.fromkeys(unit_env_from))
    if not allowed_keys:
        return []
    dotenv = config.load_dotenv(store)
    return sorted(
        key
        for key in allowed_keys
        if not config.is_blocked_env_key(key) and key not in dotenv and os.environ.get(key) is None
    )


def _apply_env_from(store: Store, unit_env_from: Sequence[str], env: dict[str, str], secret_vals: list[str]) -> None:
    # Precedence: private .env > host env > bf.yaml env.
    allowed_keys = tuple(dict.fromkeys(unit_env_from))
    dotenv = config.load_dotenv(store) if allowed_keys else {}
    for key in allowed_keys:
        if config.is_blocked_env_key(key):
            continue
        if key in dotenv:
            env[key] = dotenv[key]
            if len(dotenv[key]) >= 8:
                secret_vals.append(dotenv[key])
        elif (host_val := os.environ.get(key)) is not None:
            env[key] = host_val
            if len(host_val) >= 8:
                secret_vals.append(host_val)


def _sanitize_host_path(raw_path: str) -> str:
    """Drop empty or relative segments from inherited `PATH` so `cwd` never hijacks bare executables."""
    return os.pathsep.join(entry for entry in raw_path.split(os.pathsep) if entry and Path(entry).is_absolute())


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
                if cleaned_path := _sanitize_host_path(val):
                    env[key] = cleaned_path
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

    _apply_env_from(store, unit_env_from, env, secret_vals)
    return env, tuple(dict.fromkeys(secret_vals))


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
    extra_args: Sequence[str] = (),
    create_state: bool = True,
) -> tuple[list[str], dict[str, str], bytes | None, tuple[str, ...]]:
    """Resolve `argv`, build least-privilege `env` + `BF_*`, encode events-only `stdin` JSONL, and return secret values."""
    effective_end = end_iso or start_iso
    if create_state:
        state_root = private_dir(store, ".bf", "state").root
        with suppress(FileNotFoundError):
            private_dir(store, ".bf", "state", name, create=False)
    else:
        try:
            state_root = private_dir(store, ".bf", "state", create=False).root
            with suppress(FileNotFoundError):
                private_dir(store, ".bf", "state", name, create=False)
        except FileNotFoundError:
            state_root = store.root / ".bf" / "state"
    state_dir = str(state_root / name)
    stdin_bytes = b"".join(encode(ev) for ev in events) if events else None
    tokens = {
        "brain": str(store.root),
        "loop": name,
        "state": state_dir,
        "start": start_iso,
        "end": effective_end,
        "trigger": trigger,
        "run": run_id,
    }
    argv = _resolve_unit_argv(store, name, base_argv, tokens, extra_args)
    env, secret_vals = _build_unit_env(store, base_env, unit_env, unit_env_from)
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
    }
    return argv, {**env, **bf_env}, stdin_bytes, secret_vals
