"""Long-running daemon loop supervisor (`DaemonStream`) for `loops.<name>` with `mode: daemon`."""

from __future__ import annotations

import os
import random
import select
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from datetime import UTC, datetime
from typing import Any

from bf import config, events, loop_exec, models, proc, state
from bf.config import LoopSpec
from bf.models import BusyError, Error, now_utc, redact_secrets, safe_error
from bf.storage import Store, loop_lock

type _EventCallback = Callable[[str, dict[str, Any]], None]

_HEALTHY_SECS = 30.0
_DAEMON_MAX_BACKOFF = 300.0


class DaemonStream:
    """Supervise one long-running `loops.<name>` with `mode: daemon` under `.bf/locks/loop-<name>.lock`."""

    def __init__(
        self,
        store: Store,
        unit: LoopSpec,
        stop_event: threading.Event,
        wake_event: threading.Event,
        *,
        base_env: Mapping[str, str] | None = None,
        on_event: _EventCallback | None = None,
    ) -> None:
        self.store, self.unit = store, unit
        self.base_env = dict(base_env or {})
        self.stop_event, self.wake_event, self.on_event = stop_event, wake_event, on_event
        self.retry_wake = threading.Event()
        self._in_backoff = threading.Event()
        self._lock, self.proc = threading.Lock(), None
        self.thread = threading.Thread(target=self._loop, name=f"bf-loop-{unit.name}", daemon=True)

    def start(self) -> None:
        self.thread.start()

    @property
    def in_backoff(self) -> bool:
        """Return True while the daemon supervisor is sleeping in retry backoff."""
        return self._in_backoff.is_set()

    def wake_backoff(self) -> None:
        """Interrupt retry backoff (e.g. after laptop suspend/wake) so the daemon restarts promptly."""
        self.retry_wake.set()

    def _stop_child_locked(self, child: subprocess.Popen[bytes]) -> int:
        rc = proc.stop_proc(child)
        if self.proc is child:
            self.proc = None
        return rc

    def _stop_child(self, child: subprocess.Popen[bytes]) -> int:
        """Stop and reap `child` under `self._lock`, clearing `self.proc` once reaped."""
        with self._lock:
            return self._stop_child_locked(child)

    def _wait_child(self, child: subprocess.Popen[bytes]) -> int:
        """Wait for `child` to exit without holding `self._lock`, stopping it if `stop_event` fires."""
        while True:
            with self._lock:
                if (rc := child.poll()) is not None:
                    if self.proc is child:
                        self.proc = None
                    return rc
                if self.stop_event.is_set():
                    return self._stop_child_locked(child)
            self.stop_event.wait(0.05)

    def signal_stop(self) -> None:
        """Send SIGTERM to the active daemon process group without blocking."""
        self.stop_event.set()
        self.retry_wake.set()
        with self._lock:
            child = self.proc
            if child is not None and child.poll() is None:
                with suppress(OSError):
                    os.killpg(child.pid, signal.SIGTERM)

    def terminate(self) -> None:
        self.stop_event.set()
        self.retry_wake.set()
        with self._lock:
            if (child := self.proc) is not None and child.poll() is None:
                self._stop_child_locked(child)
        if self.thread.is_alive() and threading.current_thread() is not self.thread:
            self.thread.join(timeout=6)

    def _notify(self, state_lbl: str, error: str = "") -> None:
        if self.on_event is not None:
            ok = state_lbl == "deferred" or (state_lbl in {"started", "healthy", "stopped"} and not error)
            self.on_event(
                "watch.daemon",
                {"loop": self.unit.name, "state": state_lbl, "ok": ok, **({"error": error} if error else {})},
            )

    def _record(
        self, run_id: str, now_iso: str, t0: float, code: int, err: str, stderr: str = "", secrets: Sequence[str] = ()
    ) -> int:
        ms = max(0, int((time.monotonic() - t0) * 1000))
        loop_exec.record_run(
            self.store,
            self.unit.name,
            run_id,
            now_iso,
            ended=datetime.now(UTC),
            dur_ms=ms,
            code=code,
            err_msg=err,
            stderr=stderr,
            trigger="daemon",
            secrets=secrets,
        )
        return ms

    def _mark_healthy(self, child: subprocess.Popen[bytes], run_lock: threading.Lock, exited: threading.Event) -> None:
        with run_lock:
            with self._lock:
                still_alive = child.poll() is None
            if exited.is_set() or self.stop_event.is_set() or not still_alive:
                return
            ts = now_utc()
            with suppress(Error, OSError):
                state.mark_unit_state(
                    self.store,
                    self.unit.name,
                    status="running",
                    updated=ts,
                    last_success=ts,
                    consecutive_failures=0,
                    deferred_since="",
                    error="",
                )
        self._notify("healthy")

    def _handle_stdout_overflow(self, child: subprocess.Popen[bytes], run_id: str, secret_vals: tuple[str, ...]) -> str:
        overflow_err = f"output line exceeds {models.MAX_BATCH} bytes"
        state.append_loop_stderr(self.store, self.unit.name, run_id, overflow_err.encode(), secrets=secret_vals)
        self._stop_child(child)
        return overflow_err

    def _emit_stdout_line(self, ln: bytes, run_id: str, label: str, secret_vals: tuple[str, ...]) -> None:
        if not (stripped := ln.strip()) or not self.unit.emit:
            return
        try:
            ev_k, payload = events.parse_emitted_event(stripped, self.unit.emit, label)
            events.append_event(self.store, ev_k, self.unit.name, payload, dedupe=True, secrets=secret_vals)
            self.wake_event.set()
        except Error as err:
            state.append_loop_stderr(self.store, self.unit.name, run_id, safe_error(err, secrets=secret_vals).encode())

    def _stream_stdout(
        self, child: subprocess.Popen[bytes], run_id: str, label: str, secret_vals: tuple[str, ...]
    ) -> str:
        out_s = child.stdout
        if out_s is None:
            return ""
        fd = out_s.fileno()
        poller = select.poll()
        poller.register(fd, select.POLLIN | select.POLLHUP)
        buf = bytearray()
        while not self.stop_event.is_set():
            if not poller.poll(200):
                with self._lock:
                    exited_now = child.poll() is not None
                if exited_now and not poller.poll(0):
                    break
                continue
            try:
                chunk = os.read(fd, 65536)
            except OSError:
                break
            if not chunk:
                break
            buf.extend(chunk)
            while (nl := buf.find(b"\n")) >= 0:
                if nl + 1 > models.MAX_BATCH:
                    return self._handle_stdout_overflow(child, run_id, secret_vals)
                ln = bytes(buf[: nl + 1])
                del buf[: nl + 1]
                self._emit_stdout_line(ln, run_id, label, secret_vals)
            if len(buf) > models.MAX_BATCH:
                return self._handle_stdout_overflow(child, run_id, secret_vals)
        if buf and not self.stop_event.is_set():
            self._emit_stdout_line(bytes(buf), run_id, label, secret_vals)
        return ""

    def _run_child_once(
        self,
        argv: Sequence[str],
        env: Mapping[str, str],
        run_id: str,
        now_iso: str,
        label: str,
        secret_vals: tuple[str, ...],
    ) -> tuple[int, str, str, bool]:
        st, name, pipe = self.store, self.unit.name, subprocess.PIPE
        with subprocess.Popen(  # noqa: S603
            list(argv),
            cwd=st.root,
            env=dict(env),
            stdin=subprocess.DEVNULL,
            stdout=pipe,
            stderr=pipe,
            start_new_session=True,
        ) as child:
            err_stop, run_lock, exited = threading.Event(), threading.Lock(), threading.Event()
            err_t: threading.Thread | None = None
            err_snap: Callable[[], str] | None = None
            health_timer = threading.Timer(_HEALTHY_SECS, self._mark_healthy, args=(child, run_lock, exited))
            health_timer.daemon = True
            try:
                if child.stderr is not None:
                    err_t, err_snap = proc.drain_tail(
                        child.stderr,
                        65536,
                        err_stop,
                        on_line=state.make_stderr_logger(st, name, run_id, secrets=secret_vals),
                        secrets=secret_vals,
                    )
                with self._lock:
                    self.proc, stopping = child, self.stop_event.is_set()
                if stopping:
                    self._stop_child(child)
                    return 0, "", "", True
                state.mark_unit_state(st, name, status="running", updated=now_iso, last_start=now_iso)
                self._notify("started")
                health_timer.start()
                overflow_err = self._stream_stdout(child, run_id, label, secret_vals)
                rc = self._wait_child(child)
            except BaseException:
                self._stop_child(child)
                raise
            finally:
                health_timer.cancel()
                with run_lock:
                    exited.set()
                err_stop.set()
                if err_t is not None:
                    err_t.join(timeout=2)
            return rc, overflow_err, err_snap() if err_snap is not None else "", False

    def _record_stopped(self, run_id: str) -> None:
        t_stop = now_utc()
        with suppress(Error, OSError):
            self.store.append_log(
                self.unit.name,
                models.log_line(
                    "loop.stopped", severity="INFO", time_iso=t_stop, loop=self.unit.name, run=run_id, trigger="daemon"
                ),
            )
            state.mark_unit_state(self.store, self.unit.name, status="stopped", updated=t_stop, last_end=t_stop)
        self._notify("stopped")

    def _wait_retry(self, wait_s: float) -> bool:
        deadline = time.monotonic() + wait_s
        self._in_backoff.set()
        try:
            while not self.stop_event.is_set():
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return False
                if self.retry_wake.wait(min(0.1, rem)):
                    self.retry_wake.clear()
                    return not self.stop_event.is_set()
            return False
        finally:
            self._in_backoff.clear()

    def _run_locked_cycle(self, run_id: str, now_iso: str, t0: float, label: str) -> bool:
        """Resolve, prepare, and run one child lifecycle inside `loop_lock`, returning whether it stayed healthy."""
        st, u, name = self.store, self.unit, self.unit.name
        secret_vals: tuple[str, ...] = ()
        with loop_lock(st, name, wait=1.0):
            recorded = False
            started = False
            try:
                cmd, _, _, _, _ = config.resolve_loop(st, u)
                argv, env, _, secret_vals = proc.prepare_unit(
                    st,
                    name,
                    cmd,
                    run_id,
                    now_iso,
                    trigger="daemon",
                    base_env=self.base_env,
                    unit_env=u.env,
                    unit_env_from=u.env_from,
                    unit_view=u.view,
                    unit_home=u.home,
                )
                started = True
                rc, overflow_err, err_txt, stopped_early = self._run_child_once(
                    argv, env, run_id, now_iso, label, secret_vals
                )
                if stopped_early:
                    recorded = True
                    return False
                if self.stop_event.is_set():
                    return False
                rc = (rc or 1) if overflow_err else rc
                if not overflow_err and rc == models.EXIT_TEMPFAIL:
                    tail_err = redact_secrets(err_txt or "deferred (exit code 75)", secrets=secret_vals)[-1024:]
                    self._record(run_id, now_iso, t0, rc, tail_err, err_txt, secrets=secret_vals)
                    recorded = True
                    self._notify("deferred", tail_err)
                    return False
                tail_err = "" if rc == 0 else redact_secrets(err_txt or f"exit code {rc}", secrets=secret_vals)[-1024:]
                dur_ms = self._record(run_id, now_iso, t0, rc, overflow_err or tail_err, err_txt, secrets=secret_vals)
                recorded = True
                self._notify("exited", overflow_err or tail_err)
                return not overflow_err and dur_ms >= int(_HEALTHY_SECS * 1000)
            except models.FAILURES as err:
                if self.stop_event.is_set():
                    return False
                msg = safe_error(err, secrets=secret_vals)
                with suppress(Error, OSError):
                    self._record(run_id, now_iso, t0, 1, msg[:1024], secrets=secret_vals)
                recorded = True
                self._notify("failed", msg[:256])
                return False
            finally:
                if not recorded and started:
                    if self.stop_event.is_set():
                        self._record_stopped(run_id)
                    else:
                        with suppress(Error, OSError):
                            t_end = now_utc()
                            state.mark_unit_state(st, name, status="stopped", updated=t_end, last_end=t_end)

    def _loop(self) -> None:
        name = self.unit.name
        backoff, label = 1.0, f"loops.{name}"
        while not self.stop_event.is_set():
            self.retry_wake.clear()
            now_dt = datetime.now(UTC)
            now_iso, t0, healthy = now_utc(now_dt), time.monotonic(), False
            run_id = f"{name}-{int(now_dt.timestamp())}-{os.urandom(3).hex()}"
            try:
                healthy = self._run_locked_cycle(run_id, now_iso, t0, label)
                if self.stop_event.is_set():
                    break
            except models.FAILURES as err:
                if self.stop_event.is_set():
                    break
                self._notify("busy" if isinstance(err, BusyError) else "failed", safe_error(err)[:256])
            finally:
                with self._lock:
                    self.proc = None
            wait_s = 1.0 if healthy else backoff * (0.85 + 0.15 * random.random())  # noqa: S311 - retry jitter
            woke = self._wait_retry(wait_s)
            if self.stop_event.is_set():
                break
            backoff = 1.0 if (healthy or woke) else min(backoff * 2.0, _DAEMON_MAX_BACKOFF)
