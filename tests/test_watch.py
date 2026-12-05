"""Tests for headless/live bf watch supervisor, DaemonStream, live reload, rate limits, and status --watch."""

from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from bf import config, daemon, engine, events, index, loops, models, proc, records, render, state, status, watch
from bf.models import FORMAT, NOTES_FILE, Error
from bf.storage import Store, loop_lock, private_dir


def _load_jsonl(store: Store, path: str) -> list[dict[str, Any]]:
    return [rec for _, rec in records.iter_jsonl(store, path)]


def test_status_degraded_overdue_orphans_lazy_imports_and_watch_supervisor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    proc_chk = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys, bf.markdown, bf.engine, bf.loops, bf.watch, bf.index; "
                "bad = {'yaml', 'croniter', 'jsonschema', 'jsonschema_rs', 'markdown', 'markdown_it', 'rich', 'watchfiles', 'mcp'}; "
                "assert not (bad & set(sys.modules)), bad & set(sys.modules)"
            ),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc_chk.returncode == 0, proc_chk.stderr

    root = tmp_path / "ops-status"
    engine.init_brain(root, name="ops-status")
    store = Store(root)
    now = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
    store.write(
        "bf.yaml",
        (
            f"version: {FORMAT}\nname: ops-status\nloops:\n"
            "  ing-deg:\n    when: 30m\n    run: [echo]\n    ingest:\n      source: items\n"
            "  overdue-every:\n    when: 1h\n    run: [echo]\n"
            "  overdue-cron:\n    when: '0 8 * * *'\n    run: [echo]\n"
            "  healthy:\n    when: 1h\n    run: [echo]\n"
            "  failing:\n    when: 5m\n    run: [echo]\n"
            "  off:\n    run: [echo]\n    enabled: false\n"
            "  live-d:\n    mode: daemon\n    run: [echo]\n    emit: loop.message\n"
        ).encode(),
    )

    def save_st(
        name: str,
        st_name: str,
        *,
        ago_s: int = 10,
        summary: dict[str, object] | None = None,
        err: str = "",
        consec: int = 0,
    ) -> None:
        ts = (now - timedelta(seconds=ago_s)).isoformat().replace("+00:00", "Z")
        loops.save_unit_state(
            store,
            {
                "name": name,
                "status": st_name,
                "updated": ts,
                "last_start": ts,
                "last_end": "" if st_name == "running" else ts,
                "last_success": "" if st_name == "failed" else ts,
                "runs": 2,
                "failures": consec,
                "consecutive_failures": consec,
                "event_failures": 0,
                "duration_ms": 200,
                "last_run": summary or {},
                "error": err,
            },
        )

    save_st("ing-deg", "ok", ago_s=60, summary={"records": 5, "added": 2, "incomplete": True})
    save_st("overdue-every", "ok", ago_s=12000, summary={"records": 2})
    save_st("overdue-cron", "ok", ago_s=86400, summary={"records": 2})
    save_st("healthy", "ok", ago_s=300, summary={"records": 4})
    save_st("failing", "failed", ago_s=15, err="boom \x1b[31m bad", consec=3)
    save_st("off", "failed", ago_s=15, err="ignored while disabled", consec=2)
    save_st("live-d", "running", ago_s=3600)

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

    w_root = tmp_path / "svc-watch"
    engine.init_brain(w_root, name="svc-watch")
    w_store = Store(w_root)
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

    w_store.write(
        "bf.yaml",
        f"version: {FORMAT}\nname: svc-watch\nloops:\n"
        f"  tcp:\n    mode: daemon\n    run: [{sys.executable!r}, services/tcp_srv.py, '{port}']\n".encode(),
    )
    stop_w = threading.Event()
    capsys.readouterr()
    wt = threading.Thread(target=lambda: watch.serve(w_store, fmt="jsonl", stop_event=stop_w), daemon=True)
    wt.start()
    resp_text = ""
    try:
        dl = time.monotonic() + 8.0
        while time.monotonic() < dl:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=1) as client:
                    resp_text = client.recv(64).decode("utf-8")
                    break
            except OSError:
                time.sleep(0.05)
        assert resp_text == "daemon-ready"

        with pytest.raises(models.BusyError, match="another bf watch is already running"):
            watch.serve(w_store, fmt="jsonl")
        assert status.status_summary(w_store)["brain"] == "svc-watch"

        dl_b = time.monotonic() + 8.0
        step = 0
        while time.monotonic() < dl_b and "concepts/live-edit.md" not in w_store.read(NOTES_FILE).decode():
            if step % 10 == 1:
                w_store.write("concepts/live-edit.md", b"---\ntype: guide\nstatus: stable\n---\n# Live Edit\n")
            step += 1
            time.sleep(0.05)
        assert "concepts/live-edit.md" in w_store.read(NOTES_FILE).decode()
    finally:
        stop_w.set()
        wt.join(timeout=6.0)
        assert not wt.is_alive()

    assert loops.load_unit_state(w_store, "tcp")["status"] == "stopped"
    w_events = [json.loads(ln) for ln in capsys.readouterr().out.splitlines() if ln.strip()]
    assert any(e.get("message") == "watch.started" for e in w_events)
    assert any(e.get("message") == "watch.daemon" and e.get("ok") is True for e in w_events)
    assert any(e.get("message") == "watch.stopped" for e in w_events)

    stop_txt = threading.Event()
    monkeypatch.setattr(watch, "_poll_changes", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("poll failed")))
    monkeypatch.setattr(watch, "next_due_delay", lambda *_a, **_kw: 0.05)
    capsys.readouterr()
    txt_res: dict[str, Any] = {}
    txt_t = threading.Thread(
        target=lambda: txt_res.update(watch.serve(store, fmt="text", stop_event=stop_txt)), daemon=True
    )
    txt_t.start()
    try:
        dl_o = time.monotonic() + 5.0
        txt_buf = ""
        while time.monotonic() < dl_o:
            txt_buf += capsys.readouterr().out
            if "OSError" in txt_buf and "Watching ops-status" in txt_buf:
                break
            time.sleep(0.02)
        assert "Watching ops-status" in txt_buf
        assert "OSError" in txt_buf
    finally:
        stop_txt.set()
        txt_t.join(timeout=5.0)
        assert not txt_t.is_alive()
    assert txt_res["exit_code"] == 0


def test_daemon_health_timer_overflow_and_backoff(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "daemon-heal"
    engine.init_brain(root, name="daemon-heal")
    store = Store(root)
    unit = config.LoopSpec(
        name="bot",
        run=(sys.executable, "-c", "import time; time.sleep(5)"),
        mode="daemon",
        emit="loop.message",
    )
    loops.save_unit_state(
        store,
        {
            **loops.load_unit_state(store, "bot"),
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
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            doc = loops.load_unit_state(store, "bot")
            if doc.get("status") == "running" and doc.get("consecutive_failures") == 0 and doc.get("error") == "":
                break
            time.sleep(0.03)
        final_doc = loops.load_unit_state(store, "bot")
        assert (final_doc["status"], final_doc["consecutive_failures"], final_doc["error"]) == ("running", 0, "")
        assert final_doc["last_success"]
    finally:
        stop_ev.set()
        stream.terminate()
    assert loops.load_unit_state(store, "bot")["status"] == "stopped"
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
    h_dl = time.monotonic() + 5.0
    while time.monotonic() < h_dl and loops.load_unit_state(store, "huge")["status"] != "failed":
        time.sleep(0.02)
    h_stop.set()
    huge_d.terminate()
    huge_st = loops.load_unit_state(store, "huge")
    assert huge_st["status"] == "failed"
    assert "exceeds 64 bytes" in huge_st["error"]


def _assert_live_reload_and_rate_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> Store:
    live_root = tmp_path / "live-reload"
    engine.init_brain(live_root, name="live-reload")
    live_store = Store(live_root)
    live_store.write(
        "routines/live_d.py",
        b"import json, os, time\n"
        b"print('[1,2]', flush=True)\n"
        b"print(json.dumps({'id': 'v1-' + os.environ.get('D_TAG', 'none'), 'kind': 'daemon.ver'}), flush=True)\n"
        b"time.sleep(10)\n",
    )
    live_store.write(".env", b"D_TAG=init\n", mode=0o600)
    live_store.write(
        "bf.yaml",
        f"version: {FORMAT}\nname: live-reload\nloops:\n"
        f"  live-d:\n    mode: daemon\n    env_from: [D_TAG]\n    run: [{sys.executable!r}, routines/live_d.py]\n    emit: loop.event\n"
        f"  ev-burst:\n    when:\n      - event: burst.ev\n    run: [{sys.executable!r}, -c, 'print(\"ok\")']\n".encode(),
    )
    state.reset_loops(live_store, ("ev-burst",))

    def wait_event_id(target_id: str) -> bool:
        dl = time.monotonic() + 8.0
        while time.monotonic() < dl:
            evs, _ = events.read_events(live_store)
            if any(e.get("kind") == "daemon.ver" and e.get("data", {}).get("id") == target_id for e in evs):
                return True
            time.sleep(0.05)
        return False

    stop_live = threading.Event()
    capsys.readouterr()
    with monkeypatch.context() as mp_live:
        from bf import watch_poll

        mp_live.setattr(watch_poll, "EVENT_RATE_MAX", 1)
        mp_live.setattr(watch, "next_due_delay", lambda *_a, **_kw: 0.05)
        live_t = threading.Thread(
            target=lambda: watch.serve(live_store, fmt="jsonl", stop_event=stop_live), daemon=True
        )
        live_t.start()
        try:
            assert wait_event_id("v1-init")
            assert "emitted event must be a JSON object" in live_store.read("logs/live-d.jsonl").decode()
            events.append_event(live_store, "burst.ev", "test", {"id": "b-0"})
            dl_rl = time.monotonic() + 5.0
            while time.monotonic() < dl_rl and loops.load_unit_state(live_store, "ev-burst")["runs"] < 1:
                time.sleep(0.03)
            assert loops.load_unit_state(live_store, "ev-burst")["runs"] >= 1
            events.append_event(live_store, "burst.ev", "test", {"id": "b-1"})
            dl_rl2 = time.monotonic() + 5.0
            rl_out = ""
            while time.monotonic() < dl_rl2:
                rl_out += capsys.readouterr().out
                if "event rate limit reached" in rl_out:
                    break
                time.sleep(0.03)
            assert "event rate limit reached" in rl_out
            # Unrelated .env key change must not restart the daemon.
            start_before = loops.load_unit_state(live_store, "live-d")["last_start"]
            live_store.write(".env", b"D_TAG=init\nUNRELATED_KEY=changed\n", mode=0o600)
            time.sleep(0.7)
            assert loops.load_unit_state(live_store, "live-d")["last_start"] == start_before
            live_store.write(".env", b"D_TAG=rotated\nUNRELATED_KEY=changed\n", mode=0o600)
            assert wait_event_id("v1-rotated")
            live_store.write(
                "routines/live_d.py",
                b"import json, os, time\n"
                b"print(json.dumps({'id': 'v2-' + os.environ.get('D_TAG', 'none'), 'kind': 'daemon.ver'}), flush=True)\n"
                b"time.sleep(10)\n",
            )
            assert wait_event_id("v2-rotated")
            live_store.write(".env", b"D_TAG=bad\n", mode=0o644)
            dl_err = time.monotonic() + 5.0
            saw_err = False
            while time.monotonic() < dl_err:
                if "mode 600" in capsys.readouterr().out:
                    saw_err = True
                    break
                time.sleep(0.05)
            assert saw_err
            assert loops.load_unit_state(live_store, "live-d")["status"] == "running"
            live_store.write(".env", b"D_TAG=fixed\n", mode=0o600)
            live_store.write("bf.yaml", f"version: {FORMAT}\nname: live-reload\n".encode())
            dl_stop = time.monotonic() + 6.0
            while time.monotonic() < dl_stop and loops.load_unit_state(live_store, "live-d")["status"] != "stopped":
                time.sleep(0.05)
            assert loops.load_unit_state(live_store, "live-d")["status"] == "stopped"
        finally:
            stop_live.set()
            live_t.join(timeout=6.0)
            assert not live_t.is_alive()
    return live_store


def _assert_broken_pipe_drain_and_event_edges(
    tmp_path: Path, live_store: Store, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Store, Store]:
    class _BrokenBuf:
        def write(self, _b: bytes) -> int:
            raise BrokenPipeError

        def flush(self) -> None:
            pass

    class _BrokenOut:
        buffer = _BrokenBuf()

        def isatty(self) -> bool:
            return False

        def flush(self) -> None:
            pass

    bp_calls: list[int] = []
    with monkeypatch.context() as mp_bp:
        mp_bp.setattr(models, "silence_broken_pipe", lambda: bp_calls.append(1))
        mp_bp.setattr(sys, "stdout", _BrokenOut())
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
    bare_st.write("bf.yaml", f"version: {FORMAT}\nname: bare\n".encode())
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

    ev_auto_root = tmp_path / "ev-auto"
    engine.init_brain(ev_auto_root, name="ev-auto")
    ev_st = Store(ev_auto_root)
    ev_st.write(".env", b"OPAQUE_CRED=opaque_secret_value_123456\n", mode=0o600)
    ev_st.write(
        "bf.yaml",
        f"version: {FORMAT}\nname: ev-auto\nloops:\n"
        f"  brand-new:\n    when:\n      - event: ping.now\n    run: [{sys.executable!r}, -c, 'print(\"ok\")']\n"
        f"  self-guard:\n    when:\n      - event: loop.succeeded\n    run: [{sys.executable!r}, -c, 'print(\"ok\")']\n"
        f'  emitter:\n    env_from: [OPAQUE_CRED]\n    run: [{sys.executable!r}, -c, \'import json, os; print(json.dumps({{"note": os.environ["OPAQUE_CRED"]}}))\']\n    emit: secret.ev\n'.encode(),
    )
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
    return ev_auto_root, ev_st, bare_st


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

    dyn_root = tmp_path / "dyn-watch"
    engine.init_brain(dyn_root, name="dyn-watch")
    dyn_st = Store(dyn_root)
    dyn_st.write("bf.yaml", f"version: {FORMAT}\nname: dyn-watch\nnotes: [concepts, wiki]\n".encode())
    dyn_stop = threading.Event()
    capsys.readouterr()
    dyn_t = threading.Thread(target=lambda: watch.serve(dyn_st, fmt="jsonl", stop_event=dyn_stop), daemon=True)
    dyn_t.start()
    try:
        # Wait for startup + initial build before probing live FS watcher.
        dl_start = time.monotonic() + 5.0
        started_out = ""
        while time.monotonic() < dl_start:
            started_out += capsys.readouterr().out
            if '"watch.started"' in started_out and dyn_st.exists(NOTES_FILE):
                break
            time.sleep(0.03)
        assert '"watch.started"' in started_out
        # Confirm watcher is active on concepts/ before creating wiki/.
        dl_c = time.monotonic() + 5.0
        dyn_st.write("concepts/ready.md", b"---\ntype: guide\nstatus: stable\n---\n# Ready\n")
        while time.monotonic() < dl_c and b"concepts/ready.md" not in dyn_st.read(NOTES_FILE):
            time.sleep(0.05)
        assert b"concepts/ready.md" in dyn_st.read(NOTES_FILE)
        dyn_st.write("wiki/fresh.md", b"# Fresh Wiki\n")
        dl_w = time.monotonic() + 5.0
        while time.monotonic() < dl_w and b"wiki/fresh.md" not in dyn_st.read(NOTES_FILE):
            time.sleep(0.05)
        assert b"wiki/fresh.md" in dyn_st.read(NOTES_FILE)
        dyn_st.write("wiki/second.md", b"# Second Wiki\n")
        dl_w2 = time.monotonic() + 5.0
        while time.monotonic() < dl_w2 and b"wiki/second.md" not in dyn_st.read(NOTES_FILE):
            time.sleep(0.05)
        assert b"wiki/second.md" in dyn_st.read(NOTES_FILE)
        dyn_st.delete("wiki/second.md")
        dl_w3 = time.monotonic() + 5.0
        while time.monotonic() < dl_w3 and b"wiki/second.md" in dyn_st.read(NOTES_FILE):
            time.sleep(0.05)
        assert b"wiki/second.md" not in dyn_st.read(NOTES_FILE)
    finally:
        dyn_stop.set()
        dyn_t.join(timeout=5.0)
        assert not dyn_t.is_alive()

    busy_root = tmp_path / "busy-watch"
    engine.init_brain(busy_root, name="busy-watch")
    busy_st = Store(busy_root)
    busy_st.write(
        "bf.yaml",
        f"version: {FORMAT}\nname: busy-watch\nloops:\n  b1:\n    when: 1m\n    run: [{sys.executable!r}, -c, 'print(1)']\n".encode(),
    )
    busy_stop = threading.Event()
    exec_attempts = [0]
    real_exec_one = loops.execute_one_loop

    def _spy_exec_one(*a: Any, **kw: Any) -> dict[str, Any]:
        exec_attempts[0] += 1
        return real_exec_one(*a, **kw)

    with monkeypatch.context() as mp_b, loop_lock(busy_st, "b1", wait=0.0):
        mp_b.setattr(watch, "_BUSY_COOLDOWN", 0.3)
        mp_b.setattr(loops, "execute_one_loop", _spy_exec_one)
        bt = threading.Thread(target=lambda: watch.serve(busy_st, fmt="jsonl", stop_event=busy_stop), daemon=True)
        bt.start()
        try:
            dl_b1 = time.monotonic() + 4.0
            while time.monotonic() < dl_b1 and exec_attempts[0] < 2:
                time.sleep(0.03)
            assert exec_attempts[0] >= 2
        finally:
            busy_stop.set()
            bt.join(timeout=5.0)
            assert not bt.is_alive()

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
        term_res = watch.serve(dyn_st, fmt="jsonl")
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

    root = tmp_path / "edge-ops"
    engine.init_brain(root, name="edge-ops")
    store = Store(root)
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
    loops.save_unit_state(store, {**state.default_unit_state("log-err"), "status": "failed", "error": ""})
    store.append_log("log-err", models.encode({"message": "loop.failed", "error": "   ", "stderr": "real stderr boom"}))
    loops.save_unit_state(store, {**state.default_unit_state("log-code"), "status": "failed", "error": ""})
    store.append_log("log-code", models.encode({"message": "loop.failed", "exit_code": 7}))
    loops.save_unit_state(store, {**state.default_unit_state("no-log"), "status": "failed", "error": ""})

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
    snap_keys = set(watch._scan_watch_snapshot(ev_st, config.load(ev_st).notes))  # noqa: SLF001
    assert not any(k.startswith((".git/", ".venv/", "memories/", "logs/", "sensors/")) for k in snap_keys)
    assert "concepts/welcome.md" in snap_keys

    race_root = tmp_path / "ev-race"
    engine.init_brain(race_root, name="ev-race")
    race_st = Store(race_root)
    race_st.write(
        "bf.yaml",
        f"version: {FORMAT}\nname: ev-race\nloops:\n"
        f"  alpha:\n    when:\n      - event: a.ev\n    run: [{sys.executable!r}, -c, 'print(\"a\")']\n"
        f"  beta:\n    when:\n      - event: b.ev\n    run: [{sys.executable!r}, -c, 'print(\"b\")']\n".encode(),
    )
    events.append_event(race_st, "b.ev", "test", {"id": "hist-b"})
    events.append_event(race_st, "a.ev", "test", {"id": "a1"})
    loops.save_unit_state(race_st, state.default_unit_state("alpha", event_seq=1))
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
    from bf import loop_exec, loop_match

    assert not loop_match.rule_matches({"kind": "x.y", "source": "other"}, config.EventMatch(kind="x.y", source="want"))

    assert loop_exec._last_error_line("   \n") == ""  # noqa: SLF001
    assert loop_exec._bf_error_summary(("echo", "x"), b"{}") == ""  # noqa: SLF001

    par_root = tmp_path / "par-due"
    engine.init_brain(par_root, name="par-due")
    par_st = Store(par_root)
    par_st.write(
        "bf.yaml",
        f"version: {FORMAT}\nname: par-due\nconcurrency: 2\nloops:\n"
        f"  ok1:\n    when: 1m\n    run: [{sys.executable!r}, -c, 'print(\"ok1\")']\n"
        f"  ok2:\n    when: 1m\n    run: [{sys.executable!r}, -c, 'print(\"ok2\")']\n"
        "  bad-script:\n    when: 1m\n    run: [routines/missing.py]\n".encode(),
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
    assert loops.execute_one_loop(par_st, config.load(par_st).loops["ok1"], trigger="manual")["status"] == "ok"
    private_dir(par_st, ".bf", "state").write("ok1.json", b"{corrupt", mode=0o600)
    assert watch.next_due_delay(par_st, config.load(par_st), datetime.now(UTC)) >= 0.5
    ev_pre = threading.Event()
    ev_pre.set()
    assert loops.run_loops(par_st, ("ok1",), stop_event=ev_pre)["ok"] is False

    wf_root = tmp_path / "wf-classify"
    engine.init_brain(wf_root, name="wf-classify")
    wf_st = Store(wf_root)
    wf_st.write(
        "bf.yaml",
        f"version: {FORMAT}\nname: wf-classify\nloops:\n  fail-l:\n    when: 1m\n    run: [routines/nope.py]\n".encode(),
    )
    stop_wf = threading.Event()

    def _fake_poll(*_args: Any, **_kw: Any) -> Any:
        wf_st.write(
            "bf.yaml",
            f"version: {FORMAT}\nname: wf-classify\nnotes: [concepts, projects, actions, wiki]\nloops:\n  fail-l:\n    when: 1m\n    run: [routines/nope.py]\n".encode(),
        )
        yield {
            "concepts/file.png",
            "schemas/concepts.json",
            "bf.yaml",
            ".bf/state/events.jsonl",
            "concepts/welcome.md",
        }
        dl_wf = time.monotonic() + 5.0
        while time.monotonic() < dl_wf and loops.load_unit_state(wf_st, "fail-l")["failures"] < 1:
            time.sleep(0.03)
        stop_wf.set()

    with monkeypatch.context() as mp_wf:
        mp_wf.setattr(watch, "_poll_changes", _fake_poll)
        mp_wf.setattr(watch, "next_due_delay", lambda *_a, **_kw: 0.05)
        wf_res = watch.serve(wf_st, fmt="jsonl", stop_event=stop_wf)
        assert wf_res["brain"] == "wf-classify"
    assert loops.load_unit_state(wf_st, "fail-l")["failures"] >= 1
    _assert_proc_edge_cases(root, monkeypatch)
    _assert_dyn_busy_and_sigterm_watch(tmp_path, monkeypatch, capsys)


def _assert_live_tty_watch_screen(store: Store, fake_stream_cls: type[Any], monkeypatch: pytest.MonkeyPatch) -> None:
    live_tty = fake_stream_cls(tty=True)
    w_stop = threading.Event()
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
        mp.setattr(status, "corpus_counts", _spy_corpus)
        mp.setattr(watch, "_LIVE_REFRESH_SECS", 0.08)
        wt = threading.Thread(target=lambda: watch.serve(store, fmt="auto", stop_event=w_stop), daemon=True)
        wt.start()
        try:
            dl = time.monotonic() + 6.0
            while time.monotonic() < dl:
                st_bad = state.load_unit_state(store, "bad-loop", default_event_seq=0)
                st_ok = state.load_unit_state(store, "ok-loop", default_event_seq=0)
                if st_bad.get("failures", 0) >= 1 and st_ok.get("runs", 0) >= 1:
                    break
                time.sleep(0.04)
            # Edit note to trigger render_dirty, then wait one tick for corpus cache hit.
            store.write("concepts/live-note.md", b"---\ntype: guide\nstatus: stable\n---\n# Live\n")
            time.sleep(0.25)
        finally:
            w_stop.set()
            wt.join(timeout=6.0)
            assert not wt.is_alive()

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
    import io

    from bf.models import InputError

    assert status.validate_watch_interval(0.5) == 0.5
    assert status.validate_watch_interval(2.0) == 2.0
    assert status.validate_watch_interval(3600.0) == 3600.0
    for bad_iv in (0.0, 0.49, 3600.1, float("nan"), float("inf"), float("-inf")):
        with pytest.raises(InputError, match=r"between 0\.5 and 3600"):
            status.validate_watch_interval(bad_iv)

    root = tmp_path / "live-brain"
    engine.init_brain(root, name="live-brain")
    store = Store(root)
    store.write(
        "bf.yaml",
        (
            f"version: {FORMAT}\nname: live-brain\n"
            "concurrency:\n  default: 2\n  llm: 1\n"
            "loops:\n"
            f"  ok-loop:\n    when: 1m\n    run: [{sys.executable!r}, -c, 'print(1)']\n"
            f"  bad-loop:\n    pool: llm\n    when: 1m\n    run: [{sys.executable!r}, -c, 'import sys; sys.stderr.write(\"boom\\n\"); sys.exit(1)']\n"
        ).encode(),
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

    class _FakeStream:
        def __init__(self, *, tty: bool, fail_pipe: bool = False) -> None:
            self._tty = tty
            self._fail_pipe = fail_pipe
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

    ro_root = tmp_path / "ro-watch"
    ro_root.mkdir()
    ro_store = Store(ro_root)
    ro_store.write("bf.yaml", f"version: {FORMAT}\nname: ro-watch\n".encode())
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

    _assert_live_tty_watch_screen(store, _FakeStream, monkeypatch)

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
    from concurrent.futures import ThreadPoolExecutor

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
    root = tmp_path / "wake-brain"
    engine.init_brain(root, name="wake-brain")
    store = Store(root)
    (root / "sensors").mkdir(exist_ok=True)
    (root / "sensors" / "ok.py").write_text("print('[]')\n", encoding="utf-8")
    store.write(
        "bf.yaml",
        (
            f"version: {FORMAT}\nname: wake-brain\nconcurrency: 1\nloops:\n"
            f"  net:\n    when: 1h\n    run: [{sys.executable!r}, sensors/ok.py]\n"
            "    ingest:\n      source: net\n"
            f"  net2:\n    when: 1h\n    run: [{sys.executable!r}, sensors/ok.py]\n"
            "    ingest:\n      source: net2\n"
        ).encode(),
    )
    # Seed two failed loops deep inside backoff (failed 10s ago with 4 consecutive failures) under concurrency=1.
    recent = (datetime.now(UTC) - timedelta(seconds=10)).isoformat().replace("+00:00", "Z")
    for loop_name in ("net", "net2"):
        loops.save_unit_state(
            store,
            {
                "name": loop_name,
                "status": "failed",
                "updated": recent,
                "last_start": recent,
                "last_end": recent,
                "last_schedule_end": recent,
                "last_success": "",
                "runs": 4,
                "failures": 4,
                "consecutive_failures": 4,
                "schedule_failures": 4,
                "event_failures": 0,
                "duration_ms": 50,
                "last_run": {},
                "error": "URLError",
            },
        )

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

    stop_ev = threading.Event()
    capsys.readouterr()
    wt = threading.Thread(target=lambda: watch.serve(store, fmt="jsonl", stop_event=stop_ev), daemon=True)
    wt.start()
    try:
        # Wait for two normal ticks and confirm both failed loops stay backed off before any wake jump.
        t_wait = time.monotonic() + 15.0
        while time.monotonic() < t_wait and ticks[0] < 2:
            time.sleep(0.02)
        assert ticks[0] >= 2
        assert loops.load_unit_state(store, "net")["status"] == "failed"
        assert loops.load_unit_state(store, "net2")["status"] == "failed"

        # Simulate laptop waking after 2 hours of suspend (wall clock jumps while monotonic does not).
        wall_offset[0] = 7200.0
        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline:
            if (
                loops.load_unit_state(store, "net")["status"] == "ok"
                and loops.load_unit_state(store, "net2")["status"] == "ok"
            ):
                break
            time.sleep(0.05)
        assert loops.load_unit_state(store, "net")["status"] == "ok"
        assert loops.load_unit_state(store, "net2")["status"] == "ok"
        # Recovered scheduled loops advance schedule watermarks so they are not immediately due again.
        net_st = loops.load_unit_state(store, "net")
        assert net_st["last_scheduled"] != ""
        assert net_st["schedule_last"].get("every:3600", "") != ""
        cfg_now = config.load(store)
        due_after, _ = loops.select_due_loops(store, cfg_now, sched_now=datetime.now(UTC))
        assert due_after == []
    finally:
        stop_ev.set()
        wt.join(timeout=15.0)
        assert not wt.is_alive()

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
    root = tmp_path / "wake-err"
    engine.init_brain(root, name="wake-err")
    store = Store(root)
    py = sys.executable
    store.write(
        "bf.yaml",
        (
            f"version: {FORMAT}\n"
            "name: wake-err\n"
            "loops:\n"
            "  bot:\n"
            "    mode: daemon\n"
            f"    run: {json.dumps([py, '-c', 'import time; time.sleep(5)'])}\n"
            "  net:\n"
            f"    run: {json.dumps([py, '-c', 'print(1)'])}\n"
            "    when: 1h\n"
        ).encode(),
    )
    stop_ev = threading.Event()
    cfg_loaded = config.load(store)
    sup = watch._WatchSupervisor(store, cfg_loaded, fmt="jsonl", stop_event=stop_ev, color=False)  # noqa: SLF001

    woken: list[str] = []
    d_stop = threading.Event()
    bot_stream = daemon.DaemonStream(store, cfg_loaded.loops["bot"], d_stop, sup.wake_event)
    monkeypatch.setattr(bot_stream, "wake_backoff", lambda: woken.append("bot"))
    sup.daemons["bot"] = ((), d_stop, bot_stream)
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


def _seed_failed_state(
    store: Store,
    name: str,
    *,
    ago_s: int,
    consec: int,
    paused: bool = False,
) -> None:
    ts = (datetime.now(UTC) - timedelta(seconds=ago_s)).isoformat().replace("+00:00", "Z")
    loops.save_unit_state(
        store,
        {
            "name": name,
            "status": "failed",
            "updated": ts,
            "last_start": ts,
            "last_end": ts,
            "last_schedule_end": ts,
            "last_success": "",
            "runs": consec,
            "failures": consec,
            "consecutive_failures": consec,
            "schedule_failures": consec,
            "event_failures": 0,
            "paused": paused,
            "paused_until": "",
            "duration_ms": 50,
            "last_run": {},
            "error": "URLError",
        },
    )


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

    root = tmp_path / "recover-brain"
    engine.init_brain(root, name="recover-brain")
    store = Store(root)
    py = sys.executable
    store.write(
        "bf.yaml",
        (
            f"version: {FORMAT}\n"
            "name: recover-brain\n"
            "concurrency: 2\n"
            "loops:\n"
            "  probe:\n"
            "    when: 1m\n"
            f"    run: {json.dumps([py, '-c', 'print(1)'])}\n"
            "  backed:\n"
            "    when: 1h\n"
            f"    run: {json.dumps([py, '-c', 'print(1)'])}\n"
            "  broken:\n"
            "    when: 1h\n"
            f"    run: {json.dumps([py, '-c', 'import sys; sys.exit(1)'])}\n"
            "  manual-fail:\n"
            f"    run: {json.dumps([py, '-c', 'print(1)'])}\n"
            "  paused-fail:\n"
            "    when: 1h\n"
            f"    run: {json.dumps([py, '-c', 'print(1)'])}\n"
        ).encode(),
    )
    # `probe` failed 120s ago (1x failure -> 60s backoff expired, immediately due);
    # `backed` and `broken` failed 10s ago (4x failures -> deep in backoff).
    _seed_failed_state(store, "probe", ago_s=120, consec=1)
    _seed_failed_state(store, "backed", ago_s=10, consec=4)
    _seed_failed_state(store, "broken", ago_s=10, consec=4)
    _seed_failed_state(store, "manual-fail", ago_s=10, consec=2)
    _seed_failed_state(store, "paused-fail", ago_s=10, consec=2, paused=True)

    monkeypatch.setattr(watch, "next_due_delay", lambda *_a, **_kw: 0.05)
    stop_ev = threading.Event()
    capsys.readouterr()
    wt = threading.Thread(target=lambda: watch.serve(store, fmt="jsonl", stop_event=stop_ev), daemon=True)
    wt.start()
    try:
        dl = time.monotonic() + 15.0
        while time.monotonic() < dl:
            if (
                loops.load_unit_state(store, "probe")["status"] == "ok"
                and loops.load_unit_state(store, "backed")["status"] == "ok"
                and loops.load_unit_state(store, "broken")["runs"] >= 5
            ):
                break
            time.sleep(0.04)
        # Allow a few extra ticks to confirm cooldown prevents storm retries on `broken`.
        time.sleep(0.25)
    finally:
        stop_ev.set()
        wt.join(timeout=10.0)
        assert not wt.is_alive()

    assert loops.load_unit_state(store, "probe")["status"] == "ok"
    assert loops.load_unit_state(store, "backed")["status"] == "ok"
    # Permanently broken loop was retried once during the sweep, not stormed.
    assert loops.load_unit_state(store, "broken")["status"] == "failed"
    assert loops.load_unit_state(store, "broken")["runs"] == 5
    # Manual-only and paused failed loops stay untouched.
    assert loops.load_unit_state(store, "manual-fail")["runs"] == 2
    assert loops.load_unit_state(store, "paused-fail")["runs"] == 2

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
    sup._run_bg((cfg_now.loops["probe"], "schedule", [], None, cfg_now.loops["probe"].schedules, 0), cfg_now.env)  # noqa: SLF001
    assert sup.recovered_loop is None


def test_watch_sigusr1_recovers_failed_loops_and_wakes_daemons(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`SIGUSR1` clears `busy_until`, wakes daemon backoffs, emits `watch.recover`, and retries failed scheduled loops."""
    if not hasattr(signal, "SIGUSR1"):
        pytest.skip("SIGUSR1 not available on this platform")

    root = tmp_path / "usr1-brain"
    engine.init_brain(root, name="usr1-brain")
    store = Store(root)
    py = sys.executable
    store.write(
        "bf.yaml",
        (
            f"version: {FORMAT}\n"
            "name: usr1-brain\n"
            "loops:\n"
            "  bot:\n"
            "    mode: daemon\n"
            f"    run: {json.dumps([py, '-c', 'import time; time.sleep(5)'])}\n"
            "  net:\n"
            "    when: 1h\n"
            f"    run: {json.dumps([py, '-c', 'print(1)'])}\n"
            "  manual-fail:\n"
            f"    run: {json.dumps([py, '-c', 'print(1)'])}\n"
        ).encode(),
    )
    _seed_failed_state(store, "net", ago_s=10, consec=4)
    _seed_failed_state(store, "manual-fail", ago_s=10, consec=2)

    # Verify `_trigger_signal_recovery()` clears `busy_until` and wakes daemon backoffs directly.
    cfg_d = config.load(store)
    sup = watch._WatchSupervisor(store, cfg_d, fmt="jsonl", stop_event=threading.Event(), color=False)  # noqa: SLF001
    sup.busy_until["net"] = time.monotonic() + 60.0
    woken_direct: list[str] = []
    d_stop = threading.Event()
    bot_d = daemon.DaemonStream(store, cfg_d.loops["bot"], d_stop, sup.wake_event)
    monkeypatch.setattr(bot_d, "wake_backoff", lambda: woken_direct.append("bot"))
    sup.daemons["bot"] = ((), d_stop, bot_d)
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
            dl = time.monotonic() + 10.0
            while time.monotonic() < dl and ticks[0] < 2:
                time.sleep(0.02)
            assert ticks[0] >= 2
            assert loops.load_unit_state(store, "net")["status"] == "failed"
            os.kill(os.getpid(), signal.SIGUSR1)
            dl_rec = time.monotonic() + 15.0
            while time.monotonic() < dl_rec and loops.load_unit_state(store, "net")["status"] != "ok":
                time.sleep(0.04)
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
    assert loops.load_unit_state(store, "net")["status"] == "ok"
    assert loops.load_unit_state(store, "manual-fail")["runs"] == 2
    assert "bot" in woken_daemons

    ev_lines = [json.loads(ln) for ln in capsys.readouterr().out.splitlines() if ln.strip()]
    sig_evs = [e for e in ev_lines if e.get("message") == "watch.recover" and e.get("reason") == "signal"]
    assert len(sig_evs) == 1
    assert sig_evs[0]["ok"] is True
