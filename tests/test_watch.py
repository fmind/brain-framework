"""Tests for headless/live bf watch supervisor, DaemonStream, live reload, rate limits, and status --watch."""

from __future__ import annotations

import io
import json
import os
import shutil
import signal
import socket
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from tests.conftest import make_brain, running_watch, wait_until, write_yaml

from bf import (
    config,
    daemon,
    engine,
    events,
    index,
    loop_exec,
    loops,
    models,
    proc,
    records,
    render,
    state,
    status,
    watch,
    watch_poll,
)
from bf.loop_exec import DueItem
from bf.models import FORMAT, NOTES_FILE, Error, InputError
from bf.storage import Store, loop_lock, private_dir


class _FakeStream:
    def __init__(self, *, tty: bool, fail_pipe: bool = False) -> None:
        self._tty, self._fail_pipe = tty, fail_pipe
        self.raw = io.BytesIO()
        self.buffer: Any = self

    def isatty(self) -> bool:
        return self._tty

    def write(self, data: bytes) -> int:
        if self._fail_pipe:
            raise BrokenPipeError
        return self.raw.write(data)

    def flush(self) -> None:
        return None


def _wait_event(store: Store, kind: str, target_id: str, *, timeout: float = 8.0) -> bool:
    return wait_until(
        lambda: any(
            e.get("kind") == kind and e.get("data", {}).get("id") == target_id for e in events.read_events(store)[0]
        ),
        timeout=timeout,
        step=0.05,
    )


def _seed_state(
    store: Store,
    name: str,
    status_name: str = "failed",
    *,
    now: datetime | None = None,
    ago_s: int = 10,
    consec: int = 0,
    runs: int | None = None,
    summary: dict[str, object] | None = None,
    err: str = "",
    paused: bool = False,
    sched_failed: bool = False,
) -> None:
    ts = ((now or datetime.now(UTC)) - timedelta(seconds=ago_s)).isoformat().replace("+00:00", "Z")
    doc: dict[str, Any] = {
        **state.default_unit_state(name),
        "status": status_name,
        "updated": ts,
        "last_start": ts,
        "last_end": "" if status_name == "running" else ts,
        "last_success": "" if status_name == "failed" else ts,
        "runs": consec if runs is None else runs,
        "failures": consec,
        "consecutive_failures": consec,
        "paused": paused,
        "duration_ms": 50 if sched_failed else 200,
        "last_run": summary or {},
        "error": err,
    }
    if sched_failed:
        doc.update(last_schedule_end=ts, schedule_failures=consec)
    state.save_unit_state(store, doc)


def test_status_degraded_overdue_orphans_lazy_imports_and_watch_supervisor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    store = make_brain(
        tmp_path,
        "ops-status",
        yaml_extra=(
            "loops:\n"
            "  ing-deg:\n    when: 30m\n    run: [echo]\n    ingest: upsert\n"
            "  overdue-every:\n    when: 1h\n    run: [echo]\n"
            "  overdue-cron:\n    when: '0 8 * * *'\n    run: [echo]\n"
            "  healthy:\n    when: 1h\n    run: [echo]\n"
            "  failing:\n    when: 5m\n    run: [echo]\n"
            "  off:\n    run: [echo]\n    enabled: false\n"
            "  live-d:\n    mode: daemon\n    run: [echo]\n    emit: loop.message\n"
        ),
    )
    now = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)

    _seed_state(
        store, "ing-deg", "ok", now=now, ago_s=60, runs=2, summary={"records": 5, "added": 2, "incomplete": True}
    )
    _seed_state(store, "overdue-every", "ok", now=now, ago_s=12000, runs=2, summary={"records": 2})
    _seed_state(store, "overdue-cron", "ok", now=now, ago_s=86400, runs=2, summary={"records": 2})
    _seed_state(store, "healthy", "ok", now=now, ago_s=300, runs=2, summary={"records": 4})
    _seed_state(store, "failing", "failed", now=now, ago_s=15, runs=2, err="boom \x1b[31m bad", consec=3)
    _seed_state(store, "off", "failed", now=now, ago_s=15, runs=2, err="ignored while disabled", consec=2)
    _seed_state(store, "live-d", "running", now=now, ago_s=3600, runs=2)

    sm = status.status_summary(store, include_loops=True, now=now)
    assert sm["ok"] is False
    att_by_name = {a["name"]: a for a in sm["attention"]}
    assert att_by_name["failing"]["reason"] == "failed"
    assert att_by_name["ing-deg"]["reason"] == "degraded"
    assert att_by_name["overdue-every"]["reason"] == "overdue"
    assert att_by_name["overdue-cron"]["reason"] == "overdue"
    assert "healthy" not in att_by_name
    assert "off" not in att_by_name
    assert sm["loops"]["ing-deg"]["reasons"] == ["degraded"]
    assert "degraded" not in sm["loops"]["ing-deg"]
    assert sm["loops"]["overdue-every"]["reasons"] == ["overdue"]
    assert "overdue" not in sm["loops"]["overdue-every"]
    assert sm["loops"]["failing"]["reasons"] == ["failed"]
    assert "reasons" not in sm["loops"]["healthy"]
    assert "reasons" not in sm["loops"]["off"]

    txt = render.format_status_text(sm, now=now)
    assert "\x1b" not in txt
    assert "ATTENTION (4)" in txt
    assert "degraded" in txt
    assert "overdue" in txt
    assert "1 disabled" in txt

    w_store = make_brain(tmp_path, "svc-watch")
    w_root = w_store.root
    (w_root / "services").mkdir(exist_ok=True)
    (w_root / "services" / "tcp_srv.py").write_text(
        "import signal, socket, sys\n"
        "srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
        "srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)\n"
        "srv.bind(('127.0.0.1', int(sys.argv[1])))\n"
        "srv.listen(4)\n"
        "srv.settimeout(0.2)\n"
        "stop = False\n"
        "signal.signal(signal.SIGTERM, lambda *_: globals().update(stop=True))\n"
        "while not stop:\n"
        "    try:\n"
        "        conn, _ = srv.accept()\n"
        "        conn.sendall(b'daemon-ready')\n"
        "        conn.close()\n"
        "    except TimeoutError:\n"
        "        pass\n"
        "srv.close()\n"
    )
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    write_yaml(
        w_store, f"loops:\n  tcp:\n    mode: daemon\n    run: [{sys.executable!r}, services/tcp_srv.py, '{port}']\n"
    )
    capsys.readouterr()
    resp_text: list[str] = []

    def _probe_tcp() -> bool:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1) as client:
                resp_text.append(client.recv(64).decode("utf-8"))
                return True
        except OSError:
            return False

    with running_watch(w_store):
        assert wait_until(_probe_tcp, timeout=8.0, step=0.05)
        assert resp_text[0] == "daemon-ready"
        with pytest.raises(models.BusyError, match="another bf watch is already running"):
            watch.serve(w_store, fmt="jsonl")
        assert status.status_summary(w_store)["brain"] == "svc-watch"

        step = [0]

        def _live_built() -> bool:
            if "concepts/live-edit.md" in w_store.read(NOTES_FILE).decode():
                return True
            if step[0] % 10 == 1:
                w_store.write("concepts/live-edit.md", b"---\ntype: guide\nstatus: stable\n---\n# Live Edit\n")
            step[0] += 1
            return False

        assert wait_until(_live_built, timeout=8.0, step=0.05)

    assert state.load_unit_state(w_store, "tcp")["status"] == "stopped"
    w_events = [json.loads(ln) for ln in capsys.readouterr().out.splitlines() if ln.strip()]
    assert any(e.get("message") == "watch.started" for e in w_events)
    assert any(e.get("message") == "watch.daemon" and e.get("ok") is True for e in w_events)
    assert any(e.get("message") == "watch.stopped" for e in w_events)

    monkeypatch.setattr(watch, "poll_changes", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("poll failed")))
    monkeypatch.setattr(watch, "next_due_delay", lambda *_a, **_kw: 0.05)
    capsys.readouterr()
    txt_res: dict[str, Any] = {}
    txt_buf: list[str] = []
    with running_watch(store, fmt="text", timeout=5.0, result=txt_res):
        assert wait_until(
            lambda: (
                txt_buf.append(capsys.readouterr().out) is None
                and "OSError" in (joined := "".join(txt_buf))
                and "Watching ops-status" in joined
            ),
            timeout=5.0,
        )
    assert txt_res["exit_code"] == 0


def test_daemon_health_timer_overflow_and_backoff(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = make_brain(tmp_path, "daemon-heal")
    unit = config.LoopSpec(
        name="bot",
        run=(sys.executable, "-c", "import time; time.sleep(5)"),
        mode="daemon",
        emit="loop.message",
    )
    state.save_unit_state(
        store,
        {
            **state.load_unit_state(store, "bot"),
            "status": "failed",
            "consecutive_failures": 12,
            "error": "URLError",
        },
    )
    monkeypatch.setattr(daemon, "_HEALTHY_SECS", 0.08)
    stop_ev, wake_ev = threading.Event(), threading.Event()
    events_seen: list[tuple[str, dict[str, Any]]] = []
    stream = daemon.DaemonStream(store, unit, stop_ev, wake_ev, on_event=lambda k, p: events_seen.append((k, p)))
    stream.start()
    try:
        assert wait_until(
            lambda: (
                (d := state.load_unit_state(store, "bot")).get("status") == "running"
                and d.get("consecutive_failures") == 0
                and d.get("error") == ""
            ),
            timeout=3.0,
            step=0.03,
        )
        final_doc = state.load_unit_state(store, "bot")
        assert (final_doc["status"], final_doc["consecutive_failures"], final_doc["error"]) == ("running", 0, "")
        assert final_doc["last_success"]
    finally:
        stop_ev.set()
        stream.terminate()
    assert state.load_unit_state(store, "bot")["status"] == "stopped"
    assert any(p.get("state") == "healthy" and p.get("ok") is True for _, p in events_seen)

    # Restore default healthy threshold so startup latency never resets backoff.
    monkeypatch.setattr(daemon, "_HEALTHY_SECS", 30.0)
    waits: list[float] = []
    spin_stop = threading.Event()
    spin_unit = config.LoopSpec(name="spin0", run=(sys.executable, "-c", "pass"), mode="daemon")
    spin_d = daemon.DaemonStream(store, spin_unit, spin_stop, threading.Event())

    def spy_wait_retry(wait_s: float) -> bool:
        waits.append(wait_s)
        if len(waits) >= 10:
            spin_stop.set()
        return False

    monkeypatch.setattr(spin_d, "_wait_retry", spy_wait_retry)
    spin_d.start()
    spin_d.thread.join(timeout=10.0)
    assert len(waits) == 10
    assert 0.85 <= waits[0] <= 1.0
    assert 1.7 <= waits[1] <= 2.0
    # Repeated failures back off past 30s and cap at 300s.
    assert 255.0 <= waits[-1] <= 300.0

    # `wake_backoff()` interrupts an active retry sleep promptly and resets backoff to 1.0s.
    wake_waits: list[float] = []
    wake_stop = threading.Event()
    entered_long_wait = threading.Event()
    wake_unit = config.LoopSpec(name="wake0", run=(sys.executable, "-c", "pass"), mode="daemon")
    wake_d = daemon.DaemonStream(store, wake_unit, wake_stop, threading.Event())
    real_wait_retry = wake_d._wait_retry  # noqa: SLF001

    def spy_wake_retry(wait_s: float) -> bool:
        wake_waits.append(wait_s)
        if len(wake_waits) == 1:
            return False  # advance backoff from 1.0 -> 2.0
        if len(wake_waits) == 2:
            entered_long_wait.set()
            return real_wait_retry(30.0)
        wake_stop.set()
        return False

    monkeypatch.setattr(wake_d, "_wait_retry", spy_wake_retry)
    wake_d.start()
    assert entered_long_wait.wait(timeout=5.0)
    t_wake = time.monotonic()
    wake_d.wake_backoff()
    wake_d.thread.join(timeout=5.0)
    assert not wake_d.thread.is_alive()
    assert time.monotonic() - t_wake < 2.0
    assert len(wake_waits) == 3
    assert 1.7 <= wake_waits[1] <= 2.0
    # Waking early reset backoff back to 1.0s on the next retry.
    assert 0.85 <= wake_waits[2] <= 1.0

    monkeypatch.setattr(models, "MAX_BATCH", 64)
    huge_unit = config.LoopSpec(
        name="huge",
        run=(
            sys.executable,
            "-c",
            "import signal, sys, time; signal.signal(signal.SIGTERM, lambda *_a: sys.exit(0)); print('x' * 120, flush=True); time.sleep(5)",
        ),
        mode="daemon",
        emit="loop.event",
    )
    h_stop = threading.Event()
    huge_d = daemon.DaemonStream(store, huge_unit, h_stop, threading.Event())
    huge_d.start()
    assert wait_until(lambda: state.load_unit_state(store, "huge")["status"] == "failed", timeout=5.0)
    h_stop.set()
    huge_d.terminate()
    huge_st = state.load_unit_state(store, "huge")
    assert huge_st["status"] == "failed"
    assert "exceeds 64 bytes" in huge_st["error"]


def _assert_live_reload_and_rate_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> Store:
    live_store = make_brain(
        tmp_path,
        "live-reload",
        yaml_extra=(
            "loops:\n"
            f"  live-d:\n    mode: daemon\n    env_from: [D_TAG]\n    run: [{sys.executable!r}, routines/live_d.py]\n    emit: loop.event\n"
            f"  ev-burst:\n    when:\n      - event: burst.ev\n    run: [{sys.executable!r}, -c, 'print(\"ok\")']\n"
        ),
    )
    live_store.write(
        "routines/live_d.py",
        b"import json, os, time\n"
        b"print('[1,2]', flush=True)\n"
        b"print(json.dumps({'id': 'v1-' + os.environ.get('D_TAG', 'none'), 'kind': 'daemon.ver'}), flush=True)\n"
        b"time.sleep(10)\n",
    )
    live_store.write(".env", b"D_TAG=init\n", mode=0o600)
    state.reset_loops(live_store, ("ev-burst",))

    capsys.readouterr()
    with monkeypatch.context() as mp_live:
        mp_live.setattr(watch_poll, "POLL_INTERVAL", 0.05)
        mp_live.setattr(watch_poll, "EVENT_RATE_MAX", 1)
        mp_live.setattr(watch, "next_due_delay", lambda *_a, **_kw: 0.05)
        with running_watch(live_store):
            assert _wait_event(live_store, "daemon.ver", "v1-init")
            assert "emitted event must be a JSON object" in live_store.read("logs/live-d.jsonl").decode()
            events.append_event(live_store, "burst.ev", "test", {"id": "b-0"})
            assert wait_until(
                lambda: state.load_unit_state(live_store, "ev-burst")["runs"] >= 1, timeout=5.0, step=0.03
            )
            events.append_event(live_store, "burst.ev", "test", {"id": "b-1"})
            rl_buf: list[str] = []
            assert wait_until(
                lambda: (
                    rl_buf.append(capsys.readouterr().out) is None and "event rate limit reached" in "".join(rl_buf)
                ),
                timeout=5.0,
                step=0.03,
            )
            # Unrelated .env key change must not restart the daemon across multiple poll cycles.
            start_before = state.load_unit_state(live_store, "live-d")["last_start"]
            live_store.write(".env", b"D_TAG=init\nUNRELATED_KEY=changed\n", mode=0o600)
            time.sleep(0.25)
            assert state.load_unit_state(live_store, "live-d")["last_start"] == start_before
            live_store.write(".env", b"D_TAG=rotated\nUNRELATED_KEY=changed\n", mode=0o600)
            assert _wait_event(live_store, "daemon.ver", "v1-rotated")
            live_store.write(
                "routines/live_d.py",
                b"import json, os, time\n"
                b"print(json.dumps({'id': 'v2-' + os.environ.get('D_TAG', 'none'), 'kind': 'daemon.ver'}), flush=True)\n"
                b"time.sleep(10)\n",
            )
            assert _wait_event(live_store, "daemon.ver", "v2-rotated")
            live_store.write(".env", b"D_TAG=bad\n", mode=0o644)
            assert wait_until(lambda: "mode 600" in capsys.readouterr().out, timeout=5.0, step=0.05)
            assert state.load_unit_state(live_store, "live-d")["status"] == "running"
            live_store.write(".env", b"D_TAG=fixed\n", mode=0o600)
            write_yaml(live_store)
            assert wait_until(
                lambda: state.load_unit_state(live_store, "live-d")["status"] == "stopped", timeout=6.0, step=0.05
            )
    return live_store


def _assert_broken_pipe_drain_and_event_edges(
    tmp_path: Path, live_store: Store, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Store, Store]:
    bp_calls: list[int] = []
    with monkeypatch.context() as mp_bp:
        mp_bp.setattr(models, "silence_broken_pipe", lambda: bp_calls.append(1))
        mp_bp.setattr(sys, "stdout", _FakeStream(tty=False, fail_pipe=True))
        bp_t = threading.Thread(target=lambda: watch.serve(live_store, fmt="jsonl"), daemon=True)
        bp_t.start()
        bp_t.join(timeout=6.0)
        assert not bp_t.is_alive()
    assert len(bp_calls) >= 1

    pr_fd, pw_fd = os.pipe()
    boundary_marker = "BOUNDARY_MARKER_VALUE_987654321"
    with os.fdopen(pr_fd, "rb", buffering=0) as pr_s:
        dt_t, dt_snap = proc.drain_tail(
            pr_s,
            256,
            on_line=lambda raw: "" if b"SKIP" in raw else None,
            secrets=(boundary_marker,),
        )
        with os.fdopen(pw_fd, "wb") as pw_s:
            pw_s.write(b"\nSKIP_ME\n" + (b"a" * 65_520) + boundary_marker.encode() + b" tail-over\nNEXT_OK\n")
        dt_t.join(timeout=3)
        snap_val = dt_snap()
        assert "NEXT_OK" in snap_val
        assert "[truncated]" in snap_val
        assert boundary_marker not in snap_val
        assert "BOUNDARY_MARKER_" not in snap_val

    bare_root = tmp_path / "bare-no-bf"
    bare_root.mkdir()
    bare_st = Store(bare_root)
    write_yaml(bare_st, name="bare")
    with monkeypatch.context() as mp_env:
        mp_env.setenv("PYTHONSTARTUP", "/evil.py")
        mp_env.setenv("LD_PRELOAD", "/evil.so")
        mp_env.setenv("DYLD_INSERT_LIBRARIES", "/evil.dylib")
        mp_env.setenv("NO_COLOR", "1")
        _, bf_env, _, _ = proc.prepare_unit(
            bare_st,
            "chk",
            ("bf", "check"),
            "r1",
            "2026-11-20T00:00:00Z",
            unit_env_from=("PYTHONSTARTUP", "LD_PRELOAD", "DYLD_INSERT_LIBRARIES", "PATH"),
            create_state=False,
        )
    assert not any(k.startswith(("PYTHON", "LD_", "DYLD_")) for k in bf_env)
    assert bf_env.get("NO_COLOR") == "1"
    assert not (bare_root / ".bf").exists()

    ev_st = make_brain(
        tmp_path,
        "ev-auto",
        yaml_extra=(
            "loops:\n"
            f"  brand-new:\n    when:\n      - event: ping.now\n    run: [{sys.executable!r}, -c, 'print(\"ok\")']\n"
            f"  self-guard:\n    when:\n      - event: loop.succeeded\n    run: [{sys.executable!r}, -c, 'print(\"ok\")']\n"
            f'  emitter:\n    env_from: [OPAQUE_CRED]\n    run: [{sys.executable!r}, -c, \'import json, os; print(json.dumps({{"note": os.environ["OPAQUE_CRED"]}}))\']\n    emit: secret.ev\n'
        ),
    )
    ev_st.write(".env", b"OPAQUE_CRED=opaque_secret_value_123456\n", mode=0o600)
    # First tick ignores historical events but persists cursor so later events trigger.
    events.append_event(ev_st, "ping.now", "test", {"id": "old"})
    due0, _ = loops.select_due_loops(ev_st, config.load(ev_st), sched_now=datetime.now(UTC))
    assert due0 == []
    assert state.has_unit_state(ev_st, "brand-new") is True
    events.append_event(ev_st, "ping.now", "test", {"id": "fresh"})
    due1, _ = loops.select_due_loops(ev_st, config.load(ev_st), sched_now=datetime.now(UTC))
    assert [it[0].name for it in due1] == ["brand-new"]

    assert loops.run_loops(ev_st, ("self-guard",))["ok"] is True
    due_self, _ = loops.select_due_loops(ev_st, config.load(ev_st), sched_now=datetime.now(UTC))
    assert all(it[0].name != "self-guard" for it in due_self)
    assert loops.run_loops(ev_st, ("emitter",))["ok"] is True
    ev_log_raw = private_dir(ev_st, ".bf", "state").read("events.jsonl").decode()
    assert "opaque_secret_value_123456" not in ev_log_raw
    assert "[REDACTED]" in ev_log_raw
    due_sib, _ = loops.select_due_loops(ev_st, config.load(ev_st), sched_now=datetime.now(UTC))
    assert any(it[0].name == "self-guard" for it in due_sib)
    return ev_st.root, ev_st, bare_st


def _assert_proc_edge_cases(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bp_rc, bp_out, _ = proc.exec_argv(
        [sys.executable, "-c", "print('early')"], cwd=root, env={}, timeout=5, stdin_data=b"z" * 200_000
    )
    assert bp_rc == 0
    assert bp_out.strip() == b"early"

    t_gc = time.monotonic()
    gc_rc, gc_out, _ = proc.exec_argv(
        [
            sys.executable,
            "-c",
            "import subprocess, sys; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(5)']); print('parent-done', flush=True)",
        ],
        cwd=root,
        env={},
        timeout=5,
    )
    assert gc_rc == 0
    assert b"parent-done" in gc_out
    assert time.monotonic() - t_gc < 3.0

    to_rc, _, to_err = proc.exec_argv([sys.executable, "-c", "import time; time.sleep(5)"], cwd=root, env={}, timeout=1)
    assert to_rc == 124
    assert "timed out" in to_err

    mid_stop = threading.Event()
    threading.Timer(0.15, mid_stop.set).start()
    ms_rc, _, ms_err = proc.exec_argv(
        [sys.executable, "-c", "import time; time.sleep(5)"], cwd=root, env={}, timeout=5, stop_event=mid_stop
    )
    assert ms_rc == 130
    assert ms_err == "stopped"

    ws_r, ws_w = os.pipe()
    cut_marker = "EXACT_CUT_MARKER_24CHARS"
    emitted_chunks: list[str] = []

    def _capture_chunk(raw_ln: bytes) -> str:
        txt = raw_ln.decode("utf-8", "replace")
        emitted_chunks.append(txt)
        return txt

    with os.fdopen(ws_r, "rb", buffering=0) as ws_rs:
        ws_t, ws_snap = proc.drain_tail(ws_rs, 256, on_line=_capture_chunk, secrets=(cut_marker,))
        with os.fdopen(ws_w, "wb") as ws_ws:
            ws_ws.write((b"x" * 65_520) + cut_marker.encode() + ("é" * 2048).encode() + b"\nendmark\n")
        ws_t.join(timeout=3)
        joined_chunks = "\n".join(emitted_chunks)
        assert cut_marker not in joined_chunks
        assert "EXACT_CUT_" not in joined_chunks
        assert "_24CHARS" not in joined_chunks
        assert "[truncated]" in joined_chunks
        assert "endmark" in ws_snap()

    real_dup, real_close = os.dup, os.close
    for th_stdin in (b"abc", None):
        duped_th: list[int] = []
        closed_th: list[int] = []

        def _spy_dup(fd: int, _d: list[int] = duped_th) -> int:
            nfd = real_dup(fd)
            _d.append(nfd)
            return nfd

        def _spy_close(fd: int, _c: list[int] = closed_th) -> None:
            _c.append(fd)
            real_close(fd)

        with monkeypatch.context() as mp_th:
            mp_th.setattr(os, "dup", _spy_dup)
            mp_th.setattr(os, "close", _spy_close)
            mp_th.setattr(threading.Thread, "start", lambda _self: (_ for _ in ()).throw(RuntimeError("thread cap")))
            with pytest.raises(RuntimeError, match="thread cap"):
                proc.exec_argv([sys.executable, "-c", "print('x')"], cwd=root, env={}, timeout=5, stdin_data=th_stdin)
        assert duped_th
        assert set(duped_th) <= set(closed_th)


def _assert_dyn_busy_and_sigterm_watch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    dyn_st = make_brain(tmp_path, "dyn-watch")
    (dyn_st.root / "projects").rmdir()
    capsys.readouterr()
    started_buf: list[str] = []
    with running_watch(dyn_st, timeout=5.0):
        # Wait for startup + initial build before probing live FS watcher.
        assert wait_until(
            lambda: (
                started_buf.append(capsys.readouterr().out) is None
                and '"watch.started"' in "".join(started_buf)
                and dyn_st.exists(NOTES_FILE)
            ),
            timeout=5.0,
            step=0.03,
        )
        # Confirm watcher is active on concepts/ before dynamically creating projects/.
        dyn_st.write("concepts/ready.md", b"---\ntype: guide\nstatus: stable\n---\n# Ready\n")
        assert wait_until(lambda: b"concepts/ready.md" in dyn_st.read(NOTES_FILE), timeout=5.0, step=0.05)
        dyn_st.write("projects/fresh.md", b"---\ntype: project\nstatus: active\n---\n# Fresh Project\n")
        assert wait_until(lambda: b"projects/fresh.md" in dyn_st.read(NOTES_FILE), timeout=5.0, step=0.05)
        dyn_st.write("projects/second.md", b"---\ntype: project\nstatus: active\n---\n# Second Project\n")
        assert wait_until(lambda: b"projects/second.md" in dyn_st.read(NOTES_FILE), timeout=5.0, step=0.05)
        dyn_st.delete("projects/second.md")
        assert wait_until(lambda: b"projects/second.md" not in dyn_st.read(NOTES_FILE), timeout=5.0, step=0.05)

    busy_st = make_brain(
        tmp_path,
        "busy-watch",
        yaml_extra=f"loops:\n  b1:\n    when: 1m\n    run: [{sys.executable!r}, -c, 'print(1)']\n",
    )
    exec_attempts = [0]
    real_exec_one = loop_exec.execute_one_loop

    def _spy_exec_one(*a: Any, **kw: Any) -> dict[str, Any]:
        exec_attempts[0] += 1
        return real_exec_one(*a, **kw)

    with monkeypatch.context() as mp_b, loop_lock(busy_st, "b1", wait=0.0):
        mp_b.setattr(watch, "_BUSY_COOLDOWN", 0.3)
        mp_b.setattr(loop_exec, "execute_one_loop", _spy_exec_one)
        with running_watch(busy_st, timeout=5.0):
            assert wait_until(lambda: exec_attempts[0] >= 2, timeout=4.0, step=0.03)

    # Send SIGTERM via engine.build spy so it never races signal handler registration.
    real_build = engine.build
    sent_term = [False]

    def _term_after_build(st: Store, **kw: Any) -> dict[str, Any]:
        res_b = real_build(st, **kw)
        if not sent_term[0]:
            sent_term[0] = True
            os.kill(os.getpid(), signal.SIGTERM)
        return res_b

    with monkeypatch.context() as mp_term:
        mp_term.setattr(engine, "build", _term_after_build)
        term_res = watch.serve(dyn_st, fmt="jsonl", color=False)
    assert sent_term[0] is True
    assert term_res["exit_code"] == 143


def test_watch_live_reload_rate_limit_broken_pipe_and_proc_status_edges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for col in (False, True):
        assert "build" in render.format_watch_line("watch.build", {"ok": True, "notes": 3, "written": 1}, color=col)
        assert "build" in render.format_watch_line(
            "watch.build", {"ok": False, "notes": 3, "written": 0, "problems": ["p1", "p2"]}, color=col
        )
        assert "+2" in render.format_watch_line(
            "watch.loop",
            {"loop": "s", "status": "ok", "duration_ms": 1200, "summary": {"records": 5, "added": 2}},
            color=col,
        )
        assert "5 unchanged" in render.format_watch_line(
            "watch.loop", {"loop": "s", "status": "ok", "duration_ms": 50, "summary": {"records": 5}}, color=col
        )
        assert "3 emitted" in render.format_watch_line(
            "watch.loop", {"loop": "e", "status": "ok", "duration_ms": 50, "summary": {"emitted": 3}}, color=col
        )
        assert "boom" in render.format_watch_line(
            "watch.loop", {"loop": "f", "status": "failed", "duration_ms": 50, "error": "boom"}, color=col
        )
        assert "daemon" in render.format_watch_line("watch.daemon", {"loop": "d", "state": "started"}, color=col)
        assert "crash" in render.format_watch_line(
            "watch.daemon", {"loop": "d", "state": "failed", "error": "crash"}, color=col
        )
        assert "start" in render.format_watch_line("watch.started", {"brain": "b"}, color=col)
        assert "stop" in render.format_watch_line("watch.stopped", {"brain": "b"}, color=col)
        assert "bad" in render.format_watch_line("watch.error", {"error": "bad"}, color=col)

    store = make_brain(tmp_path, "edge-ops")
    root = store.root
    assert proc.exec_argv(["nonexistent-bf-bin-xyz"], cwd=root, env={}, timeout=5)[0] == 127
    ev_stop = threading.Event()
    ev_stop.set()
    assert proc.exec_argv(["echo", "hi"], cwd=root, env={}, timeout=5, stop_event=ev_stop)[0] == 130
    with monkeypatch.context() as mp_ov:
        mp_ov.setattr(proc, "MAX_BATCH", 32)
        ov_rc, _, ov_err = proc.exec_argv([sys.executable, "-c", "print('x' * 100)"], cwd=root, env={}, timeout=5)
        assert ov_rc == 1
        assert "exceeds 32 bytes" in ov_err
    host_val = "super_secret_host_1234"
    monkeypatch.setenv("HOST_ONLY_SECRET", host_val)
    _, p_env, _, p_secs = proc.prepare_unit(
        store, "u", ("echo", "ok"), "r1", "2026-11-20T00:00:00Z", unit_env_from=("HOST_ONLY_SECRET", "PATH")
    )
    assert p_env["HOST_ONLY_SECRET"] == host_val
    assert host_val in p_secs
    assert "PATH" in p_env

    (root / "routines" / "struct_err.py").write_text(
        "import json, sys\n"
        "sys.stderr.write(json.dumps({'severity': 'ERROR', 'message': 'structured boom'}) + '\\n')\n"
        "sys.exit(1)\n"
    )
    store.write("memories/jira.forgotten", b"PROJ-9\n")
    store.write("concepts/warn.md", b"---\ntype: guide\nstatus: stable\n---\n# W\n\n[T](jira:PROJ-9)\n")
    engine.build(store)
    store.write(
        "bf.yaml",
        f"version: {FORMAT}\nname: edge-ops\nloops:\n"
        f"  struct-err:\n    run: [{sys.executable!r}, routines/struct_err.py]\n"
        "  chk:\n    run: [bf, check]\n"
        "  corrupt-st:\n    when: 1m\n    run: [echo, ok]\n"
        "  log-err:\n    run: [echo, ok]\n"
        "  log-code:\n    run: [echo, ok]\n"
        "  no-log:\n    run: [echo, ok]\n".encode(),
    )
    se_res = loops.run_loops(store, ("struct-err",))
    assert not se_res["ok"]
    assert se_res["results"][0]["error"] == "structured boom"

    store.write("concepts/bad.md", b"---\nstatus: [\n---\n# Bad\n")
    chk_res = loops.run_loops(store, ("chk",))
    assert not chk_res["ok"]
    assert "concepts/bad.md" in chk_res["results"][0]["error"]
    assert "PROJ-9" not in chk_res["results"][0]["error"]
    store.delete("concepts/bad.md")

    private_dir(store, ".bf", "state").write("corrupt-st.json", b"{corrupt", mode=0o600)
    _, pre_fails = loops.select_due_loops(store, config.load(store), sched_now=datetime.now(UTC))
    assert any(f["loop"] == "corrupt-st" for f in pre_fails)

    private_dir(store, ".bf", "state").write("corrupt-st.json", b"{corrupt", mode=0o600)
    state.save_unit_state(store, {**state.default_unit_state("log-err"), "status": "failed", "error": ""})
    store.append_log("log-err", models.encode({"message": "loop.failed", "error": "   ", "stderr": "real stderr boom"}))
    state.save_unit_state(store, {**state.default_unit_state("log-code"), "status": "failed", "error": ""})
    store.append_log("log-code", models.encode({"message": "loop.failed", "exit_code": 7}))
    state.save_unit_state(store, {**state.default_unit_state("no-log"), "status": "failed", "error": ""})

    st_fb = status.status_summary(store, include_loops=True)
    att_map = {a["name"]: a for a in st_fb["attention"]}
    assert att_map["log-err"]["error"] == "real stderr boom"
    assert att_map["log-code"]["error"] == "exit code 7"
    assert att_map["no-log"]["error"] == "last run failed"
    assert att_map["corrupt-st"]["reason"] == "failed"

    records.ingest(store, "big", b'[{"id":"1","title":"A"},{"id":"2","title":"B"}]')
    store.delete(f".bf/cache/{index.INDEX_NAME}")
    with monkeypatch.context() as mp_sc:
        mp_sc.setattr(models, "SCALE_WARN_RECORDS", 1)
        sw_list: list[str] = []
        cnts, _, is_st = status.corpus_counts(store, config.load(store), scale_warnings=sw_list)
        assert is_st is True
        assert cnts["memories"] == 2
        assert sw_list

    live_store = _assert_live_reload_and_rate_limit(tmp_path, monkeypatch, capsys)
    ev_auto_root, ev_st, bare_st = _assert_broken_pipe_drain_and_event_edges(tmp_path, live_store, monkeypatch)

    _, f_rows, _ = render._build_loop_rows(  # noqa: SLF001
        {"l1": {"enabled": True, "status": "failed", "reasons": ["failed", "overdue"], "error": "boom"}},
        datetime(2026, 11, 20, tzinfo=UTC),
        color=False,
    )
    assert "failed" in f_rows[0]
    assert "overdue" not in f_rows[0]

    (ev_auto_root / ".git").mkdir(exist_ok=True)
    (ev_auto_root / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    (ev_auto_root / ".venv").mkdir(exist_ok=True)
    (ev_auto_root / ".venv" / "x.py").write_text("")
    shutil.rmtree(ev_auto_root / "sensors")
    (ev_auto_root / "sensors").symlink_to(tmp_path)
    snap_keys = set(watch_poll.scan_watch_snapshot(ev_st))
    assert not any(k.startswith((".git/", ".venv/", "memories/", "logs/", "sensors/")) for k in snap_keys)
    assert "concepts/welcome.md" in snap_keys

    race_st = make_brain(
        tmp_path,
        "ev-race",
        yaml_extra=(
            "loops:\n"
            f"  alpha:\n    when:\n      - event: a.ev\n    run: [{sys.executable!r}, -c, 'print(\"a\")']\n"
            f"  beta:\n    when:\n      - event: b.ev\n    run: [{sys.executable!r}, -c, 'print(\"b\")']\n"
        ),
    )
    events.append_event(race_st, "b.ev", "test", {"id": "hist-b"})
    events.append_event(race_st, "a.ev", "test", {"id": "a1"})
    state.save_unit_state(race_st, state.default_unit_state("alpha", event_seq=1))
    real_read_u = state.read_unit_state
    injected_ev = [False]

    def _racy_read(st: Store, name: str) -> dict[str, Any] | None:
        if name == "beta" and not injected_ev[0]:
            injected_ev[0] = True
            events.append_event(race_st, "other.ev", "test", {"id": "concurrent"})
        return real_read_u(st, name)

    with monkeypatch.context() as mp_rc:
        mp_rc.setattr(state, "read_unit_state", _racy_read)
        race_due, _ = loops.select_due_loops(race_st, config.load(race_st), sched_now=datetime.now(UTC))
    assert [it[0].name for it in race_due] == ["alpha"]
    assert state.has_unit_state(race_st, "beta") is True
    events.append_event(race_st, "b.ev", "test", {"id": "fresh-b"})
    race_due2, _ = loops.select_due_loops(race_st, config.load(race_st), sched_now=datetime.now(UTC))
    assert any(it[0].name == "beta" for it in race_due2)

    assert loops.pending_events(store, 0, ()) == ([], 0)
    assert loops.pending_events(bare_st, 0, (config.EventMatch(kind="x.y"),)) == ([], 0)

    assert not loops.rule_matches({"kind": "x.y", "source": "other"}, config.EventMatch(kind="x.y", source="want"))

    assert loop_exec._last_error_line("   \n") == ""  # noqa: SLF001
    assert loop_exec._bf_error_summary(("echo", "x"), b"{}") == ""  # noqa: SLF001

    par_st = make_brain(
        tmp_path,
        "par-due",
        yaml_extra=(
            "concurrency: 2\nloops:\n"
            f"  ok1:\n    when: 1m\n    run: [{sys.executable!r}, -c, 'print(\"ok1\")']\n"
            f"  ok2:\n    when: 1m\n    run: [{sys.executable!r}, -c, 'print(\"ok2\")']\n"
            "  bad-script:\n    when: 1m\n    run: [routines/missing.py]\n"
        ),
    )
    par_res = loops.run_loops(par_st, due_only=True)
    assert not par_res["ok"]
    by_lp = {r["loop"]: r["status"] for r in par_res["results"]}
    assert by_lp["ok1"] == "ok"
    assert by_lp["ok2"] == "ok"
    assert by_lp["bad-script"] == "failed"
    private_dir(par_st, ".bf", "state").write("ok1.json", b"{corrupt", mode=0o600)
    with pytest.raises(Error, match="invalid JSON"):
        loops.select_due_loops(par_st, config.load(par_st), sched_now=datetime.now(UTC), dry_run=True)
    assert loop_exec.execute_one_loop(par_st, DueItem(config.load(par_st).loops["ok1"]))["status"] == "ok"
    private_dir(par_st, ".bf", "state").write("ok1.json", b"{corrupt", mode=0o600)
    assert loops.next_due_delay(par_st, config.load(par_st), datetime.now(UTC)) >= 0.5
    ev_pre = threading.Event()
    ev_pre.set()
    assert loops.run_loops(par_st, ("ok1",), stop_event=ev_pre)["ok"] is False

    wf_st = make_brain(
        tmp_path,
        "wf-classify",
        yaml_extra="loops:\n  fail-l:\n    when: 1m\n    run: [routines/nope.py]\n",
    )
    stop_wf = threading.Event()

    def _fake_poll(*_args: Any, **_kw: Any) -> Any:
        write_yaml(wf_st, "description: reloaded\nloops:\n  fail-l:\n    when: 1m\n    run: [routines/nope.py]\n")
        yield {
            "concepts/file.png",
            "schemas/concepts.json",
            "bf.yaml",
            ".bf/state/events.jsonl",
            "concepts/welcome.md",
        }
        wait_until(lambda: state.load_unit_state(wf_st, "fail-l")["failures"] >= 1, timeout=5.0, step=0.03)
        stop_wf.set()

    with monkeypatch.context() as mp_wf:
        mp_wf.setattr(watch, "poll_changes", _fake_poll)
        mp_wf.setattr(watch, "next_due_delay", lambda *_a, **_kw: 0.05)
        wf_res = watch.serve(wf_st, fmt="jsonl", stop_event=stop_wf)
        assert wf_res["brain"] == "wf-classify"
    assert state.load_unit_state(wf_st, "fail-l")["failures"] >= 1
    _assert_proc_edge_cases(root, monkeypatch)
    _assert_dyn_busy_and_sigterm_watch(tmp_path, monkeypatch, capsys)


def _assert_live_tty_watch_screen(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    live_tty = _FakeStream(tty=True)
    real_corpus = status.corpus_counts
    corpus_calls = [0]

    def _spy_corpus(st: Store, cfg_c: config.Config, **kw: Any) -> tuple[dict[str, int], list[str], bool]:
        corpus_calls[0] += 1
        if corpus_calls[0] == 1:
            raise Error("transient scan error")
        return real_corpus(st, cfg_c, **kw)

    with monkeypatch.context() as mp:
        mp.setattr(sys, "stdout", live_tty)
        mp.setenv("TERM", "xterm-256color")
        mp.delenv("NO_COLOR", raising=False)
        mp.setattr(watch_poll, "POLL_INTERVAL", 0.05)
        mp.setattr(status, "corpus_counts", _spy_corpus)
        mp.setattr(watch, "_LIVE_REFRESH_SECS", 0.08)
        with running_watch(store, fmt="auto"):
            wait_until(
                lambda: (
                    state.load_unit_state(store, "bad-loop", default_event_seq=0).get("failures", 0) >= 1
                    and state.load_unit_state(store, "ok-loop", default_event_seq=0).get("runs", 0) >= 1
                ),
                timeout=6.0,
                step=0.04,
            )
            # Edit note to trigger render_dirty, then wait for corpus cache refresh.
            before_calls = corpus_calls[0]
            store.write("concepts/live-note.md", b"---\ntype: guide\nstatus: stable\n---\n# Live\n")
            wait_until(lambda: corpus_calls[0] > before_calls, timeout=3.0, step=0.03)
            time.sleep(0.1)

    raw_live = live_tty.raw.getvalue()
    assert raw_live.startswith(render.ALT_ENTER)
    assert render.ALT_EXIT in raw_live
    assert b"RECENT" in raw_live
    assert b"Watching live-brain (default:2, llm:1)" in raw_live
    after_exit = raw_live.split(render.ALT_EXIT)[-1]
    assert b"stop" in after_exit
    assert b"live-brain" in after_exit
    last_frame = raw_live.split(b"\033[H")[-1].decode("utf-8", "replace")
    assert "bad-loop" in last_frame
    assert "ok-loop" in last_frame
    assert last_frame.index("bad-loop") < last_frame.index("ok-loop")


def test_status_watch_and_live_watch_screen(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise read-only `status.watch_status` and zero-termios live `bf watch` across TTY, non-TTY, signals, and errors."""
    assert status.validate_watch_interval(0.5) == 0.5
    assert status.validate_watch_interval(2.0) == 2.0
    assert status.validate_watch_interval(3600.0) == 3600.0
    for bad_iv in (0.0, 0.49, 3600.1, float("nan"), float("inf"), float("-inf")):
        with pytest.raises(InputError, match=r"between 0\.5 and 3600"):
            status.validate_watch_interval(bad_iv)

    store = make_brain(
        tmp_path,
        "live-brain",
        yaml_extra=(
            "concurrency:\n  default: 2\n  llm: 1\n"
            "loops:\n"
            f"  ok-loop:\n    when: 1m\n    run: [{sys.executable!r}, -c, 'print(1)']\n"
            f"  bad-loop:\n    pool: llm\n    when: 1m\n    run: [{sys.executable!r}, -c, 'import sys; sys.stderr.write(\"boom\\n\"); sys.exit(1)']\n"
        ),
    )

    cached_res = status.status_summary(
        store,
        include_loops=True,
        cached_corpus=(
            {"notes": 7, "memories": 42, "sources": 2, "loops": 99},
            ["concepts"],
            True,
            ["big file"],
            ["cprob"],
        ),
    )
    assert cached_res["counts"] == {"notes": 7, "memories": 42, "sources": 2, "loops": 2}
    assert cached_res["unbuilt_notes"] == ["concepts"]
    assert cached_res["index_stale"] is True
    assert cached_res["scale_warnings"] == ["big file"]
    assert "cprob" in cached_res["problems"]

    ro_root = tmp_path / "ro-watch"
    ro_root.mkdir()
    ro_store = Store(ro_root)
    write_yaml(ro_store)
    ev_stop = threading.Event()
    ev_stop.set()
    non_tty = _FakeStream(tty=False)
    with monkeypatch.context() as mp:
        mp.setattr(sys, "stdout", non_tty)
        rc = status.watch_status(ro_store, interval=1.0, stop_event=ev_stop)
    assert rc == 0
    assert not (ro_root / ".bf").exists()
    out_plain = non_tty.raw.getvalue()
    assert render.ALT_ENTER not in out_plain
    assert b"Brain: ro-watch" in out_plain
    assert b"Refreshing every 1s" in out_plain

    tty_out = _FakeStream(tty=True)
    with monkeypatch.context() as mp:
        mp.setattr(sys, "stdout", tty_out)
        mp.setenv("TERM", "xterm-256color")
        mp.delenv("NO_COLOR", raising=False)
        rc_tty = status.watch_status(store, interval=0.5, stop_event=ev_stop)
    assert rc_tty == 0
    raw_tty = tty_out.raw.getvalue()
    assert raw_tty.startswith(render.ALT_ENTER)
    assert raw_tty.endswith(render.ALT_EXIT)
    assert b"\033[H" in raw_tty
    assert b"\033[J" in raw_tty

    class _InterruptEvent(threading.Event):
        def wait(self, timeout: float | None = None) -> bool:
            assert timeout is not None
            assert 0 < timeout <= 0.2
            raise KeyboardInterrupt

    ki_out = _FakeStream(tty=True)
    with monkeypatch.context() as mp:
        mp.setattr(sys, "stdout", ki_out)
        mp.setenv("TERM", "xterm-256color")
        assert status.watch_status(store, interval=0.5, stop_event=_InterruptEvent()) == 130
    assert ki_out.raw.getvalue().endswith(render.ALT_EXIT)

    pipe_out = _FakeStream(tty=False, fail_pipe=True)
    with monkeypatch.context() as mp:
        mp.setattr(sys, "stdout", pipe_out)
        assert status.watch_status(store, interval=0.5, stop_event=ev_stop) == 0

    class _TermEvent(threading.Event):
        def wait(self, timeout: float | None = None) -> bool:
            assert timeout is not None
            assert 0 < timeout <= 0.2
            os.kill(os.getpid(), signal.SIGTERM)
            return super().wait(0.05)

    term_out = _FakeStream(tty=False)
    with monkeypatch.context() as mp:
        mp.setattr(sys, "stdout", term_out)
        assert status.watch_status(store, interval=0.5, stop_event=_TermEvent()) == 143

    _assert_live_tty_watch_screen(store, monkeypatch)

    live_plain = _FakeStream(tty=False)
    p_stop = threading.Event()
    threading.Timer(0.15, p_stop.set).start()
    with monkeypatch.context() as mp:
        mp.setattr(sys, "stdout", live_plain)
        res_plain = watch.serve(store, fmt="live", stop_event=p_stop)
    assert res_plain["exit_code"] == 0
    plain_watch = live_plain.raw.getvalue()
    assert render.ALT_ENTER not in plain_watch
    assert render.ALT_EXIT not in plain_watch
    assert b"Brain: live-brain" in plain_watch
    assert b"stop" in plain_watch

    # Double-interrupt during teardown must still restore normal screen via ALT_EXIT.
    ki_watch = _FakeStream(tty=True)
    real_shutdown = ThreadPoolExecutor.shutdown
    shot = [False]

    def _boom_shutdown(self_p: ThreadPoolExecutor, *a: Any, **kw: Any) -> None:
        real_shutdown(self_p, *a, **kw)
        if not shot[0]:
            shot[0] = True
            raise KeyboardInterrupt

    ki_stop = threading.Event()
    ki_stop.set()
    with monkeypatch.context() as mp:
        mp.setattr(sys, "stdout", ki_watch)
        mp.setenv("TERM", "xterm-256color")
        mp.setattr(ThreadPoolExecutor, "shutdown", _boom_shutdown)
        with pytest.raises(KeyboardInterrupt):
            watch.serve(store, fmt="live", stop_event=ki_stop)
    assert ki_watch.raw.getvalue().endswith(render.ALT_EXIT)


def test_watch_detects_suspend_wake_settles_and_retries_failed_loops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    store = make_brain(
        tmp_path,
        "wake-brain",
        yaml_extra=(
            "concurrency: 1\nloops:\n"
            f"  net:\n    when: 1h\n    run: [{sys.executable!r}, sensors/ok.py]\n    ingest: upsert\n"
            f"  net2:\n    when: 1h\n    run: [{sys.executable!r}, sensors/ok.py]\n    ingest: upsert\n"
        ),
    )
    store.write("sensors/ok.py", b"print('[]')\n")
    # Seed two failed loops deep inside backoff (failed 10s ago with 4 consecutive failures) under concurrency=1.
    for loop_name in ("net", "net2"):
        _seed_state(store, loop_name, ago_s=10, consec=4, err="URLError", sched_failed=True)

    real_time = time.time
    wall_offset = [0.0]
    ticks = [0]

    def fake_time() -> float:
        return real_time() + wall_offset[0]

    def fake_delay(*_a: object, **_kw: object) -> float:
        ticks[0] += 1
        return 0.05

    monkeypatch.setattr(watch.time, "time", fake_time)
    monkeypatch.setattr(watch, "_WAKE_JUMP_SECS", 30.0)
    monkeypatch.setattr(watch, "_WAKE_SETTLE_SECS", 0.05)
    monkeypatch.setattr(watch, "next_due_delay", fake_delay)

    capsys.readouterr()
    with running_watch(store, timeout=15.0):
        # Wait for two normal ticks and confirm both failed loops stay backed off before any wake jump.
        assert wait_until(lambda: ticks[0] >= 2, timeout=15.0)
        assert state.load_unit_state(store, "net")["status"] == "failed"
        assert state.load_unit_state(store, "net2")["status"] == "failed"

        # Simulate laptop waking after 2 hours of suspend (wall clock jumps while monotonic does not).
        wall_offset[0] = 7200.0
        assert wait_until(
            lambda: (
                state.load_unit_state(store, "net")["status"] == "ok"
                and state.load_unit_state(store, "net2")["status"] == "ok"
            ),
            timeout=30.0,
            step=0.05,
        )
        # Recovered scheduled loops advance schedule watermarks so they are not immediately due again.
        net_st = state.load_unit_state(store, "net")
        assert net_st["last_scheduled"] != ""
        assert net_st["schedule_last"].get("every:3600", "") != ""
        cfg_now = config.load(store)
        due_after, _ = loops.select_due_loops(store, cfg_now, sched_now=datetime.now(UTC))
        assert due_after == []

    events_out = [json.loads(ln) for ln in capsys.readouterr().out.splitlines() if ln.strip()]
    wake_events = [e for e in events_out if e.get("message") == "watch.wake"]
    assert wake_events
    assert wake_events[0].get("slept_seconds", 0) >= 7000.0
    line = render.format_watch_line("watch.wake", {"time": "2026-12-04T12:00:00Z", **wake_events[0]})
    assert "wake" in line
    assert "error" not in line
    assert "resumed after 2h" in line


def test_watch_wake_wakes_daemons_and_preserves_retry_across_tick_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`watch.wake` wakes sleeping daemon backoffs and keeps `wake_retry` alive when a tick raises."""
    py = sys.executable
    store = make_brain(
        tmp_path,
        "wake-err",
        yaml_extra=(
            "loops:\n"
            f"  bot:\n    mode: daemon\n    run: {json.dumps([py, '-c', 'import time; time.sleep(5)'])}\n"
            f"  net:\n    run: {json.dumps([py, '-c', 'print(1)'])}\n    when: 1h\n"
        ),
    )
    stop_ev = threading.Event()
    cfg_loaded = config.load(store)
    sup = watch._WatchSupervisor(store, cfg_loaded, fmt="jsonl", stop_event=stop_ev, color=False)  # noqa: SLF001

    woken: list[str] = []
    d_stop = threading.Event()
    bot_stream = daemon.DaemonStream(store, cfg_loaded.loops["bot"], d_stop, sup.wake_event)
    monkeypatch.setattr(bot_stream, "wake_backoff", lambda: woken.append("bot"))
    sup.daemons["bot"] = ((), bot_stream)
    monkeypatch.setattr(watch, "_WAKE_JUMP_SECS", 30.0)
    monkeypatch.setattr(watch, "_WAKE_SETTLE_SECS", 0.0)
    monkeypatch.setattr(watch.time, "time", lambda: 10000.0)
    monkeypatch.setattr(watch.time, "monotonic", lambda: 100.0)
    sup.wake_event.set()
    woke, _, _ = sup._wait_after_tick(0.01, last_wall=5000.0, last_mono=99.0)  # noqa: SLF001
    assert woke is True
    assert woken == ["bot"]

    # When the tick immediately following a wake raises, `wake_retry` must be preserved for the next tick.
    seen_wake_flags: list[bool] = []
    call_n = [0]

    def fake_run_one_tick(*, first: bool, dirty: bool, wake_retry: bool = False) -> float | None:
        del first, dirty
        call_n[0] += 1
        seen_wake_flags.append(wake_retry)
        if call_n[0] == 2:
            raise OSError("transient disk error")
        if call_n[0] >= 3:
            stop_ev.set()
            return None
        return 0.01

    waits_n = [0]

    def fake_wait_after_tick(wait_secs: float, last_wall: float, last_mono: float) -> tuple[bool, float, float]:
        del wait_secs
        waits_n[0] += 1
        return (waits_n[0] == 1), last_wall, last_mono

    monkeypatch.setattr(sup, "_run_one_tick", fake_run_one_tick)
    monkeypatch.setattr(sup, "_wait_after_tick", fake_wait_after_tick)
    sup.run_ticks()
    assert seen_wake_flags == [False, True, True]


def test_watch_loop_recovery_sweep_cooldown_and_no_storms(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A `failed -> ok` cycle loop triggers one rate-limited recovery sweep without storms from healthy/broken loops."""
    for col in (False, True):
        ln_loop = render.format_watch_line(
            "watch.recover", {"time": "2026-12-05T08:00:00Z", "reason": "loop_recovered", "loop": "probe"}, color=col
        )
        assert "recover" in ln_loop
        assert "retrying failed loops after probe recovered" in ln_loop
        assert "error" not in ln_loop
        ln_sig = render.format_watch_line(
            "watch.recover", {"time": "2026-12-05T08:00:00Z", "reason": "signal"}, color=col
        )
        assert "recover" in ln_sig
        assert "retrying failed loops (SIGUSR1)" in ln_sig
        ln_other = render.format_watch_line("watch.recover", {"time": "2026-12-05T08:00:00Z"}, color=col)
        assert "retrying failed loops" in ln_other

    py = sys.executable
    store = make_brain(
        tmp_path,
        "recover-brain",
        yaml_extra=(
            "concurrency: 2\nloops:\n"
            f"  probe:\n    when: 1m\n    run: {json.dumps([py, '-c', 'print(1)'])}\n"
            f"  backed:\n    when: 1h\n    run: {json.dumps([py, '-c', 'print(1)'])}\n"
            f"  broken:\n    when: 1h\n    run: {json.dumps([py, '-c', 'import sys; sys.exit(1)'])}\n"
            f"  manual-fail:\n    run: {json.dumps([py, '-c', 'print(1)'])}\n"
            f"  paused-fail:\n    when: 1h\n    run: {json.dumps([py, '-c', 'print(1)'])}\n"
        ),
    )
    # `probe` failed 120s ago (1x failure -> 60s backoff expired, immediately due);
    # `backed` and `broken` failed 10s ago (4x failures -> deep in backoff).
    _seed_state(store, "probe", ago_s=120, consec=1, err="URLError", sched_failed=True)
    _seed_state(store, "backed", ago_s=10, consec=4, err="URLError", sched_failed=True)
    _seed_state(store, "broken", ago_s=10, consec=4, err="URLError", sched_failed=True)
    _seed_state(store, "manual-fail", ago_s=10, consec=2, err="URLError", sched_failed=True)
    _seed_state(store, "paused-fail", ago_s=10, consec=2, err="URLError", paused=True, sched_failed=True)

    monkeypatch.setattr(watch, "next_due_delay", lambda *_a, **_kw: 0.05)
    capsys.readouterr()
    with running_watch(store, timeout=10.0):
        wait_until(
            lambda: (
                state.load_unit_state(store, "probe")["status"] == "ok"
                and state.load_unit_state(store, "backed")["status"] == "ok"
                and state.load_unit_state(store, "broken")["runs"] >= 5
            ),
            timeout=15.0,
            step=0.04,
        )
        # Allow a few extra ticks to confirm cooldown prevents storm retries on `broken`.
        time.sleep(0.25)

    assert state.load_unit_state(store, "probe")["status"] == "ok"
    assert state.load_unit_state(store, "backed")["status"] == "ok"
    # Permanently broken loop was retried once during the sweep, not stormed.
    assert state.load_unit_state(store, "broken")["status"] == "failed"
    assert state.load_unit_state(store, "broken")["runs"] == 5
    # Manual-only and paused failed loops stay untouched.
    assert state.load_unit_state(store, "manual-fail")["runs"] == 2
    assert state.load_unit_state(store, "paused-fail")["runs"] == 2

    ev_lines = [json.loads(ln) for ln in capsys.readouterr().out.splitlines() if ln.strip()]
    rec_evs = [e for e in ev_lines if e.get("message") == "watch.recover"]
    assert len(rec_evs) == 1
    assert rec_evs[0]["ok"] is True
    assert rec_evs[0]["reason"] == "loop_recovered"
    assert rec_evs[0]["loop"] == "probe"

    # Healthy loop succeeding (`consecutive_failures == 0`) NEVER sets `recovered_loop` even with 0s cooldown.
    cfg_now = config.load(store)
    sup = watch._WatchSupervisor(store, cfg_now, fmt="jsonl", stop_event=threading.Event(), color=False)  # noqa: SLF001
    monkeypatch.setattr(watch, "_RECOVERY_COOLDOWN", 0.0)
    sup._run_bg(DueItem(cfg_now.loops["probe"], "schedule", schedules=cfg_now.loops["probe"].schedules))  # noqa: SLF001
    assert sup.recovered_loop is None


def test_watch_sigusr1_recovers_failed_loops_and_wakes_daemons(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`SIGUSR1` clears `busy_until`, wakes daemon backoffs, emits `watch.recover`, and retries failed scheduled loops."""
    if not hasattr(signal, "SIGUSR1"):
        pytest.skip("SIGUSR1 not available on this platform")

    py = sys.executable
    store = make_brain(
        tmp_path,
        "usr1-brain",
        yaml_extra=(
            "loops:\n"
            f"  bot:\n    mode: daemon\n    run: {json.dumps([py, '-c', 'import time; time.sleep(5)'])}\n"
            f"  net:\n    when: 1h\n    run: {json.dumps([py, '-c', 'print(1)'])}\n"
            f"  manual-fail:\n    run: {json.dumps([py, '-c', 'print(1)'])}\n"
        ),
    )
    _seed_state(store, "net", ago_s=10, consec=4, err="URLError", sched_failed=True)
    _seed_state(store, "manual-fail", ago_s=10, consec=2, err="URLError", sched_failed=True)

    # Verify `_trigger_signal_recovery()` clears `busy_until` and wakes daemon backoffs directly.
    cfg_d = config.load(store)
    sup = watch._WatchSupervisor(store, cfg_d, fmt="jsonl", stop_event=threading.Event(), color=False)  # noqa: SLF001
    sup.busy_until["net"] = time.monotonic() + 60.0
    woken_direct: list[str] = []
    d_stop = threading.Event()
    bot_d = daemon.DaemonStream(store, cfg_d.loops["bot"], d_stop, sup.wake_event)
    monkeypatch.setattr(bot_d, "wake_backoff", lambda: woken_direct.append("bot"))
    sup.daemons["bot"] = ((), bot_d)
    sup._trigger_signal_recovery()  # noqa: SLF001
    assert sup.busy_until == {}
    assert woken_direct == ["bot"]
    capsys.readouterr()

    # End-to-end main-thread `SIGUSR1` delivery to `watch.serve()`.
    orig_usr1 = signal.getsignal(signal.SIGUSR1)
    real_wake_backoff = daemon.DaemonStream.wake_backoff
    woken_daemons: list[str] = []

    def _spy_wake_backoff(self_d: daemon.DaemonStream) -> None:
        woken_daemons.append(self_d.unit.name)
        real_wake_backoff(self_d)

    ticks = [0]

    def _fast_delay(*_a: object, **_kw: object) -> float:
        ticks[0] += 1
        return 0.05

    monkeypatch.setattr(daemon.DaemonStream, "wake_backoff", _spy_wake_backoff)
    monkeypatch.setattr(watch, "next_due_delay", _fast_delay)

    stop_ev = threading.Event()
    driver_err: list[BaseException] = []

    def _driver() -> None:
        try:
            assert wait_until(lambda: ticks[0] >= 2, timeout=10.0)
            assert state.load_unit_state(store, "net")["status"] == "failed"
            os.kill(os.getpid(), signal.SIGUSR1)
            wait_until(lambda: state.load_unit_state(store, "net")["status"] == "ok", timeout=15.0, step=0.04)
        except BaseException as exc:
            driver_err.append(exc)
        finally:
            stop_ev.set()

    capsys.readouterr()
    driver = threading.Thread(target=_driver, daemon=True)
    driver.start()
    try:
        res = watch.serve(store, fmt="jsonl", stop_event=stop_ev)
    finally:
        stop_ev.set()
        driver.join(timeout=10.0)
    assert not driver_err, driver_err[0]
    assert res["exit_code"] == 0
    assert signal.getsignal(signal.SIGUSR1) == orig_usr1
    assert state.load_unit_state(store, "net")["status"] == "ok"
    assert state.load_unit_state(store, "manual-fail")["runs"] == 2
    assert "bot" in woken_daemons

    ev_lines = [json.loads(ln) for ln in capsys.readouterr().out.splitlines() if ln.strip()]
    sig_evs = [e for e in ev_lines if e.get("message") == "watch.recover" and e.get("reason") == "signal"]
    assert len(sig_evs) == 1
    assert sig_evs[0]["ok"] is True


def test_watch_polls_declared_run0_scripts_confined_and_reloads_daemon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`watch_poll` detects edits to brain-confined loop `run[0]` scripts, rejects escapes/symlinks, and reloads daemons."""
    store = make_brain(tmp_path, "run0-watch")
    root = store.root

    # Create scripts in custom folders, nested folders, and an external symlink target.
    ext_script = tmp_path / "outside.sh"
    ext_script.write_text("#!/bin/sh\necho outside\n")
    ext_script.chmod(0o755)

    store.write("services/custom_d.py", b"print('v1')\n")
    store.write("scripts/worker.sh", b"#!/bin/sh\necho v1\n")
    store.write("sensors/nested/deep.py", b"print('deep')\n")
    store.write("clients/abs_tool.py", b"print('abs')\n")
    store.write("services/disabled_d.py", b"print('off')\n")
    (root / "services" / "sym.py").symlink_to(ext_script)

    write_yaml(
        store,
        "loops:\n"
        "  d-custom:\n    mode: daemon\n    run: [services/custom_d.py]\n"
        "  c-dot:\n    run: [./scripts/worker.sh, --flag]\n"
        "  c-nested:\n    run: [sensors/nested/deep.py]\n"
        f"  c-abs-in:\n    run: [{(root / 'clients' / 'abs_tool.py').as_posix()!r}]\n"
        "  c-path-bin:\n    run: [python3, -c, 'print(1)']\n"
        f"  c-ext-abs:\n    run: [{ext_script.as_posix()!r}]\n"
        "  c-escape:\n    run: [../outside.sh]\n"
        "  c-sym:\n    run: [services/sym.py]\n"
        "  c-off:\n    enabled: false\n    run: [services/disabled_d.py]\n"
        "  c-unwatched:\n    run: [memories/fake.sh]\n",
    )
    cfg = config.load(store)
    declared = watch_poll.declared_loop_scripts(store, cfg)
    assert declared == (
        "clients/abs_tool.py",
        "scripts/worker.sh",
        "sensors/nested/deep.py",
        "services/custom_d.py",
        "services/sym.py",
    )

    snap = watch_poll.scan_watch_snapshot(
        store,
        script_paths=(*declared, "../outside.sh", ".git/HEAD", "memories/fake.sh"),
    )
    assert {"services/custom_d.py", "scripts/worker.sh", "sensors/nested/deep.py", "clients/abs_tool.py"} <= set(snap)
    # Symlinks, escapes, and unwatched roots are never snapshotted.
    assert "services/sym.py" not in snap
    assert "../outside.sh" not in snap
    assert ".git/HEAD" not in snap
    assert "memories/fake.sh" not in snap

    declared_set = frozenset(declared)
    assert watch_poll.classify_change(store, "services/custom_d.py", script_paths=declared_set) == "config"
    assert watch_poll.classify_change(store, "scripts/worker.sh", script_paths=declared_set) == "config"
    assert watch_poll.classify_change(store, "services/unrelated.py", script_paths=declared_set) == ""
    assert (
        watch_poll.classify_change(store, ".bf/state/d-custom.json", script_paths={".bf/state/d-custom.json"}) == "wake"
    )

    # `poll_changes` detects edit and deletion of a declared `run[0]` script outside sensors/routines/agents.
    stop_p = threading.Event()
    seen_changes: list[set[str]] = []
    init_snap = watch_poll.scan_watch_snapshot(store, (), declared)

    def _run_poller() -> None:
        for chg in watch_poll.poll_changes(
            store,
            stop_p,
            get_script_paths=lambda: declared,
            initial_snap=init_snap,
            interval=0.02,
        ):
            seen_changes.append(chg)
            if len(seen_changes) >= 2:
                stop_p.set()

    pt = threading.Thread(target=_run_poller, daemon=True)
    pt.start()
    try:
        store.write("scripts/worker.sh", b"#!/bin/sh\necho v2-longer\n")
        assert wait_until(lambda: any("scripts/worker.sh" in c for c in seen_changes), timeout=3.0)
        store.delete("scripts/worker.sh")
        assert wait_until(lambda: len(seen_changes) >= 2, timeout=3.0)
        assert "scripts/worker.sh" in seen_changes[-1]
    finally:
        stop_p.set()
        pt.join(timeout=3.0)
        assert not pt.is_alive()

    # End-to-end live `bf watch` reloads a daemon when its declared `run[0]` executable script changes.
    live_store = make_brain(
        tmp_path,
        "run0-live",
        yaml_extra="loops:\n  exec-d:\n    mode: daemon\n    run: [services/live_exec.py]\n    emit: loop.event\n",
    )
    live_store.write(
        "services/live_exec.py",
        (
            f"#!{sys.executable}\n"
            "import json, time\n"
            "print(json.dumps({'id': 'run0-v1', 'kind': 'run0.ver'}), flush=True)\n"
            "time.sleep(10)\n"
        ).encode(),
        mode=0o755,
    )
    monkeypatch.setattr(watch_poll, "POLL_INTERVAL", 0.05)
    with running_watch(live_store):
        assert _wait_event(live_store, "run0.ver", "run0-v1")
        live_store.write(
            "services/live_exec.py",
            (
                f"#!{sys.executable}\n"
                "import json, time\n"
                "print(json.dumps({'id': 'run0-v2', 'kind': 'run0.ver'}), flush=True)\n"
                "time.sleep(10)\n"
            ).encode(),
            mode=0o755,
        )
        assert _wait_event(live_store, "run0.ver", "run0-v2")


def test_watch_sigterm_recovery_byte_cursor_flush_and_script_placeholders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`record_run` defaults, byte cursor flush, final stdout drain, wake/loop_recovered cooldown, and `{{loop}}` scripts/daemon_sig."""
    st = make_brain(tmp_path, "sig-ops")
    assert (
        loop_exec.record_run(
            st, "missing-loop", "r1", "2026-12-05T00:00:00Z", ended=datetime(2026, 12, 5, tzinfo=UTC), dur_ms=1, code=0
        )
        == {}
    )

    # 2. Byte-based cursor flush & DaemonStream final stdout drain.
    st.write(
        "bf.yaml",
        (
            f"version: {FORMAT}\nname: sig-ops\nloops:\n"
            f"  idle-ev:\n    when:\n      event:\n        kind: never.hits\n    run: [{sys.executable!r}, -c, 'print(1)']\n"
            f"  short-daemon:\n    mode: daemon\n    emit: d.ev\n"
            f'    run: [{sys.executable!r}, -c, \'import json; print(json.dumps({{"id":"fin"}}), flush=True)\']\n'
            f"  alpha:\n    run: ['clients/alpha.py']\n"
            f"  my-d:\n    mode: daemon\n    run: [python3, 'sensors/{{{{loop}}}}.py']\n"
        ).encode(),
    )
    cfg = config.load(st)
    now = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
    loops.select_due_loops(st, cfg, sched_now=now)
    init_seq = state.load_unit_state(st, "idle-ev")["event_seq"]
    events.append_event(st, "big.ev", "ext", {"blob": "x" * 2048}, now=now)
    with monkeypatch.context() as mp:
        mp.setattr(loops, "_CURSOR_FLUSH_STRIDE", 999999)
        mp.setattr(loops, "_CURSOR_FLUSH_BYTES", 1024)
        loops.select_due_loops(st, cfg, sched_now=now)
    assert state.load_unit_state(st, "idle-ev")["event_seq"] == init_seq + 1

    ds = daemon.DaemonStream(st, cfg.loops["short-daemon"], threading.Event(), threading.Event())
    assert ds.in_backoff is False
    ds._run_child_once(  # noqa: SLF001
        cfg.loops["short-daemon"].run, os.environ, "r-fin", "2026-12-05T12:00:00Z", "loops.short-daemon", ()
    )
    assert any(e["kind"] == "d.ev" and e["data"].get("id") == "fin" for e in events.read_events(st)[0])

    # 3. Watch recovery cooldown & backoff daemon wake without other failed scheduled loops.
    sup = watch._WatchSupervisor(st, cfg, fmt="jsonl", color=False, stop_event=threading.Event())  # noqa: SLF001
    sup._append_wake_retries(cfg, now, frozenset(), [], [], wake_retry=True, now_m=100.0)  # noqa: SLF001
    assert sup.last_recover_mono == 100.0
    woken: list[bool] = []
    emitted_ev: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(sup, "_has_backoff_daemons", lambda: True)
    monkeypatch.setattr(sup, "_wake_daemons", lambda: woken.append(True))
    monkeypatch.setattr(sup, "_emit_event", lambda k, p: emitted_ev.append((k, p)))
    sup._append_wake_retries(cfg, now, frozenset(), [], [], wake_retry=False, recovered_by="a", now_m=200.0)  # noqa: SLF001
    assert woken == []
    sup._append_wake_retries(cfg, now, frozenset(), [], [], wake_retry=False, recovered_by="a", now_m=500.0)  # noqa: SLF001
    assert woken == [True]
    assert emitted_ev == [("watch.recover", {"ok": True, "reason": "loop_recovered", "loop": "a"})]

    # 4. `declared_loop_scripts` & `daemon_sig` expand `{{loop}}` across all `run:` tokens and reject escapes.
    assert watch_poll.declared_loop_scripts(st, cfg) == ("clients/alpha.py", "sensors/my-d.py")
    prog_cfg = config.Config(
        name="sig-ops",
        loops={
            "alpha": config.LoopSpec(name="alpha", run=("{{brain}}/scripts/{{loop}}.py",)),
            "beta": config.LoopSpec(name="beta", run=("python3", "clients/{{loop}}.py")),
            "gamma": config.LoopSpec(name="gamma", run=("python3", "routines/sub/worker.py")),
            "escape": config.LoopSpec(name="escape", run=("{{brain}}/../outside/{{loop}}.py",)),
        },
    )
    assert watch_poll.declared_loop_scripts(st, prog_cfg) == (
        "clients/beta.py",
        "routines/sub/worker.py",
        "scripts/alpha.py",
    )
    st.write("sensors/my-d.py", b"print('v1')\n")
    sig1 = watch_poll.daemon_sig(st, cfg.loops["my-d"], {}, {})
    st.write("sensors/my-d.py", b"print('v2')\n")
    assert sig1 != watch_poll.daemon_sig(st, cfg.loops["my-d"], {}, {})


def test_daemon_lock_contention_spawn_error_and_stdout_eof_shutdown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lock contention never clobbers live state; normal stop/spawn errors record under lock; stdout EOF never deadlocks."""
    store = make_brain(
        tmp_path,
        "daemon-lock",
        yaml_extra=(
            f"loops:\n"
            f"  live-d:\n    mode: daemon\n    run: [{sys.executable!r}, -c, 'import time; time.sleep(30)']\n"
            f"  quiet-d:\n    mode: daemon\n    run: [{sys.executable!r}, -c, 'import os, signal, sys, time; signal.signal(signal.SIGTERM, lambda *_: sys.exit(0)); os.close(1); time.sleep(30)']\n"
        ),
    )
    cfg = config.load(store)
    spec = cfg.loops["live-d"]
    state.save_unit_state(store, {**state.default_unit_state("live-d"), "status": "running", "runs": 7})

    # 1. Contending DaemonStream sees BusyError before touching state/env and preserves live state.
    stop_busy, busy_events = threading.Event(), []
    ds_busy = daemon.DaemonStream(
        store, spec, stop_busy, threading.Event(), on_event=lambda k, d: busy_events.append((k, d))
    )
    with loop_lock(store, "live-d"):
        ds_busy.start()
        assert wait_until(lambda: any(d.get("state") == "busy" for _, d in busy_events))
        assert not (store.root / ".bf" / "state" / "live-d").exists()
        stop_busy.set()
        ds_busy.terminate()
    after_busy = state.load_unit_state(store, "live-d")
    assert (after_busy["status"], after_busy["runs"], after_busy["failures"]) == ("running", 7, 0)

    # 2. Normal stop records terminal "stopped" under loop_lock.
    saw_locked_on_stop: list[bool] = []
    real_save = state.save_unit_state

    def _spy_save(st_s: Store, doc: dict[str, Any], **kw: Any) -> None:
        if doc.get("name") == "live-d" and doc.get("status") == "stopped":
            saw_locked_on_stop.append(state.is_loop_locked(st_s, "live-d"))
        real_save(st_s, doc, **kw)

    stop_ev = threading.Event()
    ds = daemon.DaemonStream(store, spec, stop_ev, threading.Event())
    with monkeypatch.context() as mp:
        mp.setattr(state, "save_unit_state", _spy_save)
        ds.start()
        assert wait_until(lambda: ds.proc is not None)
        stop_ev.set()
        ds.terminate()
    assert state.load_unit_state(store, "live-d")["status"] == "stopped"
    assert saw_locked_on_stop == [True]

    # 3. Spawn OSError writes "failed" once under loop_lock.
    bad_spec = config.LoopSpec(name="bad-d", run=("/nonexistent-bf-spawn-binary",), mode="daemon")
    stop_bad, failed_ev, writes = threading.Event(), threading.Event(), []

    def _track_save(s: Store, doc: dict[str, Any], **kw: Any) -> None:
        if doc.get("name") == "bad-d":
            writes.append((str(doc.get("status")), state.is_loop_locked(s, "bad-d")))
        real_save(s, doc, **kw)

    ds_bad = daemon.DaemonStream(
        store,
        bad_spec,
        stop_bad,
        threading.Event(),
        on_event=lambda _k, d: failed_ev.set() if d.get("state") == "failed" else None,
    )
    with monkeypatch.context() as mp:
        mp.setattr(state, "save_unit_state", _track_save)
        mp.setattr(loop_exec, "save_unit_state", _track_save)
        ds_bad.start()
        assert failed_ev.wait(timeout=3.0)
        stop_bad.set()
        ds_bad.terminate()
    assert writes == [("failed", True)]

    # 4. Daemon closing stdout while alive never deadlocks signal_stop() / terminate().
    stop_q = threading.Event()
    ds_q = daemon.DaemonStream(store, cfg.loops["quiet-d"], stop_q, threading.Event())
    ds_q.start()
    try:
        assert wait_until(lambda: ds_q.proc is not None)
        time.sleep(0.2)
        stop_q.set()
        sig_done = threading.Event()
        threading.Thread(target=lambda: (ds_q.signal_stop(), sig_done.set()), daemon=True).start()
        assert sig_done.wait(timeout=2.0), "signal_stop deadlocked after daemon stdout EOF"
    finally:
        stop_q.set()
        ds_q.terminate()
    assert state.load_unit_state(store, "quiet-d")["status"] == "stopped"
