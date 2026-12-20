"""Tests for bf.yaml v22: group, view, exit 10/75 with overdue guard, pool active_hours, and bf review --due."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from bf import config, daemon, events, loop_exec, loops, models, render, render_text, review, state, status
from bf.storage import Store


def _write_brain(root: Path, yaml_body: str) -> Store:
    root.mkdir(parents=True, exist_ok=True)
    (root / "bf.yaml").write_text(f"version: 22\nname: demo\ntimezone: UTC\n{yaml_body}", encoding="utf-8")
    return Store(root)


def _run_cli(
    brain: Path, *args: str, stdin_data: bytes | None = None, env_extra: dict[str, str] | None = None
) -> tuple[int, str, str]:
    env = {**os.environ, "BF_BRAIN": str(brain), **(env_extra or {})}
    env.pop("BF_VIEW", None)
    if env_extra and "BF_VIEW" in env_extra:
        env["BF_VIEW"] = env_extra["BF_VIEW"]
    proc = subprocess.run(  # noqa: S603
        [sys.executable, "-m", "bf", *args],
        input=stdin_data,
        capture_output=True,
        env=env,
        timeout=30,
        check=False,
    )
    return proc.returncode, proc.stdout.decode("utf-8"), proc.stderr.decode("utf-8")


# ---------------------------------------------------------------------------
# 1. Format version 22 & CLI help exit codes
# ---------------------------------------------------------------------------


def test_format_version_22_rejects_v21(tmp_path: Path) -> None:
    assert models.FORMAT == 22
    (tmp_path / "bf.yaml").write_text("version: 21\nname: old\n", encoding="utf-8")
    with pytest.raises(models.FormatError, match="version: 22"):
        config.load(Store(tmp_path))


def test_cli_help_distinguishes_loop_exit_codes(tmp_path: Path) -> None:
    rc, out, _ = _run_cli(tmp_path, "--help")
    assert rc == 0
    assert "loop scripts: 10=skipped, 75=deferred" in out


# ---------------------------------------------------------------------------
# 2. Cut features are rejected / absent
# ---------------------------------------------------------------------------


def test_cut_features_absent(tmp_path: Path) -> None:
    bad = tmp_path / "bad_daemon"
    _write_brain(
        bad,
        """
loops:
  d:
    mode: daemon
    when:
      event: ping.ev
    run: [python3, -c, "pass"]
""",
    )
    with pytest.raises(models.Error):
        config.load(Store(bad))

    _write_brain(tmp_path, "loops: {}\n")
    assert _run_cli(tmp_path, "emit", "a.b", "--to", "x")[0] == 2
    assert _run_cli(tmp_path, "events", "--to", "x")[0] == 2
    assert _run_cli(tmp_path, "state", "keys", "x")[0] == 2
    assert _run_cli(tmp_path, "state", "get", "x", "k")[0] == 2
    assert _run_cli(tmp_path, "state", "set", "x", "k", "--value", "{}")[0] == 2
    assert _run_cli(tmp_path, "state", "delete", "x", "k")[0] == 2


# ---------------------------------------------------------------------------
# 3. loops.<name>.group
# ---------------------------------------------------------------------------


def test_loop_group_run_and_status(tmp_path: Path) -> None:
    s1 = tmp_path / "s1.py"
    s1.write_text('import sys\nprint("ok")\n', encoding="utf-8")
    s_fail = tmp_path / "s_fail.py"
    s_fail.write_text("import sys; sys.exit(1)\n", encoding="utf-8")
    store = _write_brain(
        tmp_path,
        """
loops:
  a1:
    group: agent
    when: 1h
    run: [python3, s1.py]
  a2:
    group: agent
    when: 1h
    run: [python3, s_fail.py]
  sen:
    group: sensor
    when: 1h
    run: [python3, s1.py]
  untagged:
    run: [python3, s1.py]
""",
    )
    cfg = config.load(store)
    assert cfg.loops["a1"].group == "agent"
    assert cfg.loops["untagged"].group == ""

    rc, out, _ = _run_cli(tmp_path, "run", "--group", "agent", "--due")
    assert rc == 1
    assert sorted(r["loop"] for r in json.loads(out)["results"]) == ["a1", "a2"]

    rc, out, _ = _run_cli(tmp_path, "run", "--group", "agent", "--failed")
    assert rc == 1
    assert [r["loop"] for r in json.loads(out)["results"]] == ["a2"]

    rc, out, _ = _run_cli(tmp_path, "run", "--group", "sensor")
    assert rc == 0
    assert [r["loop"] for r in json.loads(out)["results"]] == ["sen"]

    rc, out, _ = _run_cli(tmp_path, "status", "--loops", "--group", "agent")
    assert rc == 0
    st_doc = json.loads(out)
    assert sorted(st_doc["loops"]) == ["a1", "a2"]
    assert st_doc["loops"]["a1"]["group"] == "agent"

    assert _run_cli(tmp_path, "run", "--group", "agent", "--all")[0] == 2
    assert _run_cli(tmp_path, "run", "--group", "agent", "a1")[0] == 2
    assert _run_cli(tmp_path, "run", "--group", "nope")[0] == 2
    assert _run_cli(tmp_path, "status", "--group", "agent")[0] == 2


# ---------------------------------------------------------------------------
# 4. loops.<name>.view
# ---------------------------------------------------------------------------


def test_loop_view_cross_ref_and_injection(tmp_path: Path) -> None:
    (tmp_path / "concepts").mkdir(parents=True)
    (tmp_path / "concepts" / "pub.md").write_text(
        "---\ntype: concept\nstatus: stable\ndescription: pub\n---\n# Pub\nvisible\n", encoding="utf-8"
    )
    (tmp_path / "concepts" / "priv.md").write_text(
        "---\ntype: concept\nstatus: stable\ndescription: priv\n---\n# Priv\nsecret\n", encoding="utf-8"
    )
    bad = tmp_path / "bad"
    _write_brain(
        bad,
        """
loops:
  a1:
    view: missing-view
    run: [python3, -c, "pass"]
""",
    )
    with pytest.raises(models.Error, match="missing-view"):
        config.load(Store(bad))

    worker = tmp_path / "worker.py"
    worker.write_text(
        """
import json, os, subprocess, sys
view = os.environ.get("BF_VIEW", "")
assert view == "ops", f"unexpected BF_VIEW={view!r}"
ok_r = subprocess.run([sys.executable, "-m", "bf", "read", "concepts/pub.md"], capture_output=True, text=True)
assert ok_r.returncode == 0, ok_r.stderr
no_r = subprocess.run([sys.executable, "-m", "bf", "read", "concepts/priv.md"], capture_output=True, text=True)
assert no_r.returncode != 0
ov_r = subprocess.run([sys.executable, "-m", "bf", "read", "concepts/priv.md", "--view", "other"], capture_output=True, text=True)
assert ov_r.returncode == 2
print(json.dumps({"view": view}))
""",
        encoding="utf-8",
    )
    store = _write_brain(
        tmp_path,
        f"""
views:
  ops:
    notes: [concepts/pub.md]
  other:
    notes: [concepts/priv.md]
loops:
  ops-agent:
    group: agent
    view: ops
    run: [{sys.executable}, worker.py]
""",
    )
    assert _run_cli(tmp_path, "build")[0] == 0

    rc, dry_out, _ = _run_cli(tmp_path, "run", "ops-agent", "--dry-run")
    assert rc == 0
    dry_res = json.loads(dry_out)["results"][0]
    assert dry_res["view"] == "ops"
    assert dry_res["group"] == "agent"
    assert "BF_VIEW" in dry_res["env_keys"]

    st_sum = status.status_summary(store, include_loops=True)
    assert st_sum["loops"]["ops-agent"]["view"] == "ops"

    rc, run_out, run_err = _run_cli(tmp_path, "run", "ops-agent")
    assert rc == 0, f"{run_out}\n{run_err}"
    assert json.loads(run_out)["results"][0]["status"] == "ok"


# ---------------------------------------------------------------------------
# 5. Exit codes 10 (skipped) and 75 (deferred) + overdue guard
# ---------------------------------------------------------------------------


def test_exit_10_skipped_advances_cursor_without_last_change(tmp_path: Path) -> None:
    skip_py = tmp_path / "skip.py"
    skip_py.write_text('import sys\nprint("{\\"id\\":\\"should-not-ingest\\"}")\nsys.exit(10)\n', encoding="utf-8")
    store = _write_brain(
        tmp_path,
        f"""
loops:
  gated:
    group: agent
    when:
      - every: 1h
      - event: ping.ev
    ingest: upsert
    run: [{sys.executable}, {skip_py}]
""",
    )
    t0 = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)
    ev, _ = events.append_event(store, "ping.ev", "src", {"id": "p1"}, now=t0)
    res = loops.run_loops(store, due_only=True, now=t0)
    assert res["ok"] is True
    row = res["results"][0]
    assert row["status"] == "skipped"
    assert row["exit_code"] == 10

    st_doc = state.read_unit_state(store, "gated")
    assert st_doc is not None
    assert st_doc["status"] == "ok"
    assert st_doc["consecutive_failures"] == 0
    assert st_doc["failures"] == 0
    assert st_doc["last_change"] == ""
    assert st_doc["last_success"] != ""
    assert st_doc["deferred_since"] == ""
    assert st_doc["event_seq"] == ev["seq"]
    assert not (tmp_path / "memories" / "gated.jsonl").exists()
    log_txt = (tmp_path / "logs" / "gated.jsonl").read_text(encoding="utf-8")
    assert "loop.skipped" in log_txt
    evs, _ = events.read_events(store)
    assert not any(e["kind"] == "loop.failed" for e in evs)


def test_exit_75_deferred_holds_watermarks_and_overdue_guard(tmp_path: Path) -> None:
    defer_py = tmp_path / "defer.py"
    defer_py.write_text('import sys\nsys.stderr.write("offline: URLError\\n")\nsys.exit(75)\n', encoding="utf-8")
    ok_py = tmp_path / "ok.py"
    ok_py.write_text("import sys; sys.exit(10)\n", encoding="utf-8")
    store = _write_brain(
        tmp_path,
        f"""
loops:
  net:
    when:
      - every: 1h
      - event: ping.ev
    run: [{sys.executable}, defer.py]
  ev-only:
    when:
      - event: ping.ev
    run: [{sys.executable}, defer.py]
""",
    )
    t0 = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)
    events.append_event(store, "ping.ev", "src", {"id": "p1"}, now=t0)
    for _ in range(4):
        item = loop_exec.DueItem(config.load(store).loops["net"], "event", (), 1)
        row = loop_exec.execute_one_loop(store, item, now=t0)
        assert row["status"] == "deferred"
        assert row["exit_code"] == 75

    st_doc = state.read_unit_state(store, "net")
    assert st_doc is not None
    assert st_doc["status"] == "deferred"
    assert st_doc["failures"] == 0
    assert st_doc["consecutive_failures"] == 0
    assert st_doc["dead_lettered"] == 0
    assert st_doc["event_seq"] == 0
    assert st_doc["last_success"] == ""
    assert st_doc["deferred_since"] == models.now_utc(t0)

    # Fresh deferred: ok=True, zero attention
    st_fresh = status.status_summary(store, include_loops=True, now=t0 + timedelta(minutes=30))
    assert st_fresh["ok"] is True
    assert st_fresh["attention"] == []
    assert st_fresh["loops"]["net"]["status"] == "deferred"
    assert "deferred" in render.format_status_text(st_fresh)

    # Prolonged deferred on scheduled loop with NO prior last_success (>= max(3*1h, 1h+1h) = 3h): overdue!
    st_late = status.status_summary(store, include_loops=True, now=t0 + timedelta(hours=3, minutes=1))
    assert st_late["ok"] is False
    att_net = [a for a in st_late["attention"] if a["name"] == "net"]
    assert len(att_net) == 1
    assert att_net[0]["reason"] == "overdue"
    assert att_net[0]["status"] == "deferred"
    assert "URLError" in att_net[0]["error"]

    # Event-only deferred: fresh <24h ok, >=24h overdue
    ev_item = loop_exec.DueItem(config.load(store).loops["ev-only"], "event", (), 1)
    loop_exec.execute_one_loop(store, ev_item, now=t0)
    st_ev_fresh = status.status_summary(store, include_loops=True, now=t0 + timedelta(hours=2))
    assert not any(a["name"] == "ev-only" for a in st_ev_fresh["attention"])
    st_ev_late = status.status_summary(store, include_loops=True, now=t0 + timedelta(hours=24, minutes=1))
    att_ev = [a for a in st_ev_late["attention"] if a["name"] == "ev-only"]
    assert len(att_ev) == 1
    assert att_ev[0]["reason"] == "overdue"
    assert att_ev[0]["status"] == "deferred"

    # Recovery via exit 10 clears deferred_since
    _write_brain(
        tmp_path,
        f"""
loops:
  net:
    when:
      - every: 1h
      - event: ping.ev
    run: [{sys.executable}, ok.py]
""",
    )
    ok_item = loop_exec.DueItem(config.load(store).loops["net"], "schedule", (), 0)
    assert loop_exec.execute_one_loop(store, ok_item, now=t0 + timedelta(hours=4))["status"] == "skipped"
    st_after = state.read_unit_state(store, "net")
    assert st_after is not None
    assert st_after["status"] == "ok"
    assert st_after["deferred_since"] == ""

    # No loop.failed event emitted during deferral
    evs, _ = events.read_events(store)
    assert not any(e["kind"] == "loop.failed" for e in evs)


def test_daemon_exit_75_records_deferred_and_overdue_guard(tmp_path: Path) -> None:
    d_py = tmp_path / "d.py"
    d_py.write_text('import sys\nsys.stderr.write("URLError\\n")\nsys.exit(75)\n', encoding="utf-8")
    store = _write_brain(
        tmp_path,
        f"""
loops:
  stream:
    mode: daemon
    run: [{sys.executable}, d.py]
    emit: loop.message
""",
    )
    notified: list[tuple[str, dict]] = []
    stop_ev = threading.Event()
    wake_ev = threading.Event()

    def _on_ev(kind: str, payload: dict) -> None:
        notified.append((kind, payload))
        if payload.get("state") == "deferred":
            stop_ev.set()

    unit = config.load(store).loops["stream"]
    ds = daemon.DaemonStream(store, unit, stop_ev, wake_ev, on_event=_on_ev)
    ds.start()
    ds.thread.join(timeout=10)
    assert not ds.thread.is_alive()
    assert any(p.get("state") == "deferred" and p.get("ok") is True for _, p in notified)
    st_doc = state.read_unit_state(store, "stream")
    assert st_doc is not None
    assert st_doc["status"] == "deferred"
    assert st_doc["deferred_since"] != ""
    t_def = datetime.fromisoformat(st_doc["deferred_since"])
    st_fresh = status.status_summary(store, now=t_def + timedelta(hours=1))
    assert st_fresh["ok"] is True
    st_late = status.status_summary(store, now=t_def + timedelta(hours=6, minutes=1))
    assert st_late["ok"] is False
    assert st_late["attention"][0]["name"] == "stream"
    assert st_late["attention"][0]["reason"] == "overdue"
    assert st_late["attention"][0]["status"] == "deferred"


# ---------------------------------------------------------------------------
# 6. Pool-level active_hours inheritance
# ---------------------------------------------------------------------------


def test_pool_active_hours_inheritance_and_override(tmp_path: Path) -> None:
    store = _write_brain(
        tmp_path,
        """
concurrency:
  default: 2
  sensors:
    workers: 3
    active_hours: "07:00-22:00"
  quiet:
    workers: 1
    active_hours: "08:00-20:00"
loops:
  inherited:
    pool: sensors
    when:
      - every: 1h
      - event: ping.ev
    run: [python3, -c, "pass"]
  overridden:
    pool: sensors
    when:
      - every: 1h
        active_hours: "09:00-18:00"
      - event: ping.ev
        active_hours: "10:00-17:00"
    run: [python3, -c, "pass"]
  unpooled:
    when:
      - every: 1h
      - event: ping.ev
    run: [python3, -c, "pass"]
  daemon-loop:
    mode: daemon
    run: [python3, -c, "pass"]
""",
    )
    cfg = config.load(store)
    assert cfg.loops["inherited"].schedules[0].active_hours == (7 * 60, 22 * 60)
    assert cfg.loops["inherited"].events[0].active_hours == (7 * 60, 22 * 60)
    assert cfg.loops["overridden"].schedules[0].active_hours == (9 * 60, 18 * 60)
    assert cfg.loops["overridden"].events[0].active_hours == (10 * 60, 17 * 60)
    assert cfg.loops["unpooled"].schedules[0].active_hours is None
    assert cfg.loops["unpooled"].events[0].active_hours is None
    assert cfg.loops["daemon-loop"].schedules == ()

    # Pool default applies to default-pool loops when declared as an object
    store_def = _write_brain(
        tmp_path / "defpool",
        """
concurrency:
  default:
    workers: 2
    active_hours: "07:00-22:00"
loops:
  s:
    when: 1h
    run: [python3, -c, "pass"]
""",
    )
    assert config.load(store_def).loops["s"].schedules[0].active_hours == (7 * 60, 22 * 60)

    # Invalid active_hours on pool rejected
    bad = tmp_path / "bad_ah"
    _write_brain(
        bad,
        """
concurrency:
  sensors:
    workers: 2
    active_hours: "25:00-26:00"
loops: {}
""",
    )
    with pytest.raises(models.Error, match="active_hours"):
        config.load(Store(bad))


# ---------------------------------------------------------------------------
# 7. bf review --due [WINDOW]
# ---------------------------------------------------------------------------


def test_review_due_tasks_filtering_formats_and_view(tmp_path: Path) -> None:
    (tmp_path / "projects").mkdir(parents=True)
    (tmp_path / "concepts").mkdir(parents=True)
    (tmp_path / "projects" / "roadmap.md").write_text(
        """---
type: project
status: active
updated: "2026-12-01"
description: Roadmap
---
# Roadmap

## Next actions
- [ ] Overdue item {: due=2026-11-25 category=admin}
- [ ] Soon item {: due=2026-12-05}
- [ ] Far item {: due=2027-02-01}
- [x] Done item {: due=2026-11-20}
- [ ] Undated item
""",
        encoding="utf-8",
    )
    (tmp_path / "projects" / "done-proj.md").write_text(
        """---
type: project
status: done
updated: "2026-12-01"
description: Finished
---
# Finished
- [ ] Should be ignored {: due=2026-12-03}
""",
        encoding="utf-8",
    )
    (tmp_path / "concepts" / "private.md").write_text(
        """---
type: concept
status: stable
updated: "2026-12-01"
description: Private
---
# Private
- [ ] Hidden task {: due=2026-12-02}
""",
        encoding="utf-8",
    )
    store = _write_brain(
        tmp_path,
        """
views:
  pub:
    notes: [projects/roadmap.md]
loops: {}
""",
    )
    assert _run_cli(tmp_path, "build")[0] == 0
    now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)

    # Without --due: unchanged
    res_plain = review.review(store, now=now)
    assert "due_tasks" not in res_plain
    assert "due_tasks=" not in render_text.format_review_text(res_plain)

    # Default 30d window
    res_30 = review.review(store, now=now, due="30d")
    assert res_30["due_window"] == "30d"
    assert res_30["total_tasks_due"] == 3
    assert [t["text"] for t in res_30["due_tasks"]] == ["Overdue item", "Hidden task", "Soon item"]
    assert res_30["due_tasks"][0]["overdue"] is True
    assert res_30["due_tasks"][0]["meta"] == {"category": "admin"}
    assert res_30["due_tasks"][2]["overdue"] is False

    # Window 7d excludes 2026-12-05? No, 12-01 + 7d = 12-08, includes 12-05; window 2d excludes 12-05.
    res_2d = review.review(store, now=now, due="2d")
    assert [t["text"] for t in res_2d["due_tasks"]] == ["Overdue item", "Hidden task"]

    # Window all includes far item
    res_all = review.review(store, now=now, due="all")
    assert [t["text"] for t in res_all["due_tasks"]] == ["Overdue item", "Hidden task", "Soon item", "Far item"]

    # Scoped by --ref and --view
    res_ref = review.review(store, now=now, due="all", refs=["projects/roadmap.md"])
    assert [t["text"] for t in res_ref["due_tasks"]] == ["Overdue item", "Soon item", "Far item"]

    res_view = review.review(store, now=now, due="all", view="pub")
    assert [t["text"] for t in res_view["due_tasks"]] == ["Overdue item", "Soon item", "Far item"]

    # Limit and truncation
    res_lim = review.review(store, now=now, due="all", limit=2)
    assert res_lim["total_tasks_due"] == 4
    assert len(res_lim["due_tasks"]) == 2
    assert res_lim["due_truncated"] is True

    # CLI --due (bare const 30d), -f text, -f jsonl, invalid --due
    rc, txt_out, _ = _run_cli(tmp_path, "review", "--due", "all", "-f", "text")
    assert rc == 0
    assert "due_tasks=4" in txt_out
    assert "DUE" in txt_out
    assert "Overdue item" in txt_out

    rc, jl_out, _ = _run_cli(tmp_path, "review", "--due", "all", "-f", "jsonl")
    assert rc == 0
    jl_rows = [json.loads(ln) for ln in jl_out.splitlines() if ln.strip()]
    assert len(jl_rows) == 4
    assert jl_rows[0]["due"] == "2026-11-25"

    assert _run_cli(tmp_path, "review", "--due", "bogus")[0] == 2


# ---------------------------------------------------------------------------
# 8. Named schedules + BF_SCHEDULE
# ---------------------------------------------------------------------------


def test_named_schedules_expose_bf_schedule_and_reject_dups(tmp_path: Path) -> None:
    show_py = tmp_path / "show.py"
    show_py.write_text(
        'import json, os; print(json.dumps({"schedule": os.environ.get("BF_SCHEDULE", "")}))\n',
        encoding="utf-8",
    )
    store = _write_brain(
        tmp_path,
        f"""
loops:
  multi:
    when:
      - cron: "0 8 * * *"
        name: morning
      - cron: "0 13 * * *"
        name: midday
      - every: 1h
    run: [{sys.executable}, show.py]
""",
    )
    cfg = config.load(store)
    assert cfg.loops["multi"].schedules[0].name == "morning"
    assert cfg.loops["multi"].schedules[1].name == "midday"
    assert cfg.loops["multi"].schedules[2].name == ""

    # Fired named schedule exposes BF_SCHEDULE=morning
    morning_sched = cfg.loops["multi"].schedules[0]
    item_named = loop_exec.DueItem(cfg.loops["multi"], "schedule", (), None, (morning_sched,))
    dry_named = loop_exec.execute_one_loop(store, item_named, dry_run=True)
    assert dry_named["schedule"] == "morning"
    assert "BF_SCHEDULE" in dry_named["env_keys"]
    res_named = loop_exec.execute_one_loop(store, item_named, now=datetime(2026, 12, 1, 8, 5, tzinfo=UTC))
    assert res_named["status"] == "ok"
    assert res_named["summary"]["schedule"] == "morning"

    # Fired unnamed schedule exposes canonical key
    unnamed_sched = cfg.loops["multi"].schedules[2]
    item_unnamed = loop_exec.DueItem(cfg.loops["multi"], "schedule", (), None, (unnamed_sched,))
    res_unnamed = loop_exec.execute_one_loop(store, item_unnamed, now=datetime(2026, 12, 1, 9, 5, tzinfo=UTC))
    assert res_unnamed["summary"]["schedule"] == unnamed_sched.raw

    # Duplicate schedule name rejected
    dup = tmp_path / "dup"
    _write_brain(
        dup,
        """
loops:
  bad:
    when:
      - cron: "0 8 * * *"
        name: morning
      - cron: "0 13 * * *"
        name: morning
    run: [python3, -c, "pass"]
""",
    )
    with pytest.raises(models.Error, match="duplicate schedule name"):
        config.load(Store(dup))

    # Invalid schedule name rejected by schema
    bad_name = tmp_path / "bad_name"
    _write_brain(
        bad_name,
        """
loops:
  bad:
    when:
      - cron: "0 8 * * *"
        name: "Bad Name"
    run: [python3, -c, "pass"]
""",
    )
    with pytest.raises(models.Error):
        config.load(Store(bad_name))


# ---------------------------------------------------------------------------
# 9. Event trigger cooldown:
# ---------------------------------------------------------------------------


def test_event_trigger_cooldown_throttles_only_guarded_rule(tmp_path: Path) -> None:
    ok_py = tmp_path / "ok.py"
    ok_py.write_text('print("{\\"ok\\":true}")\n', encoding="utf-8")
    skip_py = tmp_path / "skip.py"
    skip_py.write_text("import sys; sys.exit(10)\n", encoding="utf-8")
    store = _write_brain(
        tmp_path,
        f"""
loops:
  radar:
    when:
      - event: records.ingested
        cooldown: 1h
      - event: loop.message
    run: [{sys.executable}, ok.py]
""",
    )
    cfg = config.load(store)
    assert cfg.loops["radar"].events[0].cooldown == 3600
    assert cfg.loops["radar"].events[1].cooldown == 0

    t0 = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    state.save_unit_state(store, state.default_unit_state("radar", event_seq=0))
    events.append_event(store, "records.ingested", "src", {"id": "e1"}, now=t0)
    due0, _ = loops.select_due_loops(store, cfg, sched_now=t0, now=t0)
    assert [d.loop.name for d in due0] == ["radar"]
    loop_exec.execute_one_loop(store, due0[0], now=t0)

    st0 = state.read_unit_state(store, "radar")
    assert st0 is not None
    assert st0["last_event_ok"] == models.now_utc(t0)

    # New records.ingested 10m later is held by cooldown
    t10 = t0 + timedelta(minutes=10)
    events.append_event(store, "records.ingested", "src", {"id": "e2"}, now=t10)
    due10, _ = loops.select_due_loops(store, cfg, sched_now=t10, now=t10)
    assert due10 == []
    wait_s = loops.next_due_delay(store, cfg, t10, max_wait=7200.0)
    assert 2990 <= wait_s <= 3010

    # Urgent loop.message bypasses records.ingested cooldown
    events.append_event(store, "loop.message", "bot", {"id": "m1"}, now=t10)
    due_urg, _ = loops.select_due_loops(store, cfg, sched_now=t10, now=t10)
    assert [d.loop.name for d in due_urg] == ["radar"]

    # After 61m, records.ingested is due again
    t61 = t0 + timedelta(minutes=61)
    due61, _ = loops.select_due_loops(store, cfg, sched_now=t61, now=t61)
    assert [d.loop.name for d in due61] == ["radar"]

    # Exit 10 (skipped) does NOT advance last_event_ok
    store2 = _write_brain(
        tmp_path / "skip_cd",
        f"""
loops:
  gated:
    when:
      - event: records.ingested
        cooldown: 1h
    run: [{sys.executable}, {skip_py}]
""",
    )
    cfg2 = config.load(store2)
    state.save_unit_state(store2, state.default_unit_state("gated", event_seq=0))
    events.append_event(store2, "records.ingested", "src", {"id": "s1"}, now=t0)
    d_s1, _ = loops.select_due_loops(store2, cfg2, sched_now=t0, now=t0)
    assert loop_exec.execute_one_loop(store2, d_s1[0], now=t0)["status"] == "skipped"
    st_s = state.read_unit_state(store2, "gated")
    assert st_s is not None
    assert st_s["last_event_ok"] == ""
    events.append_event(store2, "records.ingested", "src", {"id": "s2"}, now=t10)
    d_s2, _ = loops.select_due_loops(store2, cfg2, sched_now=t10, now=t10)
    assert [d.loop.name for d in d_s2] == ["gated"]


# ---------------------------------------------------------------------------
# 10. skips counter + deferred_since normalization + reset --errors
# ---------------------------------------------------------------------------


def test_skips_counter_and_deferred_since_normalization_and_reset(tmp_path: Path) -> None:
    skip_py = tmp_path / "skip.py"
    skip_py.write_text("import sys; sys.exit(10)\n", encoding="utf-8")
    def_py = tmp_path / "defer.py"
    def_py.write_text("import sys; sys.exit(75)\n", encoding="utf-8")
    store = _write_brain(
        tmp_path,
        f"""
loops:
  skipper:
    when: 1h
    run: [{sys.executable}, {skip_py}]
  flaky:
    when: 1h
    run: [{sys.executable}, {def_py}]
""",
    )
    cfg = config.load(store)
    t0 = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)
    for dt in (t0, t0 + timedelta(minutes=5)):
        res = loop_exec.execute_one_loop(store, loop_exec.DueItem(cfg.loops["skipper"]), now=dt)
        assert res["status"] == "skipped"

    st_skip = state.load_unit_state(store, "skipper")
    assert st_skip["runs"] == 2
    assert st_skip["skips"] == 2
    assert st_skip["failures"] == 0
    st_sum = status.status_summary(store, include_loops=True, now=t0 + timedelta(minutes=10))
    assert st_sum["loops"]["skipper"]["skips"] == 2
    assert "skips=2" in render_text.format_state_show_text(state.show_loop_state(store, "skipper"))

    # Two consecutive deferred runs preserve FIRST deferred_since across normalization
    loop_exec.execute_one_loop(store, loop_exec.DueItem(cfg.loops["flaky"]), now=t0)
    loop_exec.execute_one_loop(store, loop_exec.DueItem(cfg.loops["flaky"]), now=t0 + timedelta(minutes=15))
    st_flaky = state.load_unit_state(store, "flaky")
    assert st_flaky["status"] == "deferred"
    assert st_flaky["deferred_since"] == models.now_utc(t0)

    # bf state reset --errors clears deferred_since and resets deferred -> idle (or ok if last_success)
    state.reset_loops(store, ["flaky"], errors_only=True, now=t0 + timedelta(minutes=25))
    st_reset = state.load_unit_state(store, "flaky")
    assert st_reset["status"] == "idle"
    assert st_reset["deferred_since"] == ""


# ---------------------------------------------------------------------------
# 11. bf view export <VIEW> <DEST> + views.<name>.exclude_attrs
# ---------------------------------------------------------------------------


def test_view_export_scrubs_private_content_and_enforces_guards(tmp_path: Path) -> None:
    src = tmp_path / "src"
    (src / "concepts").mkdir(parents=True)
    (src / "memories").mkdir(parents=True)
    (src / "concepts" / "shared.md").write_text(
        """---
type: concept
status: stable
description: Shared household note
---
# Household

- Public boiler servicing info
- Private salary note {: scope=private}
- Medical checkup note {: category=sante}

## Private details {#priv scope=private}

Secret bank balance 99999

## Public footer

Always visible footer

```markdown
- Keep literal example {: scope=private}
```
""",
        encoding="utf-8",
    )
    (src / "concepts" / "secret.md").write_text(
        "---\ntype: concept\nstatus: stable\ndescription: Secret\n---\n# Secret\nDo not export\n",
        encoding="utf-8",
    )
    (src / "memories" / "shared-src.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "id": "r1",
                        "source": "shared-src",
                        "kind": "memory",
                        "title": "Public heating reading",
                        "text": "21C in living room",
                        "attributes": {"scope": "foyer"},
                    }
                ),
                json.dumps(
                    {
                        "id": "r2",
                        "source": "shared-src",
                        "kind": "memory",
                        "title": "Private medical record",
                        "text": "Confidential diagnosis",
                        "attributes": {"scope": "private"},
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (src / "memories" / "private-src.jsonl").write_text(
        json.dumps({"id": "p1", "source": "private-src", "kind": "memory", "text": "Only private"}) + "\n",
        encoding="utf-8",
    )
    _write_brain(
        src,
        """
env:
  TOP_SECRET: "1"
brains:
  other: ~/other
views:
  foyer:
    description: Shared household projection
    notes:
      - concepts/shared.md
    sources:
      - shared-src
    exclude_attrs:
      scope: private
      category:
        - sante
loops:
  job:
    run: [python3, -c, "pass"]
""",
    )
    dest = tmp_path / "exported"

    # --dry-run does not create dest
    rc, dry_out, _ = _run_cli(src, "view", "export", "foyer", str(dest), "--dry-run")
    assert rc == 0, dry_out
    dry_doc = json.loads(dry_out)
    assert dry_doc["dry_run"] is True
    assert dry_doc["notes"] == 1
    assert dry_doc["sources"] == 1
    assert not dest.exists()

    # Real export
    rc, exp_out, exp_err = _run_cli(src, "view", "export", "foyer", str(dest))
    assert rc == 0, f"{exp_out}\n{exp_err}"
    exp_doc = json.loads(exp_out)
    assert exp_doc["reused"] is False
    assert (dest / "concepts" / "shared.md").is_file()
    assert not (dest / "concepts" / "secret.md").exists()
    assert (dest / "memories" / "shared-src.jsonl").is_file()
    assert not (dest / "memories" / "private-src.jsonl").exists()
    assert (dest / ".bf" / "cache" / "index.sqlite3").is_file()

    # Minimal standalone bf.yaml (no loops/env/brains)
    exp_yaml = (dest / "bf.yaml").read_text(encoding="utf-8")
    assert "version: 22" in exp_yaml
    assert "TOP_SECRET" not in exp_yaml
    assert "loops:" not in exp_yaml
    assert "brains:" not in exp_yaml

    # Scrubbing accuracy
    shared_txt = (dest / "concepts" / "shared.md").read_text(encoding="utf-8")
    assert "Public boiler servicing info" in shared_txt
    assert "Always visible footer" in shared_txt
    assert "Keep literal example {: scope=private}" in shared_txt
    assert "Private salary note" not in shared_txt
    assert "Medical checkup note" not in shared_txt
    assert "Secret bank balance 99999" not in shared_txt

    # Memory scrubbing accuracy + query verification
    mem_rows = [
        json.loads(ln)
        for ln in (dest / "memories" / "shared-src.jsonl").read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    assert [r["id"] for r in mem_rows] == ["r1"]
    rc, q_pub, _ = _run_cli(dest, "query", "boiler")
    assert rc == 0
    assert len(json.loads(q_pub)["items"]) >= 1
    rc, q_priv, _ = _run_cli(dest, "query", "diagnosis")
    assert rc == 0
    assert json.loads(q_priv)["items"] == []

    # Repeat export is reused=True
    rc, rep_out, _ = _run_cli(src, "view", "export", "foyer", str(dest))
    assert rc == 0
    assert json.loads(rep_out)["reused"] is True

    # --force re-exports
    rc, frc_out, _ = _run_cli(src, "view", "export", "foyer", str(dest), "--force")
    assert rc == 0
    assert json.loads(frc_out)["reused"] is False

    # Text format output works
    rc, txt_out, _ = _run_cli(src, "view", "export", "foyer", str(dest), "-f", "text")
    assert rc == 0
    assert "foyer" in txt_out

    # Modifying note triggers re-export and removing note from view prunes stale file
    (src / "concepts" / "shared.md").write_text(shared_txt.replace("Public boiler", "Updated boiler"), encoding="utf-8")
    rc, upd_out, _ = _run_cli(src, "view", "export", "foyer", str(dest))
    assert rc == 0
    assert json.loads(upd_out)["reused"] is False
    assert "Updated boiler" in (dest / "concepts" / "shared.md").read_text(encoding="utf-8")

    # Export inside .bf/cache/views/foyer is allowed
    in_cache = src / ".bf" / "cache" / "views" / "foyer"
    rc, ic_out, _ = _run_cli(src, "view", "export", "foyer", str(in_cache))
    assert rc == 0, ic_out
    assert (in_cache / "bf.yaml").is_file()

    # Fail-closed guards
    assert _run_cli(src, "view", "export", "foyer", str(dest), env_extra={"BF_VIEW": "foyer"})[0] == 2
    assert _run_cli(src, "view", "export", "missing", str(dest))[0] == 2
    assert _run_cli(src, "view", "export", "foyer", str(src))[0] == 2
    assert _run_cli(src, "view", "export", "foyer", str(src / "concepts"))[0] == 2
    assert _run_cli(src, "view", "export", "foyer", str(src / "memories"))[0] == 2
    unmarked = tmp_path / "unmarked"
    unmarked.mkdir()
    (unmarked / "keep.txt").write_text("user data", encoding="utf-8")
    assert _run_cli(src, "view", "export", "foyer", str(unmarked))[0] != 0
    sym_dest = tmp_path / "sym-dest"
    sym_dest.symlink_to(dest)
    assert _run_cli(src, "view", "export", "foyer", str(sym_dest))[0] != 0
