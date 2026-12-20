"""Tests for v22 loop execution, schedules, concurrency, env_from least privilege, backoff, and dry-run."""

from __future__ import annotations

import json
import shutil
import sys
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from tests.conftest import load_jsonl as _load_jsonl
from tests.conftest import make_brain, wait_until

from bf import (
    cli,
    config,
    cron,
    daemon,
    engine,
    events,
    loops,
    models,
    proc,
    render,
    state,
    status,
    watch,
)
from bf.models import FORMAT, NOTES_FILE, Error, InputError
from bf.storage import Store, memory_file, private_dir


def test_loops_schedules_events_where_convention_daemons_emit_and_timeout(tmp_path: Path) -> None:
    root = tmp_path / "orch-brain"
    engine.init_brain(root, name="orch")
    store = Store(root)
    for sub in ("sensors", "services", "routines", "prompts"):
        (root / sub).mkdir(exist_ok=True)

    (root / "sensors" / "feed.py").write_text(
        "import json, os\nprint(json.dumps([{'id': 'f1', 'title': 'Feed item', 'text': os.environ['BF_START']}]))\n"
    )
    (root / "sensors" / "conv-sensor.py").write_text(
        "import json\nprint(json.dumps([{'id': 'c1', 'title': 'Convention item'}]))\n"
    )
    (root / "services" / "mock_chat.py").write_text(
        "import json, time\n"
        "print(json.dumps({'id': 'in-live', 'text': 'ping from chat', 'direct': True}), flush=True)\n"
        "time.sleep(0.2)\n"
    )
    (root / "routines" / "fake_harness.py").write_text(
        "import json, os, pathlib, sys\n"
        "raw = sys.stdin.read()\n"
        "evs = [json.loads(ln) for ln in raw.splitlines() if ln.strip()]\n"
        "prompt_path = sys.argv[1]\n"
        "assert os.environ['BF_STATE'].endswith(os.environ['BF_LOOP'])\n"
        "assert pathlib.Path(prompt_path).read_text().startswith('# ')\n"
        "out = {'trigger': os.environ['BF_TRIGGER'], 'events': len(evs), 'prompt': pathlib.Path(prompt_path).name}\n"
        "open('services/sent.jsonl', 'a').write(json.dumps(out) + '\\n')\n"
        "print(json.dumps(out))\n"
    )
    (root / "routines" / "emit_events.py").write_text(
        "import json\n"
        "print(json.dumps({'kind': 'task.delegate', 'id': 'd1', 'target': 'worker'}))\n"
        "print(json.dumps({'id': 'd2', 'note': 'default-kind'}))\n"
    )
    (root / "routines" / "slow.py").write_text("import time\ntime.sleep(30)\n")
    (root / "prompts" / "digest.md").write_text("# Digest prompt\nSummarize recent updates.\n")
    (root / "prompts" / "reply.md").write_text("# Reactive prompt\nAnswer direct chat messages.\n")

    store.write(
        "bf.yaml",
        f"version: {FORMAT}\n"
        "name: orch\n"
        "description: Orchestration test brain.\n"
        "timezone: UTC\n"
        "loops:\n"
        "  feed:\n"
        "    description: Ingest sample feed.\n"
        "    when: 1h\n"
        "    ingest: upsert\n"
        "    window:\n      backfill: 1d\n      overlap: 10m\n"
        "  conv-sensor:\n"
        "    description: Convention sensor with explicit ingest.\n"
        "    ingest: upsert\n"
        "  no-script:\n"
        "    enabled: false\n"
        "  rebuild:\n"
        "    when:\n      event:\n        kind: records.ingested\n        source: feed\n"
        "    run: [bf, build]\n"
        "  brief:\n"
        "    when:\n      - 1d\n      - '0 8 * * 0'\n"
        f"    run: [{sys.executable!r}, routines/fake_harness.py, prompts/digest.md]\n"
        "  assistant:\n"
        "    when:\n      - event:\n          kind: loop.message\n          source: chat\n          where:\n            data.direct: true\n"
        f"    run: [{sys.executable!r}, routines/fake_harness.py, prompts/reply.md]\n"
        "  ev-emitter:\n"
        f"    run: [{sys.executable!r}, routines/emit_events.py]\n"
        "    emit: loop.event\n"
        "  delegated:\n"
        "    when:\n      - event:\n          kind: task.delegate\n          source: ev-emitter\n"
        f"    run: [{sys.executable!r}, -c, 'print(\"delegated-ok\")']\n"
        "  slow:\n"
        f"    run: [{sys.executable!r}, routines/slow.py]\n"
        "    timeout: 1s\n"
        "  chat:\n"
        "    mode: daemon\n"
        f"    run: [{sys.executable!r}, services/mock_chat.py]\n"
        "    emit: loop.message\n".encode(),
    )

    # Sunday 09:00 UTC: both feed (1h) and brief (1d + Sunday 08:00 cron) are due.
    t0 = datetime(2026, 11, 15, 9, 0, tzinfo=UTC)
    dry = loops.run_loops(store, ("feed",), dry_run=True, now=t0)
    assert dry["results"][0]["status"] == "dry_run"

    conv_res = loops.run_loops(store, ("conv-sensor",), now=t0)
    assert conv_res["ok"]
    assert _load_jsonl(store, memory_file("conv-sensor"))[0]["id"] == "c1"
    glob_dry = loops.run_loops(store, ("conv-*",), dry_run=True, now=t0)
    assert [r["loop"] for r in glob_dry["results"]] == ["conv-sensor"]
    all_dry = loops.run_loops(store, all_loops=True, dry_run=True, now=t0)
    assert "feed" in [r["loop"] for r in all_dry["results"]]
    assert "chat" not in [r["loop"] for r in all_dry["results"]]
    assert "no-script" not in [r["loop"] for r in all_dry["results"]]
    with pytest.raises(InputError, match="matched no matching loops"):
        loops.run_loops(store, ("zzz-*",), now=t0)
    with pytest.raises(InputError, match="is disabled"):
        loops.run_loops(store, ("no-script",), now=t0)

    with pytest.raises(InputError, match="specify loop names"):
        loops.run_loops(store, dry_run=True, now=t0)
    with pytest.raises(InputError, match="mutually exclusive"):
        loops.run_loops(store, ("feed",), due_only=True, now=t0)
    with pytest.raises(InputError, match="mutually exclusive"):
        loops.run_loops(store, due_only=True, all_loops=True, now=t0)
    with pytest.raises(InputError, match="is a daemon; run it with bf watch"):
        loops.run_loops(store, ("chat",), now=t0)
    with pytest.raises(InputError, match="require a single loop"):
        loops.run_loops(store, due_only=True, extra_args=("--x",), now=t0)
    with pytest.raises(InputError, match="require a single loop"):
        loops.run_loops(store, ("feed", "brief"), extra_args=("--x",), now=t0)

    # Anchor event cursors at current seq before events arrive; --due must not auto-build dirty notes.
    store.write("concepts/dirty-due.md", b"---\ntype: guide\nstatus: draft\n---\n\n# Dirty Before Due\n")
    state.reset_loops(store, ("rebuild", "assistant", "delegated"))
    due1 = loops.run_loops(store, due_only=True, now=t0)
    assert due1["ok"], due1
    assert [r["loop"] for r in due1["results"]] == ["feed", "brief"]
    assert "concepts/dirty-due.md" not in store.read(NOTES_FILE).decode()
    assert set(state.load_unit_state(store, "brief")["schedule_last"]) == {"every:86400", "cron:0 8 * * 0"}
    feed_saved = _load_jsonl(store, memory_file("feed"))[0]
    assert feed_saved["id"] == "f1"
    assert feed_saved["text"] == "2026-11-14T09:00:00Z"

    t_ov = t0 + timedelta(minutes=2)
    assert loops.run_loops(store, ("feed",), now=t_ov)["ok"]
    feed_ov = _load_jsonl(store, memory_file("feed"))[0]
    assert feed_ov["text"] == "2026-11-15T08:50:00Z"

    t1 = t0 + timedelta(minutes=5)
    due2 = loops.run_loops(store, due_only=True, now=t1)
    assert due2["ok"], due2
    assert [r["loop"] for r in due2["results"]] == ["rebuild"]
    assert "concepts/dirty-due.md" in store.read(NOTES_FILE).decode()

    due3 = loops.run_loops(store, due_only=True, now=t1 + timedelta(minutes=5))
    assert due3["results"] == []

    ev_res = loops.run_loops(store, ("ev-emitter",), now=t1)
    assert ev_res["ok"]
    assert ev_res["results"][0]["summary"] == {"emitted": 2}
    assert (root / ".bf" / "state" / events.EVENTS_FILE).is_file()
    assert not (root / "logs" / "events.jsonl").exists()
    del_res = loops.run_loops(store, due_only=True, now=t1 + timedelta(minutes=6))
    assert [r["loop"] for r in del_res["results"]] == ["delegated"]
    assert del_res["ok"]

    seq_before = events.latest_event_seq(store)
    with pytest.raises(Error, match="must be a JSON object"):
        events.emit_output_events(store, "ev-emitter", "loop.event", b'{"kind":"ok.ev","id":"p0"}\n[1,2]\n')
    assert events.latest_event_seq(store) == seq_before
    with pytest.raises(Error, match="event kind must be a string"):
        events.emit_output_events(store, "ev-emitter", "loop.event", b'{"kind":123}\n')
    assert events.latest_event_seq(store) == seq_before
    with pytest.raises(Error, match="exceeds"):
        events.emit_output_events(store, "ev-emitter", "loop.event", b"x" * (events.MAX_EMIT_BATCH + 1))

    events.append_event(
        store, "loop.message", "chat", {"id": "ev-msg-ignored", "text": "noise", "direct": False}, now=t1
    )
    events.append_event(
        store,
        "loop.message",
        "chat",
        {"id": "ev-msg-9", "conversation": "space-9/threads/t-1", "text": "hi assistant", "direct": True},
        now=t1,
    )
    tick_out = loops.run_loops(store, due_only=True, now=t1 + timedelta(minutes=7))
    assert tick_out["ran"] == 1
    assert tick_out["ok"]
    sent_after_lines = [json.loads(ln) for ln in (root / "services" / "sent.jsonl").read_text().splitlines()]
    assert any(m == {"trigger": "event", "events": 1, "prompt": "reply.md"} for m in sent_after_lines)
    assert any(m == {"trigger": "schedule", "events": 0, "prompt": "digest.md"} for m in sent_after_lines)

    cfg = config.load(store)
    stop_ev, wake_ev = threading.Event(), threading.Event()
    stream = daemon.DaemonStream(store, cfg.loops["chat"], stop_ev, wake_ev)
    stream.start()
    assert wake_ev.wait(timeout=5.0)
    stop_ev.set()
    stream.terminate()
    ev_items, _ = events.read_events(store)
    assert any(
        ev["kind"] == "loop.message" and ev["source"] == "chat" and ev["data"].get("text") == "ping from chat"
        for ev in ev_items
    )

    slow_res = loops.run_loops(store, ("slow",), now=t1)
    assert not slow_res["ok"]
    assert slow_res["results"][0]["exit_code"] == 124
    assert "timed out" in slow_res["results"][0]["error"]
    st_sum = status.status_summary(store, now=t1)
    assert not st_sum["ok"]
    assert st_sum["description"] == "Orchestration test brain."
    assert set(st_sum["counts"]) == {"notes", "memories", "sources", "loops"}
    assert st_sum["counts"]["notes"] >= 2
    st_all = status.status_summary(store, include_loops=True, now=t1)
    assert st_sum["counts"]["loops"] == len(st_all["loops"])
    assert st_all["loops"]["feed"]["description"] == "Ingest sample feed."
    assert st_all["loops"]["feed"]["ingest_mode"] == "upsert"
    assert "loops" not in st_sum

    rendered = render.format_status_text(st_all, now=t1)
    assert "orch" in rendered
    assert "daemon (loop.message)" in rendered
    assert "2 schedules" in rendered
    assert "1 disabled" in rendered

    rel_exec = root / "routines" / "exec_rel.py"
    rel_exec.write_text(f"#!{sys.executable}\nimport json\nprint(json.dumps([{{'id': 'r1', 'title': 'Report'}}]))\n")
    rel_exec.chmod(0o755)
    (root / "sensors" / "bad_json.py").write_text("print('{not valid json')\n")
    store.write(
        "bf.yaml",
        f"version: {FORMAT}\nname: orch\nloops:\n"
        "  rev:\n    run: [bf, review]\n"
        "  chk:\n    run: [bf, check]\n"
        "  rel-script:\n    run: [routines/exec_rel.py]\n    ingest: snapshot\n"
        f"  bad-ing:\n    run: [{sys.executable!r}, sensors/bad_json.py]\n    ingest: upsert\n"
        f"  exit-fail:\n    run: [{sys.executable!r}, -c, 'import sys; sys.exit(2)']\n".encode(),
    )
    rev_chk = loops.run_loops(store, ("rev", "chk", "rel-script"), now=t1)
    assert rev_chk["ok"]
    assert loops.run_loops(store, ("rel-script",), now=t1)["ok"]
    assert _load_jsonl(store, memory_file("rel-script"))[0]["id"] == "r1"
    bad_ing = loops.run_loops(store, ("bad-ing",), now=t1)
    assert not bad_ing["ok"]
    pf_res = loops.run_loops(store, ("exit-fail",), now=t1)
    assert not pf_res["ok"]
    assert "exit code 2" in pf_res["results"][0]["error"]
    st_fail = status.status_summary(store, now=t1)
    assert not st_fail["ok"]
    assert {
        "name": "exit-fail",
        "mode": "cycle",
        "reason": "failed",
        "status": "failed",
        "consecutive_failures": 1,
        "first_failed_at": models.now_utc(t1),
        "error": "exit code 2",
    } in st_fail["attention"]

    for bad_call in (
        lambda: proc.exec_argv((), cwd=root, env={}, timeout=5),
        lambda: loops.run_loops(store, ("missing-loop",)),
    ):
        with pytest.raises((Error, InputError)):
            bad_call()


def test_concurrency_per_loop_locks_dead_letter_and_where_predicates(tmp_path: Path) -> None:
    root = tmp_path / "conc"
    engine.init_brain(root, name="conc")
    store = Store(root)
    (root / "routines").mkdir(exist_ok=True)
    (root / "routines" / "barrier.py").write_text(
        "import json, pathlib, sys, time\n"
        "p = pathlib.Path('routines')\n"
        "(p / f'up.{sys.argv[1]}').write_text('1')\n"
        "dl = time.monotonic() + 5.0\n"
        "while time.monotonic() < dl and len(list(p.glob('up.*'))) < 3:\n"
        "    time.sleep(0.01)\n"
        "assert len(list(p.glob('up.*'))) == 3, 'loops did not overlap concurrently'\n"
        "print(json.dumps({'ok': True}))\n"
    )
    store.write(
        "bf.yaml",
        f"version: {FORMAT}\nname: conc\nconcurrency: 3\nloops:\n"
        f"  a:\n    when: 1h\n    run: [{sys.executable!r}, routines/barrier.py, a]\n"
        f"  b:\n    when: 1h\n    run: [{sys.executable!r}, routines/barrier.py, b]\n"
        f"  c:\n    when: 1h\n    run: [{sys.executable!r}, routines/barrier.py, c]\n".encode(),
    )
    res = loops.run_loops(store, due_only=True)
    assert res["ok"]
    assert [r["loop"] for r in res["results"]] == ["a", "b", "c"]

    ev_sample = {"kind": "x", "source": "s", "data": {"flag": True, "n": 1, "role": "admin-eu", "nested": {"k": "v"}}}
    assert loops.match_event_where(ev_sample, {"data.flag": True, "data.n": 1}) is True
    assert loops.match_event_where(ev_sample, {"data.flag": 1}) is False  # Strict bool != int.
    assert loops.match_event_where(ev_sample, {"data.n": True}) is False
    assert loops.match_event_where(ev_sample, {"data.role": {"prefix": "admin-"}}) is True
    assert loops.match_event_where(ev_sample, {"data.role": {"prefix": "user-"}}) is False
    assert loops.match_event_where(ev_sample, {"data.n": {"in": [0, 1, 2]}}) is True
    assert loops.match_event_where(ev_sample, {"data.n": {"in": [True, 2]}}) is False
    assert loops.match_event_where(ev_sample, {"data.nested.k": {"exists": True}}) is True
    assert loops.match_event_where(ev_sample, {"data.missing": {"exists": False}}) is True
    assert loops.match_event_where(ev_sample, {"data.missing": {"exists": True}}) is False

    (root / "routines" / "hold.py").write_text(
        "import pathlib, time\npathlib.Path('routines/hold.up').write_text('1')\ntime.sleep(30)\n"
    )
    store.write(
        "bf.yaml",
        f"version: {FORMAT}\nname: conc\nloops:\n"
        f"  hold:\n    when: 1s\n    run: [{sys.executable!r}, routines/hold.py]\n".encode(),
    )
    stop_hold = threading.Event()
    t_hold = threading.Thread(target=lambda: loops.run_loops(store, ("hold",), stop_event=stop_hold), daemon=True)
    t_hold.start()
    try:
        assert wait_until(lambda: (root / "routines" / "hold.up").exists(), timeout=5.0)
        with pytest.raises(models.BusyError, match="already running"):
            loops.run_loops(store, ("hold",))
        due_busy = loops.run_loops(store, due_only=True)
        assert due_busy["ok"] is True
        assert due_busy["results"][0]["status"] == "busy"
    finally:
        stop_hold.set()
        t_hold.join(timeout=5.0)

    store.write(
        "bf.yaml",
        f"version: {FORMAT}\nname: conc\nloops:\n"
        f"  poison:\n    when:\n      event: bad.ev\n    run: [{sys.executable!r}, -c, 'import sys; sys.exit(1)']\n".encode(),
    )
    state.reset_loops(store, ("poison",))
    ev_bad, _ = events.append_event(store, "bad.ev", "test", {"id": "p1"})
    t_base = datetime(2026, 11, 16, 10, 0, tzinfo=UTC)
    for attempt in range(1, 4):
        tick_t = t_base + timedelta(minutes=attempt * 30)
        r = loops.run_loops(store, due_only=True, now=tick_t)
        assert r["ran"] == 1
        assert not r["ok"]
        st_p = state.load_unit_state(store, "poison")
        if attempt < 3:
            assert st_p["event_seq"] < ev_bad["seq"]
            assert st_p["event_failures"] == attempt
        else:
            assert st_p["event_seq"] >= ev_bad["seq"]
            assert st_p["event_failures"] == 0
            assert "dead_letter_seq" in store.read("logs/poison.jsonl").decode()
    assert loops.run_loops(store, due_only=True, now=t_base + timedelta(hours=5))["ran"] == 0

    now_d = datetime(2026, 11, 16, 7, 59, 40, tzinfo=UTC)
    cron_cfg = config.Config(
        name="conc",
        loops={
            "c": config.LoopSpec(
                name="c", run=("echo",), schedules=(config.ScheduleSpec("cron:0 8 * * *", cron="0 8 * * *"),)
            ),
            "e": config.LoopSpec(name="e", run=("echo",), schedules=(config.ScheduleSpec("every:30", every=30),)),
            "f": config.LoopSpec(name="f", run=("echo",), schedules=(config.ScheduleSpec("every:300", every=300),)),
        },
    )
    state.save_unit_state(
        store, {**state.load_unit_state(store, "c"), "schedule_last": {"cron:0 8 * * *": "2026-11-15T08:00:00Z"}}
    )
    state.save_unit_state(
        store, {**state.load_unit_state(store, "e"), "schedule_last": {"every:30": "2026-11-16T07:59:25Z"}}
    )
    state.save_unit_state(
        store,
        {
            **state.load_unit_state(store, "f"),
            "status": "failed",
            "consecutive_failures": 1,
            "schedule_failures": 1,
            "last_end": "2026-11-16T07:59:30Z",
        },
    )
    assert 10.0 <= loops.next_due_delay(store, cron_cfg, now_d) <= 20.0
    assert loops.next_due_delay(store, cron_cfg, datetime(2026, 11, 16, 8, 0, 5, tzinfo=UTC)) == 0.5


def test_env_from_least_privilege_secret_redaction_and_backoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "resilient"
    engine.init_brain(root, name="resilient")
    store = Store(root)
    for sub in ("routines", "services"):
        (root / sub).mkdir(exist_ok=True)
    (root / "routines" / "env_probe.py").write_text(
        "import json, os, sys\n"
        "sys.stderr.write('Skipped feed x\\n')\n"
        "keys = ('GWS_DIR', 'BASE_ONLY', 'GH_TOKEN', 'LOCAL_SECRET', 'UNLISTED_DOTENV', 'UNALLOW_HOST', 'BLANKED', 'XDG_RUNTIME_DIR', 'BF_BRAIN')\n"
        "val = '|'.join(os.environ.get(k, '') for k in keys)\n"
        "print(json.dumps([{'id': 'w1', 'title': val}]))\n"
    )
    (root / "routines" / "fail_fast.py").write_text("import sys\nsys.stderr.write('transient err\\n')\nsys.exit(1)\n")
    (root / "services" / "dup_stream.py").write_text(
        "import json\n"
        "for _ in range(2):\n"
        "    print(json.dumps({'id': 'm-dup', 'text': 'hello', 'direct': True}), flush=True)\n"
    )
    store.write(
        ".env",
        b"LOCAL_SECRET=dotenv_secret_val\nUNLISTED_DOTENV=must_never_leak\nGH_TOKEN=gh_from_dotenv\n",
        mode=0o600,
    )
    store.write(
        "bf.yaml",
        f"version: {FORMAT}\nname: resilient\n"
        "env:\n  GWS_DIR: /base/gws\n  BASE_ONLY: /base/only\n  BLANKED: remove-me\n  GH_TOKEN: yaml-default\n"
        "loops:\n"
        f"  warn-ok:\n    when: 1h\n    run: [{sys.executable!r}, routines/env_probe.py]\n    ingest: snapshot\n"
        "    env_from: [GH_TOKEN, LOCAL_SECRET]\n"
        "    env:\n      BLANKED: ''\n"
        f'  loop-override:\n    run: [{sys.executable!r}, -c, \'import json, os, sys; print(json.dumps([{{"id":"lo","title":os.environ.get("GWS_DIR","")+"|"+os.environ.get("LOCAL_SECRET","")+"|"+"|".join(sys.argv[1:])}}]))\']\n'
        "    ingest: upsert\n    env:\n      GWS_DIR: /loop/gws\n"
        f"  flaky:\n    when: 5m\n    run: [{sys.executable!r}, routines/fail_fast.py]\n"
        f"  flaky-ev:\n    when:\n      event: loop.message\n    run: [{sys.executable!r}, routines/fail_fast.py]\n"
        f"  chat:\n    mode: daemon\n    run: [{sys.executable!r}, services/dup_stream.py]\n    emit: loop.message\n".encode(),
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BF_BRAIN", str(tmp_path / "evil-override"))
    monkeypatch.setenv("GH_TOKEN", "gh_from_host")
    monkeypatch.setenv("UNALLOW_HOST", "secret-host-val")
    monkeypatch.setenv("SSH_AUTH_SOCK", str(tmp_path / "ssh-agent.sock"))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run-dir"))

    # Precedence: .env > host > bf.yaml env; unlisted keys stay blocked, "" unsets, XDG_RUNTIME_DIR inherits from host.
    ok_res = loops.run_loops(store, ("warn-ok",))
    assert ok_res["ok"]
    warn_saved = _load_jsonl(store, memory_file("warn-ok"))[0]
    assert (
        warn_saved["title"]
        == f"/base/gws|/base/only|gh_from_dotenv|dotenv_secret_val||||{tmp_path / 'run-dir'}|{root.resolve()}"
    )

    lo_res = loops.run_loops(store, ("loop-override",), extra_args=("--lit",))
    assert lo_res["ok"]
    lo_saved = _load_jsonl(store, memory_file("loop-override"))[0]
    assert lo_saved["title"] == "/loop/gws||--lit"

    proxy_tok = "proxy_pass_123456"
    monkeypatch.setenv("HTTPS_PROXY", "http://alice" + ":" + proxy_tok + "@proxy.example.test:8080")
    store.write(
        "bf.yaml",
        store.read("bf.yaml")
        + (
            f"  leak-env:\n    env_from: [LOCAL_SECRET]\n"
            f'    run: [{sys.executable!r}, -c, \'import os, sys; sys.stderr.write("leaked=" + os.environ["LOCAL_SECRET"] + " p=" + os.environ["HTTPS_PROXY"] + "\\n"); sys.exit(1)\']\n'
        ).encode(),
    )
    leak_res = loops.run_loops(store, ("leak-env",))
    assert not leak_res["ok"]
    assert "dotenv_secret_val" not in leak_res["results"][0]["error"]
    assert "proxy_pass_123456" not in leak_res["results"][0]["error"]
    assert "dotenv_secret_val" not in store.read("logs/leak-env.jsonl").decode()
    assert "proxy_pass_123456" not in store.read("logs/leak-env.jsonl").decode()
    assert "[REDACTED]" in leak_res["results"][0]["error"]

    t0 = datetime(2026, 11, 15, 12, 0, tzinfo=UTC)
    assert not loops.run_loops(store, ("flaky",), now=t0)["ok"]
    cfg = config.load(store)
    flaky_state = state.load_unit_state(store, "flaky")
    assert flaky_state["consecutive_failures"] == 1
    assert cron.due_schedules(cfg.loops["flaky"], flaky_state, t0 + timedelta(seconds=10)) == ()
    assert cron.due_schedules(cfg.loops["flaky"], flaky_state, t0 + timedelta(seconds=65)) != ()

    state.reset_loops(store, ("flaky-ev",))
    events.append_event(store, "loop.message", "chat", {"id": "ev-b1", "text": "ping"}, now=t0)
    ev_fail = loops.run_loops(store, due_only=True, now=t0)
    assert [r["loop"] for r in ev_fail["results"]] == ["flaky-ev", "warn-ok"]
    assert not ev_fail["ok"]
    assert loops.run_loops(store, due_only=True, now=t0 + timedelta(seconds=5))["results"] == []

    stop_ev, wake_ev = threading.Event(), threading.Event()
    stream = daemon.DaemonStream(store, cfg.loops["chat"], stop_ev, wake_ev)
    stream.start()
    assert wake_ev.wait(timeout=5.0)
    stop_ev.set()
    stream.terminate()
    ev_items, _ = events.read_events(store)
    assert sum(1 for e in ev_items if e["data"].get("id") == "m-dup") == 1

    stop_loop = threading.Event()

    def flaky_build(_s: Store, **_kw: object) -> dict[str, object]:
        stop_loop.set()
        raise Error("transient lock busy")

    monkeypatch.setattr(engine, "build", flaky_build)
    capsys.readouterr()
    survived = watch.serve(store, fmt="jsonl", stop_event=stop_loop)
    assert not survived["ok"]
    out_lines = [json.loads(ln) for ln in capsys.readouterr().out.splitlines() if ln.strip()]
    assert any("transient lock busy" in str(ev.get("error", "")) for ev in out_lines)
    assert any(ev.get("message") == "watch.stopped" for ev in out_lines)


def test_convention_explicit_run_decoupling_and_bf_pe_isolation(tmp_path: Path) -> None:
    root = tmp_path / "conv-brain"
    engine.init_brain(root, name="conv-brain")
    store = Store(root)
    for d in ("sensors", "routines", "agents"):
        (root / d).mkdir(exist_ok=True)

    (root / "sensors" / "prio").write_text(
        f"#!{sys.executable}\nimport json\nprint(json.dumps([{{'id':'p1','title':'From sensor'}}]))\n"
    )
    (root / "sensors" / "prio").chmod(0o755)
    (root / "sensors" / "dup.py").write_text("print('[]')\n")
    (root / "routines" / "dup.sh").write_text("echo hi\n")
    (root / "sensors" / "exec-py.py").write_text(f"#!{sys.executable}\nprint('[]')\n")
    (root / "sensors" / "exec-py.py").chmod(0o755)
    (root / "sensors" / "noexec").write_text("#!/bin/sh\necho '[]'\n")
    (root / "sensors" / "custom.py").write_text("print('custom-output')\n")
    (root / "routines" / "r-only.py").write_text("print('routine-ok')\n")
    (root / "routines" / "sh-only.sh").write_text("echo sh-ok\n")
    (root / "agents" / "agent-only.sh").write_text("echo agent-ok\n")
    (root / "agents" / "fast.py").write_text("print('ok')\n")
    (root / "sensors" / "sym-loop.py").symlink_to(root / "routines" / "r-only.py")

    store.write(
        "bf.yaml",
        f"version: {FORMAT}\nname: conv-brain\n"
        "loops:\n"
        "  prio:\n    ingest: upsert\n"
        "  custom: {}\n"
        "  dup:\n    enabled: false\n"
        "  exec-py:\n    ingest: upsert\n    enabled: false\n"
        "  noexec:\n    enabled: false\n"
        "  r-only:\n    enabled: false\n"
        "  sh-only:\n    enabled: false\n"
        "  agent-only:\n    enabled: false\n"
        "  fast:\n    timeout: 2m\n    enabled: false\n"
        "  sym-loop:\n    enabled: false\n"
        "  explicit-sensor:\n    run: [python3, sensors/exec-py.py]\n    enabled: false\n"
        "  explicit-ingest:\n    run: [python3, sensors/exec-py.py]\n    ingest:\n      mode: snapshot\n      schema: gh\n".encode(),
    )
    cfg = config.load(store)
    assert config.resolve_loop(store, cfg.loops["prio"]) == (("sensors/prio",), "prio", "upsert", "prio", 300)
    assert config.resolve_loop(store, cfg.loops["custom"]) == (
        (shutil.which("python3") or sys.executable, "sensors/custom.py"),
        "",
        "upsert",
        "",
        300,
    )
    assert config.resolve_loop(store, cfg.loops["exec-py"]) == (
        ("sensors/exec-py.py",),
        "exec-py",
        "upsert",
        "exec-py",
        300,
    )
    assert config.resolve_loop(store, cfg.loops["r-only"]) == (
        (shutil.which("python3") or sys.executable, "routines/r-only.py"),
        "",
        "upsert",
        "",
        300,
    )
    assert config.resolve_loop(store, cfg.loops["sh-only"]) == (("bash", "routines/sh-only.sh"), "", "upsert", "", 300)
    assert config.resolve_loop(store, cfg.loops["agent-only"]) == (
        ("bash", "agents/agent-only.sh"),
        "",
        "upsert",
        "",
        300,
    )
    assert config.resolve_loop(store, cfg.loops["fast"])[4] == 120

    assert config.resolve_loop(store, cfg.loops["explicit-sensor"]) == (
        ("python3", "sensors/exec-py.py"),
        "",
        "upsert",
        "",
        300,
    )
    assert config.resolve_loop(store, cfg.loops["explicit-ingest"]) == (
        ("python3", "sensors/exec-py.py"),
        "explicit-ingest",
        "snapshot",
        "gh",
        300,
    )

    with pytest.raises(Error, match="ambiguous convention scripts"):
        config.resolve_loop(store, cfg.loops["dup"])
    with pytest.raises(Error, match="expected a regular file"):
        config.resolve_loop(store, cfg.loops["sym-loop"])
    with pytest.raises(Error, match="not executable"):
        config.resolve_loop(store, cfg.loops["noexec"])

    assert loops.run_loops(store, ("prio", "custom"))["ok"]
    assert _load_jsonl(store, memory_file("prio"))[0]["title"] == "From sensor"
    assert not store.exists("memories/custom.jsonl")

    bf_argv, _, stdin_b, _ = proc.prepare_unit(store, "b", ("bf", "build"), "r1", "2026-11-20T00:00:00Z")
    assert bf_argv == [sys.executable, "-P", "-E", "-m", "bf", "build"]
    assert stdin_b is None

    ph_code = (
        'import json, os, sys; print(json.dumps({"args": sys.argv[1:], '
        '"trigger": os.environ.get("BF_TRIGGER", ""), "run": os.environ.get("BF_RUN", "")}))'
    )
    ph_run = json.dumps([sys.executable, "-c", ph_code, "{{brain}}", "{{loop}}", "{{state}}", "{{start}}", "{{end}}"])
    store.write(
        "bf.yaml",
        f"version: {FORMAT}\nname: conv-brain\nloops:\n  ph:\n    run: {ph_run}\n".encode(),
    )
    now = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)
    dry = loops.run_loops(store, ["ph"], dry_run=True, now=now)
    assert dry["results"][0]["argv"][3:8] == [
        str(store.root),
        "ph",
        str(store.root / ".bf" / "state" / "ph"),
        "2026-11-21T12:00:00Z",
        "2026-11-22T12:00:00Z",
    ]
    exec_res = loops.run_loops(store, ["ph"], now=now)
    assert exec_res["ok"] is True
    assert exec_res["results"][0]["summary"]["args"] == dry["results"][0]["argv"][3:8]
    assert exec_res["results"][0]["summary"]["trigger"] == "manual"
    assert exec_res["results"][0]["summary"]["run"] != ""

    outside = tmp_path / "outside.py"
    outside.write_text("print('evil')\n")
    (root / "sensors" / "bad.py").symlink_to(outside)
    for bad_argv in (
        ("../outside.py",),
        ("sensors/bad.py",),
        (f"{store.root}//sensors/bad.py",),
        (f"//{store.root.as_posix().lstrip('/')}/sensors/bad.py",),
        (sys.executable, "concepts/../sensors/bad.py"),
        (sys.executable, f"//{store.root.as_posix().lstrip('/')}/sensors/bad.py"),
        (sys.executable, "/{{brain}}/sensors/bad.py"),
        (sys.executable, "/./{{brain}}/sensors/bad.py"),
        (sys.executable, "{{state}}/../../sensors/bad.py"),
        (sys.executable, f"../{store.root.name}/sensors/bad.py"),
    ):
        with pytest.raises(Error, match=r"regular file inside brain|leaves|normalized"):
            proc.prepare_unit(store, "bad", bad_argv, "r1", "2026-11-23T00:00:00Z")
    ok_state_argv, _, _, _ = proc.prepare_unit(
        store, "ok-st", (sys.executable, "-c", "print(1)", "{{state}}/cursor.json"), "r1", "2026-11-23T00:00:00Z"
    )
    assert ok_state_argv[-1].endswith("/.bf/state/ok-st/cursor.json")


def test_dry_run_no_bf_dir_record_run_log_failure_and_dst_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "dry"
    engine.init_brain(root, name="dry")
    store = Store(root)
    store.write(
        "bf.yaml",
        f"version: {FORMAT}\nname: dry\nloops:\n  echo:\n    run: [{sys.executable!r}, -c, 'print(1)']\n".encode(),
    )
    shutil.rmtree(root / ".bf", ignore_errors=True)
    dry_res = loops.run_loops(store, ["echo"], dry_run=True)
    assert dry_res["ok"] is True
    assert not (root / ".bf").exists()

    monkeypatch.setattr(Store, "append_log", lambda *_a, **_kw: (_ for _ in ()).throw(Error("logs busy")))
    ran = loops.run_loops(store, ["echo"])
    assert ran["ok"] is True
    assert state.load_unit_state(store, "echo")["status"] == "ok"
    evs, _ = events.read_events(store)
    assert not any(e["kind"] == "loop.succeeded" and e["source"] == "echo" for e in evs)

    # Subscribed loop enables loop.succeeded emission for its target source.
    store.write(
        "bf.yaml",
        f"version: {FORMAT}\nname: dry\nloops:\n"
        f"  echo:\n    run: [{sys.executable!r}, -c, 'print(1)']\n"
        f"  watcher:\n    when:\n      event:\n        kind: loop.succeeded\n        source: echo\n"
        f"    run: [{sys.executable!r}, -c, 'print(2)']\n".encode(),
    )
    assert loops.run_loops(store, ["echo"])["ok"] is True
    evs_sub, _ = events.read_events(store)
    assert any(e["kind"] == "loop.succeeded" and e["source"] == "echo" for e in evs_sub)

    # DST fall-back: America/New_York repeated 01:00 on 2026-11-01 still triggers.
    dst_loop = config.LoopSpec(
        name="dst",
        run=("echo",),
        schedules=(config.ScheduleSpec("cron:0 * * * *", cron="0 * * * *"),),
    )
    state_edt = {"schedule_last": {"cron:0 * * * *": "2026-11-01T05:30:00Z"}}
    now_est = datetime(2026, 11, 1, 6, 15, tzinfo=UTC)
    assert cron.due_schedules(dst_loop, state_edt, now_est, tz_name="America/New_York") != ()
    assert cron.next_schedule_delay(dst_loop, state_edt, now_est, tz_name="America/New_York") == 0.5

    # DST spring-forward: Europe/Paris skipped 2026-03-29 02:00 fires at 01:00Z.
    paris_cfg = config.LoopSpec(
        name="paris", run=("echo",), schedules=(config.ScheduleSpec("cron:0 2 * * *", cron="0 2 * * *"),)
    )
    assert (
        cron.due_schedules(
            paris_cfg,
            {"last_scheduled": "2026-03-28T01:00:00Z"},
            datetime(2026, 3, 29, 0, 59, tzinfo=UTC),
            tz_name="Europe/Paris",
        )
        == ()
    )
    assert (
        cron.due_schedules(
            paris_cfg,
            {"last_scheduled": "2026-03-28T01:00:00Z"},
            datetime(2026, 3, 29, 1, 5, tzinfo=UTC),
            tz_name="Europe/Paris",
        )
        != ()
    )


def test_run_failed_loops_recovers_only_enabled_unpaused_failed_cycles(tmp_path: Path) -> None:
    root = tmp_path / "failed-run"
    engine.init_brain(root, name="failed-run")
    store = Store(root)
    flag = root / "allow-ok"
    py = sys.executable
    code = f"import pathlib, sys; sys.exit(0 if pathlib.Path({str(flag)!r}).exists() else 1)"
    store.write(
        "bf.yaml",
        (
            f"version: {FORMAT}\n"
            "name: failed-run\n"
            "concurrency: 2\n"
            "loops:\n"
            "  alpha:\n"
            f"    run: {json.dumps([py, '-c', code])}\n"
            "    when: 1h\n"
            "  beta:\n"
            f"    run: {json.dumps([py, '-c', code])}\n"
            "    when: 1h\n"
            "  healthy:\n"
            f"    run: {json.dumps([py, '-c', 'print(1)'])}\n"
            "    when: 1h\n"
            "  paused-fail:\n"
            f"    run: {json.dumps([py, '-c', 'import sys; sys.exit(1)'])}\n"
            "    when: 1h\n"
            "  disabled-fail:\n"
            "    enabled: false\n"
            f"    run: {json.dumps([py, '-c', 'import sys; sys.exit(1)'])}\n"
            "    when: 1h\n"
            "  daemon-fail:\n"
            "    mode: daemon\n"
            f"    run: {json.dumps([py, '-c', 'import sys; sys.exit(1)'])}\n"
            "  event-only-fail:\n"
            f"    run: {json.dumps([py, '-c', 'import sys; sys.exit(1)'])}\n"
            "    when:\n"
            "      event:\n"
            "        kind: loop.message\n"
        ).encode(),
    )
    t0 = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)
    assert loops.run_loops(store, failed_only=True, now=t0)["ran"] == 0

    loops.run_loops(store, all_loops=True, now=t0)
    state.pause_loops(store, ("paused-fail",))
    state.save_unit_state(store, {**state.default_unit_state("daemon-fail"), "status": "failed"})
    state.save_unit_state(store, {**state.default_unit_state("disabled-fail"), "status": "failed"})
    state.save_unit_state(store, {**state.default_unit_state("event-only-fail"), "status": "failed"})

    dry = loops.run_loops(store, failed_only=True, dry_run=True, now=t0)
    assert sorted(r["loop"] for r in dry["results"]) == ["alpha", "beta"]
    assert cli.run(["--brain", str(root), "run", "--failed", "--dry-run"]) == 0
    assert cli.run(["--brain", str(root), "run", "alpha", "--failed"]) == 2

    with pytest.raises(InputError, match="mutually exclusive"):
        loops.run_loops(store, ("alpha",), failed_only=True, now=t0)
    with pytest.raises(InputError, match="mutually exclusive"):
        loops.run_loops(store, due_only=True, failed_only=True, now=t0)
    with pytest.raises(InputError, match="require a single loop"):
        loops.run_loops(store, failed_only=True, extra_args=("--x",), now=t0)

    flag.write_text("ok", encoding="utf-8")
    assert all(r["trigger"] == "schedule" for r in dry["results"])
    recovered = loops.run_loops(store, failed_only=True, now=t0)
    assert recovered["ok"] is True
    assert sorted(r["loop"] for r in recovered["results"]) == ["alpha", "beta"]
    alpha_st = state.load_unit_state(store, "alpha")
    beta_st = state.load_unit_state(store, "beta")
    assert alpha_st["status"] == "ok"
    assert beta_st["status"] == "ok"
    assert alpha_st["last_scheduled"] != ""
    assert alpha_st["schedule_last"].get("every:3600", "") != ""
    # Advancing schedule watermarks means neither recovered loop is immediately due or overdue.
    due_now, _ = loops.select_due_loops(store, config.load(store), sched_now=t0 + timedelta(seconds=5))
    assert not ({"alpha", "beta"} & {it[0].name for it in due_now})
    assert loops.run_loops(store, failed_only=True, now=t0)["ran"] == 0


def test_dry_run_diagnostics_last_change_and_incomplete_missed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`--dry-run` exposes window/env_keys/missing_env_from; `last_change` and `incomplete_missed` surface in status."""
    root = tmp_path / "diag-brain"
    engine.init_brain(root, name="diag-brain")
    store = Store(root)
    py = sys.executable
    change_flag = root / "emit-new"
    (root / "sensors").mkdir(exist_ok=True)
    (root / "sensors" / "feed.py").write_text(
        f"import json, pathlib\n"
        f"if pathlib.Path({str(change_flag)!r}).exists():\n"
        "    print(json.dumps({'id': 'r1', 'title': 'One', 'text': 'hello'}))\n"
        "    print(json.dumps({'incomplete': {'missed': 3}}))\n"
        "else:\n"
        "    print(json.dumps([]))\n",
        encoding="utf-8",
    )
    store.write(
        "bf.yaml",
        (
            f"version: {FORMAT}\n"
            "name: diag-brain\n"
            "loops:\n"
            "  feed:\n"
            f"    run: {json.dumps([py, 'sensors/feed.py'])}\n"
            "    when: 1h\n"
            "    env:\n"
            "      PUBLIC_OPT: 'yes'\n"
            "    env_from: [PRESENT_TOKEN, MISSING_TOKEN]\n"
            "    ingest:\n"
            "      mode: upsert\n"
        ).encode(),
    )
    monkeypatch.setenv("PRESENT_TOKEN", "super-secret-value-42")
    monkeypatch.delenv("MISSING_TOKEN", raising=False)
    t0 = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)

    dry = loops.run_loops(store, ("feed",), dry_run=True, now=t0)
    res0 = dry["results"][0]
    assert res0["status"] == "dry_run"
    assert res0["window"] == {"start": "2026-11-30T09:00:00Z", "end": "2026-12-01T09:00:00Z"}
    assert "PRESENT_TOKEN" in res0["env_keys"]
    assert "PUBLIC_OPT" in res0["env_keys"]
    assert "MISSING_TOKEN" not in res0["env_keys"]
    assert res0["missing_env_from"] == ["MISSING_TOKEN"]
    assert "super-secret-value-42" not in json.dumps(dry)

    monkeypatch.setenv("MISSING_TOKEN", "now-present")
    dry_present = loops.run_loops(store, ("feed",), dry_run=True, now=t0)["results"][0]
    assert "missing_env_from" not in dry_present

    # Zero-change run leaves `last_change` empty.
    t1 = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    assert loops.run_loops(store, ("feed",), now=t1)["ok"] is True
    assert state.load_unit_state(store, "feed")["last_change"] == ""

    # Changing + incomplete(missed=3) run sets `last_change` and surfaces `incomplete_missed` in status & render.
    change_flag.write_text("1", encoding="utf-8")
    t2 = datetime(2026, 12, 1, 11, 0, tzinfo=UTC)
    run2 = loops.run_loops(store, ("feed",), now=t2)
    assert run2["ok"] is True
    st2 = state.load_unit_state(store, "feed")
    first_change_ts = st2["last_change"]
    assert first_change_ts != ""
    assert st2["last_run"]["incomplete"] is True
    assert st2["last_run"]["incomplete_missed"] == 3

    sm = status.status_summary(store, include_loops=True, now=t2)
    assert sm["loops"]["feed"]["last_change"] == first_change_ts
    assert any(
        a["name"] == "feed" and a["reason"] == "degraded" and a.get("incomplete_missed") == 3 for a in sm["attention"]
    )
    assert any("incomplete: 3 missed" in p for p in sm["problems"])
    txt = render.format_status_text(sm, color=False, now=t2)
    assert "incomplete: 3 missed" in txt
    assert "incomplete: 3 missed" in render._format_run_detail(st2["last_run"])  # noqa: SLF001

    # Subsequent zero-change run preserves previous `last_change`.
    change_flag.unlink()
    t3 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    assert loops.run_loops(store, ("feed",), now=t3)["ok"] is True
    assert state.load_unit_state(store, "feed")["last_change"] == first_change_ts


def test_loop_succeeded_subscription_gating_and_amortized_cursor_flushes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    st = make_brain(
        tmp_path,
        "bus",
        yaml_extra=(
            f"loops:\n"
            f"  producer:\n    run: [{sys.executable!r}, -c, 'print(1)']\n"
            f"  failing:\n    run: [{sys.executable!r}, -c, 'import sys; sys.exit(1)']\n"
            f"  disabled-sub:\n    enabled: false\n    when:\n      event:\n        kind: loop.succeeded\n        source: producer\n    run: [{sys.executable!r}, -c, 'print(1)']\n"
            f"  listener:\n    when:\n      event:\n        kind: custom.match\n    run: [{sys.executable!r}, -c, 'print(1)']\n"
        ),
    )
    assert loops.run_loops(st, ["producer"])["ok"] is True
    assert loops.run_loops(st, ["failing"])["ok"] is False

    evs, _ = events.read_events(st)
    assert not any(e["kind"] == "loop.succeeded" for e in evs)
    assert any(e["kind"] == "loop.failed" and e["source"] == "failing" for e in evs)
    assert "loop.succeeded" in st.read("logs/producer.jsonl").decode()

    st.write(
        "bf.yaml",
        (
            f"version: {FORMAT}\nname: bus\nloops:\n"
            f"  producer:\n    run: [{sys.executable!r}, -c, 'print(1)']\n"
            f"  self-only:\n    when:\n      event:\n        kind: loop.succeeded\n    run: [{sys.executable!r}, -c, 'print(1)']\n"
            f"  listener:\n    when:\n      event:\n        kind: custom.match\n    run: [{sys.executable!r}, -c, 'print(1)']\n"
        ).encode(),
    )
    assert loops.run_loops(st, ["self-only"])["ok"] is True
    assert not any(e["kind"] == "loop.succeeded" and e["source"] == "self-only" for e in events.read_events(st)[0])
    assert loops.run_loops(st, ["producer"])["ok"] is True
    assert any(e["kind"] == "loop.succeeded" and e["source"] == "producer" for e in events.read_events(st)[0])

    now = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)
    cfg = config.load(st)
    loops.select_due_loops(st, cfg, sched_now=now)
    init_seq = state.load_unit_state(st, "listener")["event_seq"]
    state_file = st.root / ".bf" / "state" / "listener.json"
    mtime_before = state_file.stat().st_mtime_ns

    for i in range(3):
        events.append_event(st, "unrelated.ev", "ext", {"n": i}, now=now)
    due, _ = loops.select_due_loops(st, cfg, sched_now=now)
    assert "listener" not in [it[0].name for it in due]
    assert state.load_unit_state(st, "listener")["event_seq"] == init_seq
    assert state_file.stat().st_mtime_ns == mtime_before

    monkeypatch.setattr(loops, "_CURSOR_FLUSH_STRIDE", 3)
    due2, _ = loops.select_due_loops(st, cfg, sched_now=now)
    assert "listener" not in [it[0].name for it in due2]
    assert state.load_unit_state(st, "listener")["event_seq"] == init_seq + 3

    # _commit_cursor_updates reads locked event_bounds to compute actual_missed accurately after compaction.
    private_dir(st, ".bf", "state").write(
        events.EVENTS_FILE,
        (
            json.dumps(
                {"seq": 50, "id": "e50", "time": "2026-12-01T00:00:00Z", "kind": "other.ev", "source": "s", "data": {}}
            )
            + "\n"
        ).encode(),
        mode=0o600,
    )
    state.save_unit_state(st, state.default_unit_state("listener", event_seq=10))
    loops._commit_cursor_updates(st, [], [("listener", 50)], {})  # noqa: SLF001
    upd = state.load_unit_state(st, "listener")
    assert (upd["event_seq"], upd["pending_events_missed"]) == (50, 39)


def test_single_event_dedupe_hybrid_init_schedule_prune_last_run_cap_and_wake_manual(tmp_path: Path) -> None:
    st = make_brain(
        tmp_path,
        "loop-edges",
        yaml_extra=(
            f"loops:\n"
            f"  hybrid:\n    when: [1h, {{event: hybrid.go}}]\n    run: [{sys.executable!r}, -c, 'print(1)']\n"
            f"  manual-only:\n    run: [{sys.executable!r}, -c, 'import sys; sys.exit(1)']\n"
            f'  big-out:\n    when: 1h\n    run: [{sys.executable!r}, -c, \'import json; print(json.dumps({{"records": 2, "blob": "x" * 6000}}))\']\n'
        ),
    )
    assert events.emit_output_events(st, "src", "ping.ev", b'{"id":"dup-1","n":1}\n') == 1
    assert events.emit_output_events(st, "src", "ping.ev", b'{"id":"dup-1","n":1}\n') == 0

    cfg = config.load(st)
    now = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
    due, _ = loops.select_due_loops(st, cfg, sched_now=now)
    assert any(it[0].name == "hybrid" and it[1] == "schedule" for it in due)
    assert state.has_unit_state(st, "hybrid") is True
    pre_seq = state.load_unit_state(st, "hybrid")["event_seq"]
    ev_mid, _ = events.append_event(st, "hybrid.go", "ext", {"id": "m1"}, now=now)
    assert ev_mid["seq"] > pre_seq

    assert loops.run_loops(st, ["big-out"], now=now)["ok"] is True
    assert state.load_unit_state(st, "big-out")["last_run"] == {"records": 2, "truncated": True}

    state.mark_unit_state(
        st,
        "big-out",
        schedule_last={"every:3600": "2026-12-05T10:00:00Z", "cron:0 0 * * *": "2026-12-01T00:00:00Z"},
        pending_events_missed=7,
    )
    assert loops.run_loops(st, ["big-out"], now=now)["ok"] is True
    pruned = state.load_unit_state(st, "big-out")
    assert "cron:0 0 * * *" not in pruned["schedule_last"]
    assert pruned["pending_events_missed"] == 0

    assert loops.run_loops(st, ["manual-only"], now=now)["ok"] is False
    assert [it[0].name for it in loops.select_failed_loops(st, cfg, sched_now=now, dry_run=False, now=now)[0]] == [
        "manual-only"
    ]
    assert loops.select_failed_loops(st, cfg, sched_now=now, dry_run=False, now=now, scheduled_only=True)[0] == []


def test_commit_cursor_updates_bounds_missed_when_compaction_races_ahead(tmp_path: Path) -> None:
    """Advancing cursor to `nxt < first_seq - 1` records only `[stored+1..nxt]` so live lag never double-counts."""
    st = make_brain(
        tmp_path,
        "lag-bound",
        yaml_extra=f"loops:\n  ev-l:\n    when:\n      event: custom.ping\n    run: [{sys.executable!r}, -c, 'pass']\n",
    )
    state.save_unit_state(st, {**state.default_unit_state("ev-l", event_seq=100), "pending_events_missed": 0})
    ev_lines = (
        json.dumps(
            {"seq": 5000, "id": "e5000", "time": "2026-12-05T10:00:00Z", "kind": "other.ev", "source": "s", "data": {}}
        )
        + "\n"
        + json.dumps(
            {
                "seq": 15000,
                "id": "e15000",
                "time": "2026-12-05T10:01:00Z",
                "kind": "other.ev",
                "source": "s",
                "data": {},
            }
        )
        + "\n"
    ).encode()
    private_dir(st, ".bf", "state").write("events.jsonl", ev_lines, mode=0o600)
    loaded: dict[str, dict[str, object]] = {}
    loops._commit_cursor_updates(st, [], [("ev-l", 2200)], loaded)  # noqa: SLF001
    doc = state.load_unit_state(st, "ev-l")
    assert doc["event_seq"] == 2200
    assert doc["pending_events_missed"] == 2100
    summ = status.status_summary(st, include_loops=True, now=datetime(2026, 12, 5, 12, 0, tzinfo=UTC))
    # Total missed equals (5000 - 1) - 100 = 4899 (2100 persisted + 2799 live), never 7698.
    assert summ["loops"]["ev-l"]["events_missed"] == 4899


def test_cron_max_delay_and_active_hours_skip_stale_and_defer_quiet_events(tmp_path: Path) -> None:
    """`max_delay` skips stale missed cron fires and `active_hours` holds quiet-hour schedules and events."""
    st = make_brain(
        tmp_path,
        "quiet-sched",
        yaml_extra=(
            "timezone: Europe/Paris\n"
            "loops:\n"
            "  brief:\n"
            "    when:\n"
            "      - cron: '0 8 * * 1-5'\n"
            "        max_delay: 3h\n"
            f"    run: [{sys.executable!r}, -c, 'pass']\n"
            "  day-poll:\n"
            "    when:\n"
            "      - every: 1h\n"
            "        active_hours: '07:00-21:00'\n"
            f"    run: [{sys.executable!r}, -c, 'pass']\n"
            "  hybrid-ev:\n"
            "    when:\n"
            "      - event: routine.ev\n"
            "        active_hours: '07:00-21:00'\n"
            "      - event: urgent.ev\n"
            f"    run: [{sys.executable!r}, -c, 'pass']\n"
        ),
    )
    cfg = config.load(st)
    # Tuesday 2026-12-08 19:00 UTC (20:00 CET): 12h past 08:00 brief -> skipped by max_delay: 3h, NOT overdue!
    late_tue = datetime(2026, 12, 8, 19, 0, tzinfo=UTC)
    due_late, _ = loops.select_due_loops(st, cfg, sched_now=late_tue)
    assert [it.loop.name for it in due_late] == ["day-poll"]
    state.mark_unit_state(
        st, "brief", last_success="2026-12-07T07:05:00Z", schedule_last={"cron:0 8 * * 1-5": "2026-12-07T07:05:00Z"}
    )
    assert (
        cron.is_schedule_overdue(cfg.loops["brief"], state.load_unit_state(st, "brief"), late_tue, tz_name=cfg.timezone)
        is False
    )
    # Tuesday 08:30 UTC (09:30 CET, 1h30 past 08:00): within max_delay: 3h -> due!
    morn_tue = datetime(2026, 12, 8, 8, 30, tzinfo=UTC)
    due_morn, _ = loops.select_due_loops(st, cfg, sched_now=morn_tue)
    assert "brief" in {it.loop.name for it in due_morn}

    # Nighttime 22:00 UTC (23:00 CET): day-poll held outside 07:00-21:00 and NOT overdue.
    night = datetime(2026, 12, 8, 22, 0, tzinfo=UTC)
    state.mark_unit_state(
        st, "day-poll", last_success="2026-12-07T10:00:00Z", schedule_last={"every:3600": "2026-12-07T10:00:00Z"}
    )
    assert (
        cron.due_schedules(cfg.loops["day-poll"], state.load_unit_state(st, "day-poll"), night, tz_name=cfg.timezone)
        == ()
    )
    assert (
        cron.is_schedule_overdue(
            cfg.loops["day-poll"], state.load_unit_state(st, "day-poll"), night, tz_name=cfg.timezone
        )
        is False
    )
    # Overnight active_hours wrap (22:00-06:00).
    assert (
        cron.in_active_hours(cron.parse_active_hours("22:00-06:00"), datetime(2026, 12, 8, 23, 30, tzinfo=UTC)) is True
    )
    assert (
        cron.in_active_hours(cron.parse_active_hours("22:00-06:00"), datetime(2026, 12, 8, 12, 0, tzinfo=UTC)) is False
    )

    # Quiet-hours event defers without advancing cursor until 07:00 CET (06:00 UTC), while 24/7 urgent rule fires at night!
    state.save_unit_state(st, state.default_unit_state("hybrid-ev", event_seq=0))
    events.append_event(st, "routine.ev", "src", {"id": "r1"}, now=night)
    due_night, _ = loops.select_due_loops(st, cfg, sched_now=night)
    assert all(it.loop.name != "hybrid-ev" for it in due_night)
    assert state.load_unit_state(st, "hybrid-ev")["event_seq"] == 0
    # Next morning 06:05 UTC (07:05 CET): deferred routine event wakes immediately!
    next_morning = datetime(2026, 12, 9, 6, 5, tzinfo=UTC)
    due_open, _ = loops.select_due_loops(st, cfg, sched_now=next_morning)
    assert any(it.loop.name == "hybrid-ev" and it.trigger == "event" for it in due_open)
    # Urgent event at 23:00 CET (rule without active_hours) fires immediately!
    events.append_event(st, "urgent.ev", "src", {"id": "u1"}, now=night)
    due_urg, _ = loops.select_due_loops(st, cfg, sched_now=night)
    assert any(it.loop.name == "hybrid-ev" and it.trigger == "event" for it in due_urg)


def test_max_delay_and_active_hours_validation_fails_closed(tmp_path: Path) -> None:
    st_bad_every = make_brain(
        tmp_path,
        "bad-md",
        yaml_extra=f"loops:\n  x:\n    when: {{every: 1h, max_delay: 30m}}\n    run: [{sys.executable!r}, -c, 'pass']\n",
    )
    with pytest.raises(models.Error, match="max_delay"):
        config.load(st_bad_every)
    st_bad_ah = make_brain(
        tmp_path,
        "bad-ah",
        yaml_extra=f"loops:\n  x:\n    when: {{every: 1h, active_hours: '08:00-08:00'}}\n    run: [{sys.executable!r}, -c, 'pass']\n",
    )
    with pytest.raises(models.Error, match="active_hours"):
        config.load(st_bad_ah)
