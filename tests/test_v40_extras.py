"""Tests for v40.0.0 autonomy, speed, network-grace, HOME isolation, and token-lean defaults."""

from __future__ import annotations

import json
import stat
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from bf import (
    config,
    engine,
    events,
    intents,
    logs,
    loop_exec,
    loops,
    models,
    proc,
    records,
    state,
    timers,
    verify,
    watch,
)
from conftest import CliRunner, make_brain, write_note, write_yaml

# ---------------------------------------------------------------------------
# 1.1: logs --errors ignores 10/75, lazy __version__, indexed O_APPEND fast path
# ---------------------------------------------------------------------------


def test_logs_errors_ignores_skipped_and_deferred(tmp_path: Path) -> None:
    store = make_brain(tmp_path, "logs-skip", yaml_extra="loops:\n  job:\n    run: [echo, hi]\n")
    base_ts = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    entries = [
        {
            "time": (base_ts - timedelta(hours=3)).isoformat().replace("+00:00", "Z"),
            "severity": "ERROR",
            "message": "old err",
            "exit_code": 1,
        },
        {
            "time": (base_ts - timedelta(minutes=20)).isoformat().replace("+00:00", "Z"),
            "severity": "INFO",
            "message": "loop.skipped",
            "exit_code": 10,
        },
        {
            "time": (base_ts - timedelta(minutes=15)).isoformat().replace("+00:00", "Z"),
            "severity": "WARN",
            "message": "loop.deferred",
            "exit_code": 75,
        },
        {
            "time": (base_ts - timedelta(minutes=10)).isoformat().replace("+00:00", "Z"),
            "severity": "WARN",
            "message": "transient",
            "exit_code": 75,
        },
        {
            "time": (base_ts - timedelta(minutes=5)).isoformat().replace("+00:00", "Z"),
            "severity": "INFO",
            "message": "quiet",
            "exit_code": 10,
        },
        {
            "time": (base_ts - timedelta(minutes=2)).isoformat().replace("+00:00", "Z"),
            "severity": "ERROR",
            "message": "loop.failed",
            "exit_code": 1,
        },
    ]
    for e in entries:
        store.append_log("job", models.encode(e))

    errs = logs.read_logs(store, "job", errors_only=True, now=base_ts)
    assert [it["message"] for it in errs["items"]] == ["old err", "loop.failed"]

    recent_errs = logs.read_logs(store, "job", errors_only=True, since="1h", now=base_ts)
    assert [it["message"] for it in recent_errs["items"]] == ["loop.failed"]

    iso_since = (base_ts - timedelta(minutes=16)).isoformat().replace("+00:00", "Z")
    recent_all = logs.read_logs(store, "job", since=iso_since, now=base_ts)
    assert [it["message"] for it in recent_all["items"]] == ["loop.deferred", "transient", "quiet", "loop.failed"]


def test_lazy_version_avoids_importlib_metadata_on_cli_import() -> None:
    proc_check = subprocess.run(
        [sys.executable, "-c", "import sys, bf.cli; assert 'importlib.metadata' not in sys.modules"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc_check.returncode == 0, proc_check.stderr

    ver_proc = subprocess.run(
        [sys.executable, "-m", "bf", "--version"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert ver_proc.returncode == 0
    assert ver_proc.stderr == ""
    assert ver_proc.stdout.strip() != ""


def test_indexed_o_append_fast_path_preserves_inode_and_sorts_new_batch(tmp_path: Path) -> None:
    store = make_brain(tmp_path, "o-append")
    records.ingest(store, "feed", b'[{"id":"a-1","title":"One","text":"alpha"}]')
    mem_path = store.root / "memories" / "feed.jsonl"
    st_before = mem_path.stat()
    prefix_before = mem_path.read_bytes()

    res = records.ingest(
        store,
        "feed",
        b'[{"id":"z-3","title":"Three","text":"gamma"},{"id":"m-2","title":"Two","text":"beta"}]',
    )
    assert (res["added"], res["updated"], res["removed"]) == (2, 0, 0)
    st_after = mem_path.stat()
    assert st_after.st_ino == st_before.st_ino
    assert mem_path.read_bytes().startswith(prefix_before)
    ids = [json.loads(ln)["id"] for ln in mem_path.read_text(encoding="utf-8").splitlines()]
    assert ids == ["a-1", "m-2", "z-3"]

    # Fallback path on update rewrites cleanly and preserves order.
    res_upd = records.ingest(store, "feed", b'[{"id":"m-2","title":"Two Edited","text":"beta2"}]')
    assert (res_upd["added"], res_upd["updated"]) == (0, 1)
    assert [json.loads(ln)["id"] for ln in mem_path.read_text(encoding="utf-8").splitlines()] == ["a-1", "m-2", "z-3"]

    # Fallback path when file lacks trailing newline still succeeds.
    raw_no_nl = mem_path.read_bytes().rstrip(b"\n")
    mem_path.write_bytes(raw_no_nl)
    mem_path.chmod(0o600)
    res_nl = records.ingest(store, "feed", b'[{"id":"zz-4","title":"Four","text":"delta"}]')
    assert res_nl["added"] == 1
    assert mem_path.read_bytes().endswith(b"\n")


# ---------------------------------------------------------------------------
# 2.1: Brain discovery precedence with BF_VIEW lock
# ---------------------------------------------------------------------------


def test_select_precedence_and_view_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env_b = make_brain(tmp_path, "env-brain")
    cwd_b = make_brain(tmp_path, "cwd-brain")
    flag_b = make_brain(tmp_path, "flag-brain")
    (cwd_b.root / "concepts").mkdir(exist_ok=True)
    monkeypatch.setenv("BF_BRAIN", str(env_b.root))
    monkeypatch.delenv("BF_VIEW", raising=False)
    monkeypatch.chdir(cwd_b.root / "concepts")

    assert config.select().root == cwd_b.root.resolve()
    assert config.select(str(flag_b.root)).root == flag_b.root.resolve()

    monkeypatch.setenv("BF_VIEW", "ro")
    assert config.select().root == env_b.root.resolve()
    with pytest.raises(models.InputError, match="BF_VIEW"):
        config.select(str(cwd_b.root))


# ---------------------------------------------------------------------------
# 3.1: Timers, declarative gate + BF_CHANGED_REFS, intents, KV TTL
# ---------------------------------------------------------------------------


def test_timers_cli_flush_and_prune_preserves_state_files(tmp_path: Path, run_cli: CliRunner) -> None:
    store = make_brain(
        tmp_path,
        "timers-brain",
        yaml_extra=(
            f"loops:\n  sink:\n    when:\n      event: reminder.due\n    run: [{sys.executable!r}, routines/sink.py]\n"
        ),
    )
    store.write(
        "routines/sink.py",
        b"import os, sys, pathlib\npathlib.Path(os.environ['BF_STATE'], 'got.jsonl').write_bytes(sys.stdin.buffer.read())\n",
    )
    c = run_cli.bind(store.root)

    # Reject conflicting --at/--in and --id without schedule.
    c.fail(["emit", "reminder.due", "--at", "2026-12-30T10:00:00Z", "--in", "5m"])
    c.fail(["emit", "reminder.due", "--id", "only-id"])

    sch = c.json(
        ["emit", "reminder.due", "--in", "1h", "--id", "r-1", "--data", '{"id":"r1","msg":"ping"}', "--dedupe"]
    )
    assert sch["scheduled"] is True
    assert sch["timer"]["id"] == "r-1"

    listed = c.json(["timers", "list"])
    assert [t["id"] for t in listed["items"]] == ["r-1"]
    assert "r-1" in c.text(["timers", "list", "-f", "text"])

    delay = timers.next_fire_delay(store, datetime.now(UTC))
    assert delay is not None
    assert delay > 100

    # Anchor sink at seq 0 (simulating an already-registered loop) before flushing the past-due timer.
    state.save_unit_state(store, state.default_unit_state("sink", event_seq=0))
    # Schedule a past-due timer and flush via loops.select_due_with_snapshot.
    past_iso = (datetime.now(UTC) - timedelta(seconds=5)).isoformat().replace("+00:00", "Z")
    timers.schedule_timer(store, "reminder.due", "bf", {"id": "past1"}, fire_at=past_iso, timer_id="r-past")
    cfg = config.load(store)
    due, _, _ = loops.select_due_with_snapshot(store, cfg, sched_now=datetime.now(UTC))
    assert [d.loop.name for d in due] == ["sink"]

    # Cancel future timer.
    assert c.json(["timers", "cancel", "r-1"])["cancelled"] is True
    assert c.json(["timers", "list"])["count"] == 0

    # Ensure prune never deletes timers.json or intents.json.
    intents.propose_intent(store, "mail.send", "Send hello", data={"to": "a@example.com"})
    pruned = state.prune_state(store)
    assert "timers" not in pruned["pruned"]["states"]
    assert "intents" not in pruned["pruned"]["states"]
    assert (store.root / ".bf" / "state" / "timers.json").is_file()
    assert (store.root / ".bf" / "state" / "intents.json").is_file()


def test_declarative_gate_inheritance_opt_out_and_changed_refs(tmp_path: Path) -> None:
    py = sys.executable
    store = make_brain(
        tmp_path,
        "gate-brain",
        yaml_extra=(
            "groups:\n"
            "  gated:\n"
            f"    gate: [{py!r}, routines/gate.py]\n"
            "    gate_timeout: 30s\n"
            "loops:\n"
            "  skip-me:\n"
            "    group: gated\n"
            "    env: {GATE_RC: '10'}\n"
            f"    run: [{py!r}, routines/run.py]\n"
            "  defer-me:\n"
            "    group: gated\n"
            "    env: {GATE_RC: '75'}\n"
            f"    run: [{py!r}, routines/run.py]\n"
            "  pass-pipe:\n"
            "    group: gated\n"
            "    env: {GATE_RC: '0', GATE_OUT: 'filtered'}\n"
            f"    run: [{py!r}, routines/run.py]\n"
            "  pass-orig:\n"
            "    group: gated\n"
            "    env: {GATE_RC: '0'}\n"
            "    when:\n      event: records.ingested\n"
            f"    run: [{py!r}, routines/run.py]\n"
            "  no-gate:\n"
            "    group: gated\n"
            "    gate: false\n"
            f"    run: [{py!r}, routines/run.py]\n"
        ),
    )
    store.write(
        "routines/gate.py",
        b"import os, sys\nout = os.environ.get('GATE_OUT', '')\nif out:\n    sys.stdout.write(out)\nraise SystemExit(int(os.environ.get('GATE_RC', '0')))\n",
    )
    store.write(
        "routines/run.py",
        b"import json, os, pathlib, sys\np = pathlib.Path(os.environ['BF_STATE'], 'seen.json')\np.parent.mkdir(parents=True, exist_ok=True)\np.write_text(json.dumps({'stdin': sys.stdin.read(), 'changed': os.environ.get('BF_CHANGED_REFS')}), encoding='utf-8')\n",
    )
    cfg = config.load(store)
    assert cfg.loops["no-gate"].gate == ()

    # Dry-run includes gate_argv for gated loops only.
    dry = loop_exec.execute_one_loop(store, loop_exec.DueItem(cfg.loops["pass-pipe"], "manual", (), 0), dry_run=True)
    assert dry["gate_argv"][1].endswith("routines/gate.py")
    dry_ng = loop_exec.execute_one_loop(store, loop_exec.DueItem(cfg.loops["no-gate"], "manual", (), 0), dry_run=True)
    assert "gate_argv" not in dry_ng

    r_skip = loop_exec.execute_one_loop(store, loop_exec.DueItem(cfg.loops["skip-me"], "manual", (), 0))
    assert r_skip["status"] == "skipped"
    assert r_skip["exit_code"] == 10
    assert not (store.root / ".bf" / "state" / "skip-me" / "seen.json").exists()

    r_def = loop_exec.execute_one_loop(store, loop_exec.DueItem(cfg.loops["defer-me"], "manual", (), 0))
    assert r_def["status"] == "deferred"
    assert r_def["exit_code"] == 75
    assert not (store.root / ".bf" / "state" / "defer-me" / "seen.json").exists()

    r_pipe = loop_exec.execute_one_loop(store, loop_exec.DueItem(cfg.loops["pass-pipe"], "manual", (), 0))
    assert r_pipe["status"] == "ok"
    seen_pipe = json.loads((store.root / ".bf" / "state" / "pass-pipe" / "seen.json").read_text(encoding="utf-8"))
    assert seen_pipe["stdin"] == "filtered"

    ev = {
        "seq": 1,
        "kind": "records.ingested",
        "source": "feed",
        "data": {"added": 1, "updated": 0, "added_refs": ["feed:r1"]},
    }
    r_orig = loop_exec.execute_one_loop(store, loop_exec.DueItem(cfg.loops["pass-orig"], "event", (ev,), 1))
    assert r_orig["status"] == "ok"
    seen_orig = json.loads((store.root / ".bf" / "state" / "pass-orig" / "seen.json").read_text(encoding="utf-8"))
    assert "feed:r1" in seen_orig["stdin"]
    assert json.loads(seen_orig["changed"]) == ["feed:r1"]


def test_intents_lifecycle_view_allowlist_and_sha_guard(tmp_path: Path, run_cli: CliRunner) -> None:
    store = make_brain(
        tmp_path,
        "intents-brain",
        yaml_extra=("views:\n  bot:\n    notes: [concepts]\n    allow_intents: [mail.draft]\n"),
    )
    c = run_cli.bind(store.root)

    # Under active view, only allow_intents kinds may be proposed; approve/reject are blocked.
    p = c.json(
        [
            "--view",
            "bot",
            "intent",
            "propose",
            "mail.draft",
            "--title",
            "Reply Alice",
            "--data",
            '{"to":"a@x.test"}',
            "--dedupe-key",
            "alice-1",
        ]
    )
    assert p["ok"] is True
    assert p["deduped"] is False
    iid = p["intent"]["id"]
    sha = p["intent"]["sha256"]

    # Dedupe returns existing pending intent.
    p2 = c.json(
        [
            "--view",
            "bot",
            "intent",
            "propose",
            "mail.draft",
            "--title",
            "Reply Alice",
            "--data",
            '{"to":"a@x.test"}',
            "--dedupe-key",
            "alice-1",
        ]
    )
    assert p2["deduped"] is True
    assert p2["intent"]["id"] == iid

    # Unlisted intent kind and approve under view fail closed (exit 2).
    c.fail(["--view", "bot", "intent", "propose", "money.send", "--title", "Pay"])
    c.fail(["--view", "bot", "intent", "approve", iid])

    shown = c.json(["intent", "show", iid])
    assert shown["intent"]["sha256"] == sha
    assert "Reply Alice" in c.text(["intent", "show", iid, "-f", "text"])

    # Mismatched sha256 prefix rejected.
    c.fail(["intent", "approve", iid, "--sha256", "0000000"])

    # Matching prefix with --in schedules intent.approved timer.
    app = c.json(["intent", "approve", iid, "--sha256", sha[:8], "--in", "2h", "--reason", "ok"])
    assert app["scheduled"] is True
    assert app["intent"]["status"] == "approved"
    t_list = c.json(["timers", "list", "--kind", "intent.approved"])
    assert t_list["count"] == 1

    # Reject and prune old non-pending intents.
    p3 = c.json(["intent", "propose", "mail.draft", "--title", "Discard"])
    rej = c.json(["intent", "reject", p3["intent"]["id"], "--reason", "nope"])
    assert rej["intent"]["status"] == "rejected"

    # Expiry check (future now marks pending expired).
    p4 = intents.propose_intent(store, "mail.draft", "Short", expires="1m")
    exp_list = intents.list_intents(
        store, "intents-brain", status="expired", now=datetime.now(UTC) + timedelta(minutes=5)
    )
    assert [it["id"] for it in exp_list["items"]] == [p4["intent"]["id"]]

    # Oversized proposal fails closed; oversized approval payload seeded directly fails BEFORE mutating status.
    big_data = {"blob": "x" * (events.MAX_EVENT_LINE - 700)}
    with pytest.raises(models.Error, match="exceeds"):
        intents.propose_intent(store, "mail.draft", "Too big", data=big_data)
    big_ok = intents.propose_intent(store, "mail.draft", "Edge", data={"blob": "small"})
    bid = big_ok["intent"]["id"]
    intents_path = store.root / ".bf" / "state" / "intents.json"
    doc = json.loads(intents_path.read_text(encoding="utf-8"))
    for it in doc["items"]:
        if it["id"] == bid:
            it["data"] = {"blob": "x" * (events.MAX_EVENT_LINE - 400)}
    intents_path.write_bytes(models.encode(doc))
    with pytest.raises(models.Error, match="approval payload exceeds"):
        intents.approve_intent(store, "intents-brain", bid, reason="r" * 256)
    assert intents.show_intent(store, "intents-brain", bid)["intent"]["status"] == "pending"

    pr = intents.prune_intents(store, "intents-brain", older_than="1s", now=datetime.now(UTC) + timedelta(days=1))
    assert pr["removed"] >= 2


def test_kv_ttl_expiry_and_reserved_key(tmp_path: Path, run_cli: CliRunner) -> None:
    store = make_brain(tmp_path, "kv-ttl", yaml_extra="loops:\n  job:\n    run: [echo, ok]\n")
    c = run_cli.bind(store.root)
    c.fail(["state", "kv", "set", "__bf_ttl__", "bad", "--loop", "job"])

    t0 = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    s_res = state.kv_set(store, "token", "abc", loop="job", ttl="10m", now=t0)
    assert s_res["expires_at"] == "2026-12-20T12:10:00Z"

    assert state.kv_get(store, "job", "token", now=t0 + timedelta(minutes=5))["exists"] is True
    kv_path = store.root / ".bf" / "state" / "job" / "kv.json"
    raw_before = kv_path.read_bytes()
    assert state.kv_get(store, "job", "token", now=t0 + timedelta(minutes=15))["exists"] is False
    # get stays strictly read-only.
    assert kv_path.read_bytes() == raw_before

    # Next set lazily prunes expired keys.
    state.kv_set(store, "fresh", "yes", loop="job", now=t0 + timedelta(minutes=15))
    stored = json.loads(kv_path.read_text(encoding="utf-8"))
    assert "token" not in stored
    assert stored["fresh"] == "yes"


# ---------------------------------------------------------------------------
# 6.1: Network grace, wake_settle, network_probe, bf check validation
# ---------------------------------------------------------------------------


def test_watch_network_grace_and_probe_script(tmp_path: Path) -> None:
    py = sys.executable
    store = make_brain(
        tmp_path,
        "net-brain",
        yaml_extra=(
            "watch:\n"
            "  wake_settle: 0\n"
            f"  network_probe: [{py!r}, routines/probe.py]\n"
            "loops:\n"
            f"  online:\n    network: true\n    when: 1h\n    run: [{py!r}, routines/noop.py]\n"
            f"  local:\n    when: 1h\n    run: [{py!r}, routines/noop.py]\n"
        ),
    )
    store.write("routines/probe.py", b"import os, sys\nraise SystemExit(0 if os.environ.get('PATH') else 1)\n")
    store.write("routines/noop.py", b"print('ok')\n")
    cfg = config.load(store)
    assert watch._probe_network_default(store, cfg) is True  # noqa: SLF001

    chk = verify.validate(store, only="loops")
    assert chk["ok"] is True

    # Missing probe script fails bf check.
    write_yaml(
        store,
        "watch:\n  network_probe: [python3, routines/missing-probe.py]\n"
        "loops:\n  bad:\n    gate: [python3, routines/missing-gate.py]\n    run: [echo, hi]\n",
    )
    bad_chk = verify.validate(store, only="loops")
    assert bad_chk["ok"] is False
    probs = "\n".join(bad_chk["problems"])
    assert "missing-probe.py" in probs
    assert "missing-gate.py" in probs

    # Test _filter_network_due transitions and wake_retry preservation without real sockets.
    write_yaml(
        store,
        f"watch:\n  wake_settle: 0\nloops:\n"
        f"  online:\n    network: true\n    when: 1h\n    run: [{py!r}, routines/noop.py]\n"
        f"  local:\n    when: 1h\n    run: [{py!r}, routines/noop.py]\n",
    )
    cfg = config.load(store)
    is_up = [False]
    sup = watch._WatchSupervisor(store, cfg, fmt="jsonl", stop_event=None, color=False, network_check=lambda: is_up[0])  # noqa: SLF001
    due_net = loop_exec.DueItem(cfg.loops["online"], "schedule", (), 0)
    due_loc = loop_exec.DueItem(cfg.loops["local"], "schedule", (), 0)

    kept, held = sup._filter_network_due(cfg, [due_net, due_loc], 1.0, check_now=True)  # noqa: SLF001
    assert [it.loop.name for it in kept] == ["local"]
    assert held == {"online"}
    assert sup.network_offline is True

    is_up[0] = True
    kept2, held2 = sup._filter_network_due(cfg, [due_net, due_loc], 2.0, check_now=True)  # noqa: SLF001
    assert [it.loop.name for it in kept2] == ["online", "local"]
    assert held2 == set()
    assert sup.network_offline is False


# ---------------------------------------------------------------------------
# e: Isolated HOME
# ---------------------------------------------------------------------------


def test_isolated_home_creates_0700_dirs_and_strips_xdg_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/1000")
    store = make_brain(
        tmp_path,
        "iso-home",
        yaml_extra=(f"loops:\n  bot:\n    home: isolated\n    run: [{sys.executable!r}, routines/check.py]\n"),
    )
    store.write(
        "routines/check.py",
        b"import json, os, pathlib\npathlib.Path(os.environ['BF_STATE'], 'env.json').write_text(json.dumps({k: os.environ.get(k) for k in ('HOME','XDG_CONFIG_HOME','XDG_CACHE_HOME','XDG_DATA_HOME','XDG_STATE_HOME','XDG_RUNTIME_DIR')}), encoding='utf-8')\n",
    )
    cfg = config.load(store)
    argv, env, _, _ = proc.prepare_unit(
        store, "bot", cfg.loops["bot"].run, "r1", "2026-12-20T12:00:00Z", unit_home="isolated"
    )
    expected_home = str(store.root / ".bf" / "state" / "bot" / "home")
    assert argv
    assert env["HOME"] == expected_home
    assert env["XDG_CONFIG_HOME"] == f"{expected_home}/.config"
    assert env["XDG_CACHE_HOME"] == f"{expected_home}/.cache"
    assert env["XDG_DATA_HOME"] == f"{expected_home}/.local/share"
    assert env["XDG_STATE_HOME"] == f"{expected_home}/.local/state"
    assert "XDG_RUNTIME_DIR" not in env
    for rel in ("", ".config", ".cache", ".local/share", ".local/state"):
        p = Path(expected_home) / rel if rel else Path(expected_home)
        assert stat.S_IMODE(p.stat().st_mode) == 0o700

    res = loop_exec.execute_one_loop(store, loop_exec.DueItem(cfg.loops["bot"], "manual", (), 0))
    assert res["status"] == "ok"
    seen = json.loads((store.root / ".bf" / "state" / "bot" / "env.json").read_text(encoding="utf-8"))
    assert seen["HOME"] == expected_home
    assert seen["XDG_RUNTIME_DIR"] is None


# ---------------------------------------------------------------------------
# d: Token-lean defaults (status --loops, events exclude notes.built, read --budget)
# ---------------------------------------------------------------------------


def test_token_lean_status_events_and_read_budget(tmp_path: Path, run_cli: CliRunner) -> None:
    store = make_brain(
        tmp_path,
        "lean-brain",
        yaml_extra="loops:\n  sync:\n    description: Long verbose description for sync.\n    run: [echo, ok]\n",
    )
    write_note(store, "concepts/short.md", "# Short\nBrief note.\n")
    write_note(store, "concepts/long.md", "# Long\n" + ("Detailed paragraph line.\n" * 80))
    engine.build(store)
    state.save_unit_state(
        store,
        {
            **state.default_unit_state("sync"),
            "status": "ok",
            "runs": 12,
            "skips": 3,
            "duration_ms": 420,
            "last_success": "2026-12-20T12:00:00Z",
        },
    )
    c = run_cli.bind(store.root)

    compact_txt = c.text(["status", "--loops", "-f", "text"])
    assert "runs=12" in compact_txt
    assert "skips=3" in compact_txt
    assert "420ms" in compact_txt
    assert "Long verbose description" not in compact_txt
    verbose_txt = c.text(["status", "--loops", "-v", "-f", "text"])
    assert "Long verbose description" in verbose_txt

    # events hides notes.built by default in CLI with footer hint.
    events.append_event(store, "custom.ping", "bf", {"id": "p1"})
    ev_json = c.json(["events"])
    assert [e["kind"] for e in ev_json["items"]] == ["custom.ping"]
    assert ev_json["excluded_events"] >= 1
    ev_txt = c.text(["events", "-f", "text"])
    assert "excluding" in ev_txt
    assert "--all-kinds" in ev_txt
    ev_all = c.json(["events", "--all-kinds"])
    assert any(e["kind"] == "notes.built" for e in ev_all["items"])
    ev_excl = c.json(["events", "--exclude-kind", "custom.ping"])
    assert all(e["kind"] != "custom.ping" for e in ev_excl["items"])

    # read --budget keeps short note intact while capping long note fairly.
    budget_txt = c.text(["read", "concepts/short.md", "concepts/long.md", "--budget", "900", "-f", "text"])
    assert "Brief note." in budget_txt
    assert len(budget_txt.encode("utf-8")) <= 950
    c.fail(["read", "concepts/short.md", "concepts/long.md", "--budget", "900", "-f", "json"])
    c.fail(["read", "concepts/short.md", "concepts/long.md", "--budget", "900", "--max-bytes", "300", "-f", "text"])


def test_timers_validation_corruption_dry_run_and_bounds(tmp_path: Path) -> None:
    store = make_brain(tmp_path, "timers-edge")
    now = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)

    # resolve_fire_at date normalization and mutual exclusion.
    assert timers.resolve_fire_at(at="2026-12-30", now=now) == "2026-12-30T00:00:00Z"
    assert timers.resolve_fire_at(in_dur="10m", now=now) == "2026-12-23T12:10:00Z"
    with pytest.raises(models.InputError, match="exactly one"):
        timers.resolve_fire_at(now=now)
    with pytest.raises(models.InputError, match="exactly one"):
        timers.resolve_fire_at(at="2026-12-30", in_dur="5m", now=now)

    # Empty store edge cases.
    assert timers.flush_due(store, now=now) == []
    assert timers.next_fire_delay(store, now) is None

    # Input validation on source, kind, dedupe, and timer_id.
    with pytest.raises(models.InputError, match="--source"):
        timers.schedule_timer(store, "reminder.due", "BAD_SRC", {}, fire_at="2026-12-30T00:00:00Z", now=now)
    with pytest.raises(models.InputError, match="event kind"):
        timers.schedule_timer(store, "BAD KIND", "bf", {}, fire_at="2026-12-30T00:00:00Z", now=now)
    with pytest.raises(models.InputError, match="--dedupe"):
        timers.schedule_timer(store, "reminder.due", "bf", {}, fire_at="2026-12-30T00:00:00Z", dedupe=True, now=now)
    with pytest.raises(models.InputError, match="timer id"):
        timers.schedule_timer(
            store, "reminder.due", "bf", {}, fire_at="2026-12-30T00:00:00Z", timer_id="bad id!", now=now
        )

    # Dry-run schedule leaves no timers persisted.
    preview = timers.schedule_timer(
        store, "reminder.due", "bf", {"id": "d1"}, fire_at="2026-12-30", timer_id="t-dry", dry_run=True, now=now
    )
    assert preview["fire_at"] == "2026-12-30T00:00:00Z"
    assert timers.list_timers(store, "timers-edge")["count"] == 0

    # List filters, validation, truncation, and cancel dry-run / missing paths.
    timers.schedule_timer(
        store, "alpha.due", "bf", {"id": "1"}, fire_at="2026-12-23T12:00:00Z", timer_id="t-1", now=now
    )
    timers.schedule_timer(
        store, "beta.due", "src-b", {"id": "2"}, fire_at="2026-12-23T13:00:00Z", timer_id="t-2", now=now
    )
    with pytest.raises(models.InputError, match="--kind"):
        timers.list_timers(store, "timers-edge", kind="BAD")
    with pytest.raises(models.InputError, match="--source"):
        timers.list_timers(store, "timers-edge", source="BAD")
    trunc = timers.list_timers(store, "timers-edge", limit=1)
    assert (trunc["count"], trunc["total"], trunc["truncated"]) == (1, 2, True)
    assert timers.list_timers(store, "timers-edge", source="src-b")["count"] == 1
    assert timers.next_fire_delay(store, now) == 0.5

    assert timers.cancel_timer(store, "timers-edge", "t-1", dry_run=True)["cancelled"] is True
    assert timers.cancel_timer(store, "timers-edge", "missing-id", dry_run=True)["cancelled"] is False
    assert timers.cancel_timer(store, "timers-edge", "missing-id")["cancelled"] is False

    # Corrupt timers.json fails closed on read/list while next_fire_delay degrades to None.
    st_dir = events.state_dir(store, create=True)
    st_dir.write(timers.TIMERS_FILE, b'{"version":1,"items":null}', mode=0o600)
    assert timers.list_timers(store, "timers-edge")["count"] == 0

    st_dir.write(timers.TIMERS_FILE, b"[]", mode=0o600)
    with pytest.raises(models.Error, match="expected a JSON object"):
        timers.list_timers(store, "timers-edge")
    assert timers.next_fire_delay(store, now) is None

    st_dir.write(timers.TIMERS_FILE, b'{"version":1,"items":[]}', mode=0o600)
    with pytest.raises(models.Error, match="items must be a JSON object"):
        timers.list_timers(store, "timers-edge")


def test_intents_validation_corruption_dry_run_and_prune_guards(tmp_path: Path) -> None:
    store = make_brain(tmp_path, "intents-edge")
    now = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)

    # Validation guards on propose.
    with pytest.raises(models.InputError, match="intent kind"):
        intents.propose_intent(store, "BAD KIND", "Title", now=now)
    with pytest.raises(models.InputError, match="--source"):
        intents.propose_intent(store, "mail.send", "Title", source="BAD_SRC", now=now)
    with pytest.raises(models.InputError, match="--title"):
        intents.propose_intent(store, "mail.send", "   ", now=now)
    with pytest.raises(models.InputError, match="at most one"):
        intents.propose_intent(store, "mail.send", "Title", at="2026-12-30", in_dur="1h", now=now)

    # Dry-run propose preserves empty store.
    dry_prop = intents.propose_intent(
        store, "mail.send", "Dry mail", at="2026-12-24T10:00:00Z", dedupe_key="k1", dry_run=True, now=now
    )
    assert (dry_prop["dry_run"], dry_prop["intent"]["id"]) == (True, "dry-run")
    assert dry_prop["intent"]["not_before"] == "2026-12-24T10:00:00Z"
    assert intents.list_intents(store, "intents-edge", status="all", now=now)["count"] == 0

    # Propose two intents to exercise list, show, dry-run approve/reject, and validation guards.
    p1 = intents.propose_intent(store, "mail.send", "Send 1", data={"to": "a@example.com"}, expires="1h", now=now)
    p2 = intents.propose_intent(store, "ticket.open", "Open 2", data={"id": "t2"}, expires="7d", now=now)
    id1, sha1 = str(p1["intent"]["id"]), str(p1["intent"]["sha256"])
    id2 = str(p2["intent"]["id"])

    with pytest.raises(models.InputError, match="--status"):
        intents.list_intents(store, "intents-edge", status="bogus", now=now)
    with pytest.raises(models.InputError, match="--kind"):
        intents.list_intents(store, "intents-edge", kind="BAD", now=now)
    assert intents.list_intents(store, "intents-edge", kind="ticket.open", now=now)["count"] == 1
    trunc = intents.list_intents(store, "intents-edge", status="all", limit=1, now=now)
    assert (trunc["count"], trunc["total"], trunc["truncated"]) == (1, 2, True)

    with pytest.raises(models.InputError, match="positive integer"):
        intents.show_intent(store, "intents-edge", "0", now=now)
    with pytest.raises(models.Error, match="not found"):
        intents.show_intent(store, "intents-edge", "999", now=now)

    # Approve validation + dry-run guards.
    with pytest.raises(models.InputError, match="at most one"):
        intents.approve_intent(store, "intents-edge", id1, at="2026-12-24", in_dur="1h", now=now)
    with pytest.raises(models.Error, match="not found"):
        intents.approve_intent(store, "intents-edge", "999", dry_run=True, now=now)
    with pytest.raises(models.Error, match="not found"):
        intents.approve_intent(store, "intents-edge", "999", now=now)
    with pytest.raises(models.InputError, match="7 to 64"):
        intents.approve_intent(store, "intents-edge", id1, sha256_prefix="abc", dry_run=True, now=now)
    with pytest.raises(models.InputError, match="does not match"):
        intents.approve_intent(store, "intents-edge", id1, sha256_prefix="0000000", dry_run=True, now=now)
    dry_app = intents.approve_intent(
        store, "intents-edge", id1, sha256_prefix=sha1[:12], in_dur="2h", dry_run=True, now=now
    )
    assert (dry_app["dry_run"], dry_app["scheduled"]) == (True, True)

    # Expired intent cannot be approved or rejected.
    later = now + timedelta(hours=2)
    with pytest.raises(models.InputError, match="expired"):
        intents.approve_intent(store, "intents-edge", id1, now=later)
    with pytest.raises(models.InputError, match="expired"):
        intents.reject_intent(store, "intents-edge", id1, dry_run=True, now=later)
    with pytest.raises(models.InputError, match="expired"):
        intents.reject_intent(store, "intents-edge", id1, now=later)

    # Reject dry-run, missing ID, and actual rejection.
    with pytest.raises(models.Error, match="not found"):
        intents.reject_intent(store, "intents-edge", "999", dry_run=True, now=now)
    with pytest.raises(models.Error, match="not found"):
        intents.reject_intent(store, "intents-edge", "999", now=now)
    assert intents.reject_intent(store, "intents-edge", id2, dry_run=True, now=now)["dry_run"] is True
    rej = intents.reject_intent(store, "intents-edge", id2, reason="no longer needed", now=now)
    assert rej["intent"]["status"] == "rejected"

    # Prune dry-run vs non-dry-run removes old non-pending intents while keeping pending ones.
    p3 = intents.propose_intent(store, "mail.send", "Keep pending", expires="90d", now=now)
    id3 = str(p3["intent"]["id"])
    future = now + timedelta(days=40)
    assert intents.prune_intents(store, "intents-edge", older_than="30d", dry_run=True, now=future)["removed"] == 2
    assert intents.prune_intents(store, "intents-edge", older_than="30d", now=now)["removed"] == 0
    assert intents.prune_intents(store, "intents-edge", older_than="30d", now=future)["removed"] == 2
    remaining = intents.list_intents(store, "intents-edge", status="all", now=future)
    assert [it["id"] for it in remaining["items"]] == [id3]

    # Corrupt intents.json fails closed.
    st_dir = events.state_dir(store, create=True)
    st_dir.write(intents.INTENTS_FILE, b"[]", mode=0o600)
    with pytest.raises(models.Error, match="expected a JSON object"):
        intents.list_intents(store, "intents-edge", now=now)
    st_dir.write(intents.INTENTS_FILE, b'{"version":1,"next_id":0,"items":[]}', mode=0o600)
    with pytest.raises(models.Error, match="invalid next_id"):
        intents.list_intents(store, "intents-edge", now=now)
    st_dir.write(intents.INTENTS_FILE, b'{"version":1,"next_id":1,"items":{}}', mode=0o600)
    with pytest.raises(models.Error, match="items must be a JSON array"):
        intents.list_intents(store, "intents-edge", now=now)
