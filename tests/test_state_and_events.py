"""Tests for loop state administration, pause/resume, watermarks, delayed timers, debounce, and event regressions."""

from __future__ import annotations

import json
import os
import shutil
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from bf import config, cron, daemon, engine, events, index, loops, models, proc, records, render, state, status, watch
from bf.models import FORMAT, Error, InputError
from bf.storage import Store, loop_lock, private_dir


def _load_jsonl(store: Store, path: str) -> list[dict[str, Any]]:
    return [rec for _, rec in records.iter_jsonl(store, path)]


def test_incomplete_watermark_per_trigger_window_crashed_daemon_and_prune_lock(tmp_path: Path) -> None:
    """Verify `incomplete=True` holds watermarks, per-trigger `BF_START`, partial multi-loop failures, crashed daemon detection, and active lock pruning safety."""
    root = tmp_path / "adv-loops"
    engine.init_brain(root, name="adv-loops")
    store = Store(root)
    (root / "sensors").mkdir(exist_ok=True)
    (root / "sensors" / "inc.py").write_text(
        "import json, os\n"
        "print(json.dumps({'records': [{'id': 'i1', 'title': os.environ['BF_START']}], 'incomplete': True}))\n"
    )
    (root / "sensors" / "win.py").write_text(
        "import json, os\nprint(json.dumps([{'id': 'w1', 'title': os.environ['BF_START']}]))\n"
    )
    store.write(
        "bf.yaml",
        (
            f"version: {FORMAT}\nname: adv-loops\nloops:\n"
            "  inc:\n"
            "    when: 1h\n"
            "    ingest: upsert\n"
            "    window:\n      backfill: 1d\n"
            "  win:\n"
            "    ingest: upsert\n"
            "    window:\n      backfill: 1d\n"
            "    when:\n"
            "      - 1d\n"
            "      - cron: '0 8 * * 1'\n"
            "        backfill: 1w\n"
            "  broken-multi:\n"
            "    run: [routines/does-not-exist.py]\n"
            "  crashed-d:\n"
            "    mode: daemon\n"
            f"    run: [{sys.executable!r}, -c, 'import time; time.sleep(10)']\n"
        ).encode(),
    )

    t_mon = datetime(2026, 11, 16, 9, 0, tzinfo=UTC)  # Monday 09:00 UTC: both 1d and Monday 08:00 cron are due.
    inc_res = loops.run_loops(store, ("inc",), now=t_mon)
    assert inc_res["ok"] is True
    inc_st = state.load_unit_state(store, "inc")
    assert inc_st["last_success"] == ""
    assert inc_st["last_scheduled"] == ""
    assert inc_st["schedule_last"] == {}
    assert inc_st["last_run"]["incomplete"] is True

    due_win = loops.run_loops(store, due_only=True, now=t_mon)
    assert due_win["ok"] is True
    win_rec = _load_jsonl(store, records.memory_file("win"))[0]
    assert win_rec["title"] == "2026-11-09T09:00:00Z"  # 7d backfill wins over 1d.

    multi_res = loops.run_loops(store, ("broken-multi", "win"), now=t_mon)
    assert multi_res["ok"] is False
    by_name = {r["loop"]: r["status"] for r in multi_res["results"]}
    assert by_name == {"broken-multi": "failed", "win": "ok"}

    state.mark_unit_state(store, "crashed-d", status="running")
    locks_dir = private_dir(store, ".bf", "locks")
    locks_dir.write("loop-crashed-d.lock", b"", mode=0o600)
    st_crash = status.status_summary(store, include_loops=True, now=t_mon)
    assert any(a["name"] == "crashed-d" and a["reason"] == "crashed" for a in st_crash["attention"])
    assert st_crash["loops"]["crashed-d"]["reasons"] == ["crashed"]
    assert "crashed" not in st_crash["loops"]["crashed-d"]
    assert st_crash["loops"]["crashed-d"]["status"] == "stopped"
    with loop_lock(store, "crashed-d", wait=0.0):
        st_live = status.status_summary(store, include_loops=True, now=t_mon)
        assert not any(a["name"] == "crashed-d" for a in st_live["attention"])
        assert st_live["loops"]["crashed-d"]["status"] == "running"

    from bf.storage import is_loop_locked, try_unlink_loop_lock

    assert is_loop_locked(store, "never-existed") is False
    assert try_unlink_loop_lock(store, "loop-never-existed.lock") is False
    with loop_lock(store, "active-orphan", wait=0.0):
        pruned = state.prune_state(store)
        assert "loop-active-orphan.lock" not in pruned["pruned"]["locks"]
        assert (root / ".bf" / "locks" / "loop-active-orphan.lock").exists()
    pruned_after = state.prune_state(store)
    assert "loop-active-orphan.lock" in pruned_after["pruned"]["locks"]
    assert not (root / ".bf" / "locks" / "loop-active-orphan.lock").exists()

    with loop_lock(store, "inc", wait=0.0):
        busy_batch = loops.run_loops(store, ("inc", "win"), now=t_mon)
        assert busy_batch["ok"] is False
        assert {r["loop"]: r["status"] for r in busy_batch["results"]} == {"inc": "failed", "win": "ok"}
    with pytest.raises(Error):
        loops.run_loops(store, ("broken-multi",), dry_run=True, now=t_mon)

    with loop_lock(store, "crashed-d", wait=0.0):
        d_stop = threading.Event()
        d_ev: list[tuple[str, dict[str, Any]]] = []
        ds = daemon.DaemonStream(
            store,
            config.load(store).loops["crashed-d"],
            d_stop,
            threading.Event(),
            on_event=lambda k, p: d_ev.append((k, p)),
        )
        ds.start()
        dl_d = time.monotonic() + 3.0
        while time.monotonic() < dl_d and not any("already running" in str(p.get("error", "")) for _, p in d_ev):
            time.sleep(0.03)
        d_stop.set()
        ds.terminate()
        assert any("already running" in str(p.get("error", "")) for _, p in d_ev)

    store.write("bf.yaml", b"version: 999\nname: broken\n")
    st_bad = status.status_summary(store, now=t_mon)
    assert st_bad["ok"] is False
    assert st_bad["problems"]


def test_review_round1_regressions_incomplete_prune_pem_proxy_render(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lock P0/P1/P2 fixes from fresh-session review: incomplete backoff, active-lock prune, oversized PEM, proxies, render."""
    import io

    root = tmp_path / "r1-reg"
    engine.init_brain(root, name="r1-reg")
    st = Store(root)
    st.write(
        "bf.yaml",
        f"version: {FORMAT}\nname: r1-reg\nloops:\n  inc:\n    when: 1h\n    ingest: upsert\n    run: [{sys.executable!r}, -c, 'print(\"{{}}\")']\n".encode(),
    )
    t0 = datetime(2026, 11, 15, 10, 0, 0, tzinfo=UTC)
    loops.record_run(
        st,
        "inc",
        "r1",
        "2026-11-15T10:00:00Z",
        ended=t0,
        dur_ms=10,
        code=0,
        summary={"records": 1, "incomplete": True},
        trigger="schedule",
        schedule_keys=("every:3600",),
    )
    doc_inc = loops.load_unit_state(st, "inc")
    assert doc_inc["status"] == "ok"
    assert doc_inc["consecutive_failures"] == 0
    assert doc_inc["incomplete_runs"] == 1
    cfg = config.load(st)
    assert cron.due_schedules(cfg.loops["inc"], doc_inc, datetime(2026, 11, 15, 10, 0, 10, tzinfo=UTC)) == ()
    loops.record_run(
        st,
        "inc",
        "r2",
        "2026-11-15T10:05:00Z",
        ended=datetime(2026, 11, 15, 10, 5, 1, tzinfo=UTC),
        dur_ms=10,
        code=0,
        summary={"records": 1, "incomplete": False},
        trigger="schedule",
        schedule_keys=("every:3600",),
    )
    assert loops.load_unit_state(st, "inc")["incomplete_runs"] == 0

    (root / ".bf" / "state").mkdir(parents=True, mode=0o700, exist_ok=True)
    (root / ".bf" / "state" / "active-orph.json").write_text('{"name":"active-orph","status":"running"}\n')
    (root / ".bf" / "state" / "active-orph.json").chmod(0o600)
    (root / ".bf" / "state" / "active-orph").mkdir(mode=0o700)
    (root / ".bf" / "state" / "active-orph" / "work.txt").write_text("live")
    (root / "logs").mkdir(mode=0o700, exist_ok=True)
    (root / "logs" / "active-orph.jsonl").write_text("{}\n")
    (root / "logs" / "active-orph.jsonl").chmod(0o600)
    with loop_lock(st, "active-orph", wait=0.0):
        dry_p = state.prune_state(st, dry_run=True)
        assert dry_p["pruned"] == {"states": [], "dirs": [], "locks": [], "logs": []}
        real_p = state.prune_state(st, dry_run=False)
        assert real_p["pruned"] == {"states": [], "dirs": [], "locks": [], "logs": []}
        assert (root / ".bf" / "state" / "active-orph.json").is_file()
        assert (root / ".bf" / "state" / "active-orph" / "work.txt").is_file()
        assert (root / "logs" / "active-orph.jsonl").is_file()
    post_p = state.prune_state(st, dry_run=False)
    assert post_p["pruned"] == {
        "states": ["active-orph"],
        "dirs": ["active-orph"],
        "locks": ["loop-active-orph.lock"],
        "logs": ["active-orph"],
    }

    pem_beg = b"-----" + b"BEGIN PRIVATE KEY" + b"-----"
    pem_end = b"-----" + b"END PRIVATE KEY" + b"-----"
    pem_body_marker = "MIIE_SENSITIVE_BASE64_KEY_MATERIAL_987654321"
    for payload_bytes in (
        b"x" * 100 + pem_beg + b"a" * 70000 + b"\n" + pem_body_marker.encode() + b"\n" + pem_end + b"\nafter_ok\n",
        b"y" * 70000 + pem_beg + b"\n" + pem_body_marker.encode() + b"\n" + pem_end + b"\nafter_ok\n",
        pem_beg + b"\n" + b"z" * 70000 + pem_end + b"\nafter_ok\n",
        pem_beg + b"k" * 100 + pem_end + b"q" * 70000 + b"\nafter_ok\n",
        pem_beg + b"k" + pem_end + pem_beg + b"\n" + pem_body_marker.encode() + b"\n" + pem_end + b"\nafter_ok\n",
    ):
        logger = state.make_stderr_logger(st, "pemtest", "r-pem")
        t_dr, snap_dr = proc.drain_tail(io.BytesIO(payload_bytes), 4096, on_line=logger)
        t_dr.join(timeout=5)
        out_txt = snap_dr()
        assert pem_body_marker not in out_txt
        assert "after_ok" in out_txt
    log_txt = (root / "logs" / "pemtest.jsonl").read_text()
    assert pem_body_marker not in log_txt
    assert models.redact_truncated_prefix("short", 100) == ""
    assert models.redact_truncated_prefix("clean text " + ("z" * 40), 10) == "clean text " + ("z" * 30)
    sec_lit = "custom_secret_literal_99"
    assert "[REDACTED]" in models.redact_truncated_prefix(
        f"a {sec_lit} token={sec_lit} " + ("z" * 40), 10, secrets=(sec_lit,)
    )
    many_sec = ("token=abcdefghij " * 1000) + ("x" * 50000) + "http://alice" + ":bisected_tail_secret_99"
    red_pref = models.redact_truncated_prefix(many_sec, 8192)
    assert "bisected_tail_secret_99" not in red_pref
    assert "[REDACTED]" in red_pref
    chunked_pem = (
        b"w" * 74000 + pem_beg + b"w" * 10000 + b"\n" + pem_body_marker.encode() + b"\n" + pem_end + b"\nok_end\n"
    )
    logger2 = state.make_stderr_logger(st, "pemtest2", "r-pem2")
    t_dr2, snap_dr2 = proc.drain_tail(io.BytesIO(chunked_pem), 4096, on_line=logger2)
    t_dr2.join(timeout=5)
    assert pem_body_marker not in snap_dr2()
    assert "ok_end" in snap_dr2()

    p_tok = "p%40ssword99"
    with monkeypatch.context() as mp_px:
        mp_px.setenv("HTTP_PROXY", "alice:" + "schemeless_secret_99" + "@proxy.example.test:8080")
        mp_px.setenv("HTTPS_PROXY", "http://bob:" + p_tok + "@proxy.example.test:8080")
        mp_px.setenv("OPENSSL_CONF", str(tmp_path / "evil.cnf"))
        mp_px.setenv("SSLKEYLOGFILE", str(tmp_path / "keys.log"))
        _, _, _, px_secrets = proc.prepare_unit(st, "inc", ("echo",), "r1", "2026-11-15T10:00:00Z")
        assert "schemeless_secret_99" in px_secrets
        assert "p@ssword99" in px_secrets
        _, self_env, _, _ = proc.prepare_unit(st, "inc", ("bf", "build"), "r1", "2026-11-15T10:00:00Z")
        assert "OPENSSL_CONF" not in self_env
        assert "SSLKEYLOGFILE" not in self_env
    assert "[REDACTED]" in models.redact_secrets("https://" + ":emptypass123" + "@example.test/api")

    st_text = render.format_status_text(
        {
            "ok": False,
            "brain": "r1-reg",
            "counts": {"notes": 1, "memories": 0, "loops": 2},
            "events_seq": 0,
            "attention": [{"loop": "retrying", "reason": "failed"}, {"loop": "both", "reason": "degraded"}],
            "loops": {
                "retrying": {
                    "enabled": True,
                    "status": "running",
                    "consecutive_failures": 3,
                    "error": "upstream 503",
                    "trigger": "daemon",
                },
                "both": {
                    "enabled": True,
                    "status": "ok",
                    "reasons": ["degraded", "overdue"],
                    "trigger": "1h",
                },
            },
        },
        color=True,
    )
    assert "(3x) upstream 503" in st_text
    assert "degraded" in st_text
    stop_line = render.format_watch_line(
        "watch.loop",
        {"loop": "inc", "status": "stopped", "duration_ms": 42, "time": "2026-11-15T10:00:00Z"},
        color=False,
    )
    assert "stop   " in stop_line
    assert "fail" not in stop_line
    warn_b_line = render.format_watch_line(
        "watch.build",
        {
            "ok": True,
            "notes": 2,
            "written": 1,
            "removed": 0,
            "index_warning": "cache offline",
            "time": "2026-11-15T10:00:00Z",
        },
        color=False,
    )
    assert "index warning: cache offline" in warn_b_line


def test_always_on_pools_debounce_backoff_split_timers_pause_and_lag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "always-on"
    engine.init_brain(root, name="always-on")
    store = Store(root)
    (root / "routines").mkdir(exist_ok=True)

    (root / "routines" / "pool_probe.py").write_text(
        "import json, os, pathlib, sys, time\n"
        "tag = sys.argv[1]\n"
        "p = pathlib.Path('routines')\n"
        "(p / f'start.{tag}').write_text(str(time.monotonic()))\n"
        "if tag == 'slow-ag':\n"
        "    dl = time.monotonic() + 4.0\n"
        "    while time.monotonic() < dl and not (p / 'done.fast-dm').exists():\n"
        "        time.sleep(0.02)\n"
        "    assert (p / 'done.fast-dm').exists(), 'interactive pool was starved by agents pool'\n"
        "elif tag == 'fast-dm':\n"
        "    (p / 'done.fast-dm').write_text('1')\n"
        "print(json.dumps({'tag': tag, 'missed': os.environ.get('BF_EVENTS_MISSED', '')}))\n"
    )
    store.write(
        "bf.yaml",
        f"version: {FORMAT}\nname: always-on\n"
        "concurrency:\n  default: 2\n  agents: 1\n  interactive: 1\n"
        "loops:\n"
        f"  slow-ag:\n    pool: agents\n    when: 1h\n    run: [{sys.executable!r}, routines/pool_probe.py, slow-ag]\n"
        f"  slow-ag2:\n    pool: agents\n    when: 1h\n    run: [{sys.executable!r}, routines/pool_probe.py, slow-ag2]\n"
        f"  fast-dm:\n    pool: interactive\n    when:\n      - event: loop.message\n    run: [{sys.executable!r}, routines/pool_probe.py, fast-dm]\n".encode(),
    )
    state.reset_loops(store, ("fast-dm",))
    t0 = datetime(2026, 11, 25, 10, 0, tzinfo=UTC)
    events.append_event(store, "loop.message", "chat", {"id": "dm-1", "text": "urgent"}, now=t0)
    pool_res = loops.run_loops(store, due_only=True, now=t0)
    assert pool_res["ok"]
    assert pool_res["results"][0]["loop"] == "fast-dm"  # Events prioritize ahead of schedules.

    (root / "routines" / "mix.py").write_text(
        "import json, os, sys\n"
        "trig = os.environ['BF_TRIGGER']\n"
        "if trig == 'schedule' or '--fail' in sys.argv:\n"
        "    sys.stderr.write('transient schedule failure\\n')\n"
        "    sys.exit(1)\n"
        "evs = [json.loads(ln) for ln in sys.stdin.read().splitlines() if ln.strip()]\n"
        "print(json.dumps({'trig': trig, 'count': len(evs), 'missed': os.environ.get('BF_EVENTS_MISSED', '')}))\n"
    )
    store.write(
        "bf.yaml",
        f"version: {FORMAT}\nname: always-on\n"
        "loops:\n"
        "  mixed:\n"
        "    when:\n"
        "      - 1h\n"
        "      - event:\n          kind: loop.message\n          source: chat\n"
        "      - event:\n          kind: records.ingested\n        debounce: 20s\n"
        f"    run: [{sys.executable!r}, routines/mix.py]\n".encode(),
    )
    state.reset_loops(store, ("mixed",))
    fail_sched = loops.run_loops(store, due_only=True, now=t0)
    assert not fail_sched["ok"]
    st_mix = loops.load_unit_state(store, "mixed")
    assert st_mix["schedule_failures"] == 1
    assert (
        cron.backoff_remaining(st_mix, cron.backoff_cap(config.load(store).loops["mixed"]), t0 + timedelta(seconds=10))
        > 0
    )
    assert cron.event_backoff_remaining(st_mix, t0 + timedelta(seconds=10)) == 0.0
    events.append_event(store, "loop.message", "chat", {"id": "dm-2"}, now=t0 + timedelta(seconds=10))
    dm_res = loops.run_loops(store, due_only=True, now=t0 + timedelta(seconds=10))
    assert dm_res["ok"]
    assert dm_res["results"][0]["summary"]["trig"] == "event"
    st_after_dm = loops.load_unit_state(store, "mixed")
    assert st_after_dm["schedule_failures"] == 1
    assert st_after_dm["last_schedule_end"] == models.now_utc(t0)
    # Schedule backoff stays anchored to last_schedule_end, not the intervening event.
    assert (
        cron.backoff_remaining(
            st_after_dm, cron.backoff_cap(config.load(store).loops["mixed"]), t0 + timedelta(seconds=61)
        )
        == 0.0
    )
    fast_rule = config.EventMatch(kind="loop.fast", debounce=5)
    slow_rule = config.EventMatch(kind="loop.slow", debounce=1800)
    mixed_evs = [
        {"seq": 1, "kind": "loop.fast", "source": "s", "time": models.now_utc(t0), "data": {}},
        {"seq": 2, "kind": "loop.slow", "source": "s", "time": models.now_utc(t0 + timedelta(seconds=1)), "data": {}},
    ]
    assert loops.event_debounce_remaining(mixed_evs, (fast_rule, slow_rule), t0 + timedelta(seconds=6)) == 0.0
    assert "noisy: rate limit" in render.format_watch_line("watch.error", {"loop": "noisy", "error": "rate limit"})
    # Mark hourly schedule satisfied so debounce tests are not mixed with hourly retries.
    loops.save_unit_state(
        store,
        {
            **st_after_dm,
            "schedule_failures": 0,
            "last_schedule_end": "",
            "schedule_last": {"every:3600": models.now_utc(t0)},
        },
    )

    t_deb = t0 + timedelta(minutes=5)
    events.append_event(store, "records.ingested", "src-a", {"added": 1}, now=t_deb)
    cfg_m = config.load(store)
    due_early, _ = loops.select_due_loops(store, cfg_m, sched_now=t_deb + timedelta(seconds=5))
    assert due_early == []
    assert 10.0 <= watch.next_due_delay(store, cfg_m, t_deb + timedelta(seconds=5)) <= 16.0
    events.append_event(store, "records.ingested", "src-b", {"added": 1}, now=t_deb + timedelta(seconds=15))
    due_ext, _ = loops.select_due_loops(store, cfg_m, sched_now=t_deb + timedelta(seconds=25))
    assert due_ext == []
    deb_run = loops.run_loops(store, due_only=True, now=t_deb + timedelta(seconds=36))
    assert deb_run["ok"]
    assert deb_run["results"][0]["summary"]["count"] == 2
    t_cap = t_deb + timedelta(minutes=2)
    evs_trickle = [
        {
            "seq": i + 1,
            "kind": "records.ingested",
            "source": "s",
            "time": models.now_utc(t_cap + timedelta(seconds=i * 15)),
            "data": {},
        }
        for i in range(6)
    ]
    assert (
        loops.event_debounce_remaining(evs_trickle, cfg_m.loops["mixed"].events, t_cap + timedelta(seconds=81)) == 0.0
    )
    events.append_event(store, "records.ingested", "src-c", {"added": 1}, now=t_cap)
    events.append_event(store, "loop.message", "chat", {"id": "urgent-3"}, now=t_cap + timedelta(seconds=1))
    urg_run = loops.run_loops(store, due_only=True, now=t_cap + timedelta(seconds=2))
    assert urg_run["ok"]
    assert urg_run["results"][0]["summary"]["count"] == 2

    t_wk = t_cap + timedelta(minutes=5)
    events.schedule_event(
        store, "loop.message", "chat", {"id": "wake-1"}, deliver_at=t_wk + timedelta(seconds=30), now=t_wk
    )
    assert 25.0 <= watch.next_due_delay(store, cfg_m, t_wk) <= 31.0
    wk_run = loops.run_loops(store, due_only=True, now=t_wk + timedelta(seconds=31))
    assert wk_run["ok"]
    assert wk_run["ran"] == 1

    st_dir = private_dir(store, ".bf", "state")
    st_dir.write(
        events.EVENTS_FILE,
        (
            json.dumps(
                {
                    "seq": 500,
                    "id": "e500",
                    "time": models.now_utc(t_wk),
                    "kind": "loop.message",
                    "source": "chat",
                    "data": {"id": "gap-1"},
                }
            )
            + "\n"
        ).encode(),
        mode=0o600,
    )
    loops.save_unit_state(store, {**loops.load_unit_state(store, "mixed"), "event_seq": 100})
    st_lag = status.status_summary(store, include_loops=True, now=t_wk)
    assert st_lag["ok"] is False
    assert any(a["reason"] == "events_missed" and a["events_missed"] == 399 for a in st_lag["attention"])
    assert "lagging" in render.format_status_text(st_lag, now=t_wk)
    lag_run = loops.run_loops(store, due_only=True, now=t_wk + timedelta(minutes=1))
    assert lag_run["ok"]
    assert lag_run["results"][0]["summary"]["missed"] == "399"
    st_dir.write(
        events.EVENTS_FILE,
        (
            json.dumps(
                {
                    "seq": 900,
                    "id": "e900",
                    "time": models.now_utc(t_wk),
                    "kind": "other.unrelated",
                    "source": "other",
                    "data": {},
                }
            )
            + "\n"
        ).encode(),
        mode=0o600,
    )
    loops.save_unit_state(
        store, {**loops.load_unit_state(store, "mixed"), "event_seq": 600, "pending_events_missed": 0}
    )
    due_none, _ = loops.select_due_loops(store, cfg_m, sched_now=t_wk + timedelta(minutes=2))
    assert due_none == []
    st_ff = loops.load_unit_state(store, "mixed")
    assert st_ff["event_seq"] == 900
    assert st_ff["pending_events_missed"] == 299
    loops.save_unit_state(store, {**st_ff, "status": "failed", "consecutive_failures": 1, "error": "boom"})
    st_fl = status.status_summary(store, include_loops=True, now=t_wk + timedelta(minutes=2))
    assert st_fl["attention"][0]["events_missed"] == 299
    assert st_fl["loops"]["mixed"]["reasons"] == ["failed", "events_missed"]
    assert "missed 299 compacted" in render.format_status_text(st_fl, now=t_wk + timedelta(minutes=2))
    loops.save_unit_state(store, {**st_ff, "status": "running", "consecutive_failures": 0})
    st_cr = status.status_summary(store, include_loops=True, now=t_wk + timedelta(minutes=2))
    assert st_cr["attention"][0]["reason"] == "crashed"
    assert st_cr["attention"][0]["events_missed"] == 299
    assert st_cr["loops"]["mixed"]["reasons"] == ["crashed", "events_missed"]
    # Pausing a failing/lagging loop suppresses its attention and reasons until resumed.
    state.pause_loops(store, ("mixed",), duration_s=120, now=t_wk + timedelta(minutes=2))
    st_pm = status.status_summary(store, include_loops=True, now=t_wk + timedelta(minutes=2))
    assert st_pm["loops"]["mixed"]["status"] == "paused"
    assert "reasons" not in st_pm["loops"]["mixed"]
    assert not any(a["name"] == "mixed" for a in st_pm["attention"])
    state.resume_loops(store, ("mixed",), now=t_wk + timedelta(minutes=2))
    loops.save_unit_state(store, {**st_ff, "status": "ok", "consecutive_failures": 0, "error": ""})
    man_fail = loops.run_loops(store, ["mixed"], extra_args=["--fail"], now=t_wk + timedelta(minutes=3))
    assert man_fail["ok"] is False
    assert man_fail["results"][0]["events_missed"] == 299
    assert loops.load_unit_state(store, "mixed")["pending_events_missed"] == 299
    man_ok = loops.run_loops(store, ["mixed"], now=t_wk + timedelta(minutes=4))
    assert man_ok["ok"] is True
    assert man_ok["results"][0]["events_missed"] == 299
    assert man_ok["results"][0]["summary"]["missed"] == "299"
    assert loops.load_unit_state(store, "mixed")["pending_events_missed"] == 0
    assert not any(
        a["name"] == "mixed" for a in status.status_summary(store, now=t_wk + timedelta(minutes=4))["attention"]
    )

    (root / "routines" / "d_flag.py").write_text(
        "import pathlib, signal, time\n"
        "p = pathlib.Path('routines/d_alive')\n"
        "p.write_text('1')\n"
        "stop = False\n"
        "signal.signal(signal.SIGTERM, lambda *_: globals().update(stop=True))\n"
        "while not stop:\n"
        "    time.sleep(0.05)\n"
        "p.unlink(missing_ok=True)\n"
    )
    store.write(
        "bf.yaml",
        f"version: {FORMAT}\nname: always-on\n"
        "concurrency:\n  default: 2\n  agents: 1\n"
        "loops:\n"
        f"  d-bot:\n    mode: daemon\n    run: [{sys.executable!r}, routines/d_flag.py]\n"
        f"  c-job:\n    pool: agents\n    when: 1h\n    run: [{sys.executable!r}, -c, 'print(\"ok\")']\n".encode(),
    )
    t_p = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
    assert state.pause_loops(store, ("c-job",), duration_s=120, now=t_p)["paused"] == ["c-job"]
    assert loops.run_loops(store, due_only=True, now=t_p + timedelta(seconds=30))["ran"] == 0
    assert loops.run_loops(store, ("c-job",), now=t_p + timedelta(seconds=30))["ok"] is True
    assert state.is_paused(loops.load_unit_state(store, "c-job"), t_p + timedelta(seconds=31)) is True
    st_p = status.status_summary(store, include_loops=True, now=t_p + timedelta(seconds=31))
    assert st_p["ok"] is True
    assert st_p["paused"] == ["c-job"]
    assert st_p["loops"]["c-job"]["status"] == "paused"
    assert "paused (" in render.format_status_text(st_p, now=t_p + timedelta(seconds=31))
    assert 85.0 <= watch.next_due_delay(store, config.load(store), t_p + timedelta(seconds=31), max_wait=120.0) <= 90.0
    assert loops.run_loops(store, due_only=True, now=t_p + timedelta(seconds=125))["ran"] == 1
    assert state.resume_loops(store, ("c-job",), now=t_p + timedelta(seconds=130))["resumed"] == ["c-job"]

    from bf import watch_poll

    monkeypatch.setattr(watch_poll, "POLL_INTERVAL", 0.05)
    stop_w = threading.Event()
    capsys.readouterr()
    wt = threading.Thread(target=lambda: watch.serve(store, fmt="jsonl", stop_event=stop_w), daemon=True)
    wt.start()
    try:
        dl = time.monotonic() + 6.0
        while time.monotonic() < dl and not (root / "routines" / "d_alive").exists():
            time.sleep(0.03)
        assert (root / "routines" / "d_alive").exists()
        state.pause_loops(store, ("d-bot",))
        dl2 = time.monotonic() + 6.0
        while time.monotonic() < dl2 and (root / "routines" / "d_alive").exists():
            time.sleep(0.03)
        assert not (root / "routines" / "d_alive").exists()
        state.resume_loops(store, ("d-bot",))
        dl3 = time.monotonic() + 6.0
        while time.monotonic() < dl3 and not (root / "routines" / "d_alive").exists():
            time.sleep(0.03)
        assert (root / "routines" / "d_alive").exists()
    finally:
        stop_w.set()
        wt.join(timeout=6.0)
        assert not wt.is_alive()
    watch_evs = [json.loads(ln) for ln in capsys.readouterr().out.splitlines() if ln.strip()]
    assert any(e.get("message") == "watch.started" and e.get("pools") == {"default": 2, "agents": 1} for e in watch_evs)


def test_review_regressions_event_race_status_toctou_and_clock_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regressions for BF-001 (select_due_loops cursor race), BF-004/005 (status TOCTOU/problems), BF-008 (clock), SIGTERM 143."""
    root = tmp_path / "reg-brain"
    engine.init_brain(root, name="reg")
    store = Store(root)
    store.write(
        "bf.yaml",
        f"version: {FORMAT}\nname: reg\nloops:\n"
        f"  a-loop:\n    when:\n      - event: loop.ping\n    run: [{sys.executable!r}, -c, 'print(\"a\")']\n"
        f"  b-loop:\n    when:\n      - event: loop.other\n    run: [{sys.executable!r}, -c, 'print(\"b\")']\n".encode(),
    )
    cfg = config.load(store)
    for i in range(1, 10):
        events.append_event(store, f"loop.n{i}", "src", {"n": i})
    base_seq = events.latest_event_seq(store)
    loops.save_unit_state(store, state.default_unit_state("a-loop", event_seq=base_seq))
    # Simulate events arriving concurrently after initial event_bounds().
    ev_ping = events.append_event(store, "loop.ping", "src", {"n": 11})[0]["seq"]
    ev_other1 = events.append_event(store, "loop.other", "src", {"n": 12})[0]["seq"]
    events.append_event(store, "loop.other", "src", {"n": 13})
    loops.save_unit_state(store, state.default_unit_state("b-loop", event_seq=ev_other1))
    bounds_calls = [0]
    real_bounds = events.event_bounds

    def racing_bounds(st: Store) -> tuple[int, int]:
        bounds_calls[0] += 1
        return (1, base_seq) if bounds_calls[0] == 1 else real_bounds(st)

    monkeypatch.setattr(events, "event_bounds", racing_bounds)
    due, _ = loops.select_due_loops(store, cfg, sched_now=datetime(2026, 11, 25, 12, 0, tzinfo=UTC), dry_run=True)
    monkeypatch.undo()
    by_name = {item[0].name: item for item in due}
    assert "a-loop" in by_name
    assert [ev["seq"] for ev in by_name["a-loop"][2]] == [ev_ping]

    # Re-read state after unlocked crash probe so a healthy finish never false-alerts.
    loops.save_unit_state(
        store,
        {
            **state.default_unit_state("a-loop", event_seq=13),
            "status": "running",
            "last_start": "2026-11-25T10:00:00Z",
        },
    )

    def finish_during_check(st: Store, name: str) -> bool:
        loops.save_unit_state(
            st,
            {
                **state.default_unit_state(name, event_seq=13),
                "status": "ok",
                "last_start": "2026-11-25T10:00:00Z",
            },
        )
        return True

    with monkeypatch.context() as mp:
        mp.setattr(status, "_is_crashed_running", finish_during_check)
        st_ok = status.status_summary(store, include_loops=True)
    assert st_ok["ok"] is True
    assert st_ok["loops"]["a-loop"]["status"] == "ok"

    loops.save_unit_state(
        store,
        {
            **state.default_unit_state("a-loop", event_seq=13),
            "status": "running",
            "last_start": "2026-11-25T10:00:00Z",
        },
    )

    def corrupt_during_check(st: Store, name: str) -> bool:
        private_dir(st, ".bf", "state").write(f"{name}.json", b"{corrupt")
        return True

    with monkeypatch.context() as mp:
        mp.setattr(status, "_is_crashed_running", corrupt_during_check)
        st_cor = status.status_summary(store, include_loops=True)
    assert st_cor["ok"] is False
    assert st_cor["loops"]["a-loop"]["status"] == "failed"
    loops.save_unit_state(store, state.default_unit_state("a-loop", event_seq=13))

    (root / "concepts" / "sym.md").symlink_to(root / "bf.yaml")
    store.write("concepts/dup.md", b"---\ntype: guide\nstatus: stable\n---\n# D\n")
    store.write("concepts/dup/index.md", b"---\ntype: guide\nstatus: stable\n---\n# D2\n")
    (root / "memories" / "badmem.jsonl").symlink_to(root / "bf.yaml")
    records.ingest(store, "unreadable", b'[{"id":"1","title":"U"}]')
    store.delete(f".bf/cache/{index.INDEX_NAME}")
    unr_p = root / "memories" / "unreadable.jsonl"
    unr_p.chmod(0o000)
    try:
        with monkeypatch.context() as mp:
            mp.setattr(config, "inside_brain", lambda: (_ for _ in ()).throw(FileNotFoundError("cwd gone")))
            st_prob = status.status_summary(store)
        assert st_prob["ok"] is False
        assert st_prob["inside_brain"] is False
        assert any("sym.md" in p for p in st_prob["problems"])
        assert any("collides" in p for p in st_prob["problems"])
        assert any("badmem.jsonl" in p for p in st_prob["problems"])
        assert any("unreadable.jsonl" in p for p in st_prob["problems"])
        with pytest.raises((Error, OSError)):
            status.corpus_counts(store, config.load(store))
    finally:
        unr_p.chmod(0o644)
        (root / "concepts" / "sym.md").unlink()
        (root / "memories" / "badmem.jsonl").unlink()

    sym_mem_root = tmp_path / "sym-mem-brain"
    engine.init_brain(sym_mem_root, name="symmem")
    notes_p = sym_mem_root / "memories" / "_notes.jsonl"
    notes_p.chmod(0o000)
    try:
        st_unr = status.status_summary(Store(sym_mem_root), check_inside=False)
        assert st_unr["ok"] is True or st_unr["inside_brain"] is False
    finally:
        notes_p.chmod(0o644)
    shutil.rmtree(sym_mem_root / "memories")
    (sym_mem_root / "memories").symlink_to(tmp_path)
    st_sym_mem = status.status_summary(Store(sym_mem_root))
    assert st_sym_mem["ok"] is False
    assert any("memories" in p and "symlinks" in p for p in st_sym_mem["problems"])
    with pytest.raises(Error, match="symlinks"):
        status.corpus_counts(Store(sym_mem_root), config.load(Store(sym_mem_root)))

    # Backward clock step must not extend backoff or debounce past cap.
    t_last = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
    t_past = t_last - timedelta(hours=2)
    doc_b = {
        "name": "a-loop",
        "consecutive_failures": 1,
        "event_failures": 1,
        "last_end": "2026-11-25T12:00:00Z",
    }
    assert cron.backoff_remaining(doc_b, 3600, t_past) <= 60.0
    assert cron.event_backoff_remaining(doc_b, t_past) <= 10.0
    ev_rule = config.EventMatch(kind="loop.ping", debounce=15)
    assert loops.event_debounce_remaining([], (ev_rule,), t_past) == 0.0
    assert (
        loops.event_debounce_remaining([{"kind": "loop.other", "time": "2026-11-25T12:00:00Z"}], (ev_rule,), t_past)
        == 0.0
    )
    assert (
        loops.event_debounce_remaining([{"kind": "loop.ping", "time": "2026-11-25T12:00:00Z"}], (ev_rule,), t_past)
        <= 15.0
    )

    slow_loop = config.LoopSpec(
        "slow-term",
        run=(sys.executable, "-c", "import time; time.sleep(30)"),
    )
    store.write(
        "bf.yaml",
        f"version: {FORMAT}\nname: reg\nloops:\n  slow-term:\n    run: [{sys.executable!r}, -c, 'import time; time.sleep(30)']\n".encode(),
    )
    stop_e, term_e = threading.Event(), threading.Event()

    def trigger_term() -> None:
        time.sleep(0.25)
        term_e.set()
        stop_e.set()

    tt = threading.Thread(target=trigger_term, daemon=True)
    tt.start()
    res_t = loops.execute_one_loop(store, slow_loop, trigger="manual", stop_event=stop_e, term_event=term_e)
    tt.join(timeout=2.0)
    assert res_t["exit_code"] == 143

    # Transient LOCK_SH probe must not cause spurious BusyError.
    import fcntl

    quick_loop = config.LoopSpec("quick-ok", run=(sys.executable, "-c", "pass"))
    store.write(
        "bf.yaml",
        f"version: {FORMAT}\nname: reg\nloops:\n  quick-ok:\n    run: [{sys.executable!r}, -c, 'pass']\n".encode(),
    )
    locks_p = private_dir(store, ".bf", "locks")
    locks_p.write("loop-quick-ok.lock", b"", mode=0o600)
    probe_fd = os.open(store.root / ".bf" / "locks" / "loop-quick-ok.lock", os.O_RDONLY)
    fcntl.flock(probe_fd, fcntl.LOCK_SH | fcntl.LOCK_NB)

    def _drop_probe() -> None:
        time.sleep(0.015)
        os.close(probe_fd)

    pt = threading.Thread(target=_drop_probe, daemon=True)
    pt.start()
    try:
        ok_res = loops.execute_one_loop(store, quick_loop, trigger="manual")
    finally:
        pt.join(timeout=1.0)
    assert ok_res["status"] == "ok"

    store.write(
        "bf.yaml",
        f"version: {FORMAT}\nname: reg\nloops:\n  quick-ok:\n    when: 1h\n    run: [{sys.executable!r}, -c, 'pass']\n".encode(),
    )
    t_snap = datetime(2026, 11, 25, 13, 0, tzinfo=UTC)
    state.mark_unit_state(store, "quick-ok", paused=True, paused_until="2026-11-25T13:00:45Z")
    cfg_snap = config.load(store)
    _, _, snap = loops.select_due_with_snapshot(store, cfg_snap, sched_now=t_snap)
    assert "quick-ok" in snap.states
    expected_delay = watch.next_due_delay(store, cfg_snap, t_snap, max_wait=120.0)
    assert 44.0 <= expected_delay <= 46.0
    with monkeypatch.context() as mp_snap:
        mp_snap.setattr(state, "load_unit_state", lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("disk read")))
        assert watch.next_due_delay(store, cfg_snap, t_snap, max_wait=120.0, snapshot=snap) == expected_delay


def test_show_loop_state_read_only_normalization_and_failures(tmp_path: Path) -> None:
    """`show_loop_state` reads `.bf/state/<loop>.json` strictly read-only in O(1), normalizes sparse/paused state, and fails closed."""
    root = tmp_path / "state-show-brain"
    root.mkdir()
    (root / "bf.yaml").write_text(
        f"version: {FORMAT}\n"
        "name: state-show-brain\n"
        "loops:\n"
        "  worker:\n"
        f'    run: [{sys.executable!r}, -c, \'import json; print(json.dumps({{"cursor": "c1"}}))\']\n'
        "  disabled-loop:\n"
        "    enabled: false\n"
        f"    run: [{sys.executable!r}, -c, 'pass']\n"
        "  stream-daemon:\n"
        "    mode: daemon\n"
        f"    run: [{sys.executable!r}, -c, 'pass']\n"
    )
    store = Store(root)

    for lp_name in ("worker", "disabled-loop", "stream-daemon"):
        res = state.show_loop_state(store, lp_name)
        assert res["ok"] is True
        assert res["brain"] == "state-show-brain"
        assert res["loop"] == lp_name
        assert res["exists"] is False
        st = res["state"]
        assert st["name"] == lp_name
        assert st["status"] == "idle"
        assert st["updated"] == ""
        assert st["event_seq"] == 0
        assert st["paused"] is False
        assert st["paused_until"] == ""
        assert st["last_run"] == {}
        assert st["schedule_last"] == {}
        assert set(st) == set(state.default_unit_state(lp_name))
    assert not (root / ".bf").exists()

    for bad_name in ("", "../bf", "BAD_NAME", "foo*", "missing-loop"):
        with pytest.raises(InputError):
            state.show_loop_state(store, bad_name)

    t1 = datetime(2026, 11, 28, 8, 0, tzinfo=UTC)
    run_res = loops.run_loops(store, ["worker"], now=t1)
    assert run_res["ok"] is True
    after_ok = state.show_loop_state(store, "worker", now=t1)
    assert after_ok["exists"] is True
    assert after_ok["state"]["status"] == "ok"
    assert after_ok["state"]["last_success"] == "2026-11-28T08:00:00Z"
    assert after_ok["state"]["last_end"] == "2026-11-28T08:00:00Z"
    assert after_ok["state"]["last_run"] == {"cursor": "c1"}
    assert after_ok["state"]["runs"] == 1

    state.mark_unit_state(store, "worker", status="running", last_start="2026-11-28T09:00:00Z")
    mid_run = state.show_loop_state(store, "worker", now=datetime(2026, 11, 28, 9, 0, tzinfo=UTC))
    assert mid_run["exists"] is True
    assert mid_run["state"]["status"] == "running"
    assert mid_run["state"]["last_start"] == "2026-11-28T09:00:00Z"
    assert mid_run["state"]["last_success"] == "2026-11-28T08:00:00Z"
    assert mid_run["state"]["last_end"] == "2026-11-28T08:00:00Z"
    assert mid_run["state"]["last_run"] == {"cursor": "c1"}

    state.pause_loops(store, ["worker"], duration_s=3600, now=t1)
    paused_active = state.show_loop_state(store, "worker", now=t1 + timedelta(minutes=10))
    assert paused_active["state"]["paused"] is True
    assert paused_active["state"]["paused_until"] == "2026-11-28T09:00:00Z"

    paused_expired = state.show_loop_state(store, "worker", now=t1 + timedelta(hours=2))
    assert paused_expired["state"]["paused"] is False
    assert paused_expired["state"]["paused_until"] == ""

    state.pause_loops(store, ["worker"], now=t1)
    paused_indef = state.show_loop_state(store, "worker", now=t1 + timedelta(days=30))
    assert paused_indef["state"]["paused"] is True
    assert paused_indef["state"]["paused_until"] == ""

    st_file = root / ".bf" / "state" / "worker.json"
    st_file.write_text(
        json.dumps(
            {
                "name": "wrong-name",
                "status": "",
                "runs": "not-an-int",
                "failures": True,
                "consecutive_failures": 3,
                "paused": "false",
                "paused_until": "2099-01-01T00:00:00Z",
                "last_run": ["bad"],
                "schedule_last": "nope",
            }
        )
        + "\n"
    )
    st_file.chmod(0o600)
    norm = state.show_loop_state(store, "worker", now=t1)
    assert norm["exists"] is True
    assert norm["state"]["name"] == "worker"
    assert norm["state"]["status"] == "idle"
    assert norm["state"]["updated"] == ""
    assert norm["state"]["runs"] == 0
    assert norm["state"]["failures"] == 0
    assert norm["state"]["consecutive_failures"] == 3
    assert norm["state"]["paused"] is False
    assert norm["state"]["paused_until"] == ""
    assert norm["state"]["last_run"] == {}
    assert norm["state"]["schedule_last"] == {}

    for payload in ("{bad json", "[]\n", "null\n", "123\n", '{"x":"' + ("a" * (1 << 20)) + '"}\n'):
        st_file.write_text(payload)
        st_file.chmod(0o600)
        with pytest.raises(Error):
            state.show_loop_state(store, "worker")

    st_file.write_text('{"name":"worker","status":"ok"}\n')
    st_file.chmod(0o644)
    try:
        with pytest.raises(Error):
            state.show_loop_state(store, "worker")
    finally:
        st_file.chmod(0o600)

    st_dir = root / ".bf" / "state"
    st_dir.chmod(0o755)
    try:
        with pytest.raises(Error):
            state.show_loop_state(store, "worker")
    finally:
        st_dir.chmod(0o700)

    real_target = tmp_path / "outside.json"
    real_target.write_text('{"name":"worker","status":"ok"}\n')
    real_target.chmod(0o600)
    st_file.unlink()
    st_file.symlink_to(real_target)
    with pytest.raises(Error):
        state.show_loop_state(store, "worker")
