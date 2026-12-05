"""Regression tests locking v36.0.0 breaking simplifications, bug fixes, and security hardening."""

from __future__ import annotations

import importlib.util
import os
import signal
import sqlite3
import sys
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from bf import (
    cli,
    config,
    daemon,
    engine,
    events,
    index,
    loop_exec,
    loops,
    proc,
    query,
    reader,
    records,
    render,
    render_text,
    review,
    state,
    status,
    storage_fs,
    verify,
    watch,
)
from bf.models import FORMAT, NOTES_FILE, Error
from bf.storage import Store, private_dir


def test_internal_helper_modules_removed() -> None:
    for mod in ("bf.safe_io", "bf.runner", "bf.cli_io"):
        assert importlib.util.find_spec(mod) is None


def test_loop_succeeded_subscription_gating_and_amortized_cursor_flushes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "bus"
    engine.init_brain(root, name="bus")
    st = Store(root)
    # Disabled and unrelated subscribers do NOT cause loop.succeeded emission.
    st.write(
        "bf.yaml",
        (
            f"version: {FORMAT}\nname: bus\nloops:\n"
            f"  producer:\n    run: [{sys.executable!r}, -c, 'print(1)']\n"
            f"  failing:\n    run: [{sys.executable!r}, -c, 'import sys; sys.exit(1)']\n"
            f"  disabled-sub:\n    enabled: false\n    when:\n      event:\n        kind: loop.succeeded\n        source: producer\n    run: [{sys.executable!r}, -c, 'print(1)']\n"
            f"  listener:\n    when:\n      event:\n        kind: custom.match\n    run: [{sys.executable!r}, -c, 'print(1)']\n"
        ).encode(),
    )
    assert loops.run_loops(st, ["producer"])["ok"] is True
    assert loops.run_loops(st, ["failing"])["ok"] is False

    evs, _ = events.read_events(st)
    assert not any(e["kind"] == "loop.succeeded" for e in evs)
    assert any(e["kind"] == "loop.failed" and e["source"] == "failing" for e in evs)
    assert "loop.succeeded" in st.read("logs/producer.jsonl").decode()

    # A self-only wildcard loop does NOT emit loop.succeeded for itself, but DOES enable it for other loops.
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
    evs_self, _ = events.read_events(st)
    assert not any(e["kind"] == "loop.succeeded" and e["source"] == "self-only" for e in evs_self)
    assert loops.run_loops(st, ["producer"])["ok"] is True
    evs_prod, _ = events.read_events(st)
    assert any(e["kind"] == "loop.succeeded" and e["source"] == "producer" for e in evs_prod)

    # Initialize listener cursor at current head, then emit unrelated events below stride.
    now = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)
    cfg = config.load(st)
    loops.select_due_loops(st, cfg, sched_now=now)
    init_seq = state.load_unit_state(st, "listener")["event_seq"]
    state_file = root / ".bf" / "state" / "listener.json"
    mtime_before = state_file.stat().st_mtime_ns

    for i in range(3):
        events.append_event(st, "unrelated.ev", "ext", {"n": i}, now=now)
    due, _ = loops.select_due_loops(st, cfg, sched_now=now)
    assert "listener" not in [it[0].name for it in due]
    assert state.load_unit_state(st, "listener")["event_seq"] == init_seq
    assert state_file.stat().st_mtime_ns == mtime_before

    # Crossing stride flushes cursor cleanly.
    monkeypatch.setattr(loops, "_CURSOR_FLUSH_STRIDE", 3)
    due2, _ = loops.select_due_loops(st, cfg, sched_now=now)
    assert "listener" not in [it[0].name for it in due2]
    assert state.load_unit_state(st, "listener")["event_seq"] == init_seq + 3


def test_ingest_search_exclude_compact_query_and_unused_exclude_warning(tmp_path: Path) -> None:
    root = tmp_path / "ing-excl"
    engine.init_brain(root, name="ing-excl")
    st = Store(root)
    st.write(
        "bf.yaml",
        (
            f"version: {FORMAT}\nname: ing-excl\n"
            "search:\n  exclude: [ghost-feed]\n"
            "loops:\n"
            "  bulk-rss:\n"
            "    ingest:\n"
            "      mode: upsert\n"
            "      search: exclude\n"
            f"    run: [{sys.executable!r}, -c, 'print(\"[]\")']\n"
        ).encode(),
    )
    records.ingest(st, "bulk-rss", b'[{"id":"r1","title":"RSS Item","text":"unique-rss-needle"}]')

    cfg = config.load(st)
    assert cfg.loops["bulk-rss"].search_exclude is True
    assert set(cfg.search_exclude) == {"bulk-rss", "ghost-feed"}
    assert cfg.top_search_exclude == ("ghost-feed",)

    q_default = query.query(st, "unique-rss-needle")
    assert q_default["items"] == []
    assert q_default["excluded_count"] == 2
    assert "excluded_sources" not in q_default

    q_all = query.query(st, "unique-rss-needle", all_sources=True)
    assert [it["ref"] for it in q_all["items"]] == ["bulk-rss:r1"]
    assert "excluded_count" not in q_all

    q_scoped = query.query(st, "unique-rss-needle", scope="bulk-rss")
    assert [it["ref"] for it in q_scoped["items"]] == ["bulk-rss:r1"]

    chk = verify.validate(st)
    assert chk["ok"] is True
    assert any("search.exclude" in p and "ghost-feed" in p for p in chk["problems"])
    assert not any("bulk-rss" in p for p in chk["problems"])


def test_single_event_dedupe_hybrid_init_schedule_prune_last_run_cap_and_wake_manual(tmp_path: Path) -> None:
    root = tmp_path / "loop-edges"
    engine.init_brain(root, name="loop-edges")
    st = Store(root)

    # BF-03: single-event dedupe via emit_output_events returns 0 on duplicate.
    assert events.emit_output_events(st, "src", "ping.ev", b'{"id":"dup-1","n":1}\n') == 1
    assert events.emit_output_events(st, "src", "ping.ev", b'{"id":"dup-1","n":1}\n') == 0

    # BF-04: brand-new hybrid loop initializes event cursor even when schedule fires first.
    st.write(
        "bf.yaml",
        (
            f"version: {FORMAT}\nname: loop-edges\nloops:\n"
            f"  hybrid:\n    when: [1h, {{event: hybrid.go}}]\n    run: [{sys.executable!r}, -c, 'print(1)']\n"
            f"  manual-only:\n    run: [{sys.executable!r}, -c, 'import sys; sys.exit(1)']\n"
            f'  big-out:\n    when: 1h\n    run: [{sys.executable!r}, -c, \'import json; print(json.dumps({{"records": 2, "blob": "x" * 6000}}))\']\n'
        ).encode(),
    )
    cfg = config.load(st)
    now = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
    due, _ = loops.select_due_loops(st, cfg, sched_now=now)
    assert any(it[0].name == "hybrid" and it[1] == "schedule" for it in due)
    assert state.has_unit_state(st, "hybrid") is True
    # Event arriving before hybrid's scheduled run finishes must remain pending after the run.
    pre_seq = state.load_unit_state(st, "hybrid")["event_seq"]
    ev_mid, _ = events.append_event(st, "hybrid.go", "ext", {"id": "m1"}, now=now)
    assert ev_mid["seq"] > pre_seq

    # BF-15: oversized stdout summary is compacted in last_run (<= 4 KiB) keeping operational keys.
    big_res = loops.run_loops(st, ["big-out"], now=now)
    assert big_res["ok"] is True
    big_state = state.load_unit_state(st, "big-out")
    assert big_state["last_run"] == {"records": 2, "truncated": True}

    # BF-05 & BF-19: stale schedule_last keys pruned and pending_events_missed cleared on non-event loop.
    state.mark_unit_state(
        st,
        "big-out",
        schedule_last={"every:3600": "2026-12-05T10:00:00Z", "cron:0 0 * * *": "2026-12-01T00:00:00Z"},
        pending_events_missed=7,
    )
    assert loops.run_loops(st, ["big-out"], now=now)["ok"] is True
    pruned_state = state.load_unit_state(st, "big-out")
    assert "cron:0 0 * * *" not in pruned_state["schedule_last"]
    assert pruned_state["pending_events_missed"] == 0

    # BF-02: watch wake retries skip manual-only failed loops, whereas explicit bf run --failed includes them.
    assert loops.run_loops(st, ["manual-only"], now=now)["ok"] is False
    failed_all, _ = loops.select_failed_loops(st, cfg, sched_now=now, dry_run=False, now=now)
    assert [it[0].name for it in failed_all] == ["manual-only"]
    failed_sched, _ = loops.select_failed_loops(st, cfg, sched_now=now, dry_run=False, now=now, scheduled_only=True)
    assert failed_sched == []


def test_index_v3_auto_vacuum_pread_exact_and_build_sig_drift(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "idx3"
    engine.init_brain(root, name="idx3")
    st = Store(root)

    con = sqlite3.connect(str(root / ".bf" / "cache" / index.INDEX_NAME))
    try:
        assert con.execute("PRAGMA user_version").fetchone()[0] == 3
        assert con.execute("PRAGMA auto_vacuum").fetchone()[0] == 2
        idx_names = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        assert "idx_aliases_alias" not in idx_names
    finally:
        con.close()

    # pread_exact loops across short os.pread returns.
    real_pread = os.pread
    calls = 0

    def _short_pread(fd: int, n: int, off: int) -> bytes:
        nonlocal calls
        calls += 1
        return real_pread(fd, min(n, 7), off)

    monkeypatch.setattr(os, "pread", _short_pread)
    with st.open_for_reads(NOTES_FILE) as (fd, info):
        got = storage_fs.pread_exact(fd, info.st_size, 0)
    assert len(got) == info.st_size
    assert calls > 1
    monkeypatch.undo()

    # Short pread returning EOF raises IndexStaleError -> query falls back cleanly to JSONL scan.
    monkeypatch.setattr(index, "pread_exact", lambda _fd, _n, _off: b"{")
    q_fb = query.query(st, "welcome")
    assert q_fb["engine"] == "scan"
    assert q_fb["index_stale"] is True
    assert q_fb["count"] >= 1
    monkeypatch.undo()

    # BF-14: schema edit triggers build_sig drift in unbuilt_note_dirs / status / query even when notes are untouched.
    cfg = config.load(st)
    assert engine.unbuilt_note_dirs(st, cfg.notes, fast=True, cfg=cfg) == []
    st.write("schemas/concepts.json", b'{"type":"object","properties":{"status":{"type":"string"}}}\n')
    assert engine.unbuilt_note_dirs(st, cfg.notes, fast=True, cfg=cfg) == ["concepts"]
    assert status.status_summary(st)["unbuilt_notes"] == ["concepts"]


def test_review_skips_local_uri_identity_alias_and_unreferenced_excluded_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "rev-opt"
    engine.init_brain(root, name="rev-opt")
    st = Store(root)
    st.write(
        "bf.yaml",
        f"version: {FORMAT}\nname: rev-opt\nsearch:\n  exclude: [noisy]\n".encode(),
    )
    st.write(
        "concepts/alice.md",
        (
            b"---\ntype: concept\nstatus: stable\ncreated: 2026-11-01\nupdated: 2026-11-01\n"
            b"entity: bf:///person:alice\ndescription: Alice profile.\n---\n# Alice\n"
        ),
    )
    engine.build(st)
    records.ingest(
        st,
        "mail",
        b'[{"id":"m1","title":"Mail","updated":"2026-11-10T00:00:00Z","links":["person:alice"]}]',
    )
    records.ingest(
        st,
        "noisy",
        b'[{"id":"n1","title":"Noisy","updated":"2026-11-10T00:00:00Z","links":["concepts/alice.md"]}]',
    )
    # Corrupt/touch noisy on disk to make it stale relative to SQLite; bf review must skip it completely!
    st.write("memories/noisy.jsonl", b'{"id":"n2","source":"noisy","ref":"noisy:n2","kind":"memory","title":"X"}\n')

    scanned: list[str] = []
    real_scan = review._scan_one_memory_source  # noqa: SLF001

    def _spy_scan(*args: Any, **kwargs: Any) -> int:
        scanned.append(str(args[1]))
        return real_scan(*args, **kwargs)

    monkeypatch.setattr(review, "_scan_one_memory_source", _spy_scan)
    rep = review.review(st, now=datetime(2026, 11, 15, tzinfo=UTC))
    assert rep["stale"] == []
    assert "index_stale" not in rep
    assert "noisy" not in scanned


def test_security_hardening_env_path_state_read_sanitization_and_check_perms(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "sec"
    engine.init_brain(root, name="sec")
    st = Store(root)

    # Blocked env keys: UV_*, PIP_*, AWS_CA_BUNDLE, GRPC_DEFAULT_SSL_ROOTS_FILE_PATH.
    for key in ("UV_INDEX_URL", "PIP_INDEX_URL", "AWS_CA_BUNDLE", "GRPC_DEFAULT_SSL_ROOTS_FILE_PATH"):
        st.write("bf.yaml", f"version: {FORMAT}\nname: sec\nenv:\n  {key}: x\n".encode())
        with pytest.raises(Error, match="cannot override"):
            config.load(st)

    # Relative/empty PATH segments stripped from child env.
    st.write(
        "bf.yaml",
        f"version: {FORMAT}\nname: sec\nloops:\n  ok:\n    run: [{sys.executable!r}, -c, 'print(1)']\n".encode(),
    )
    monkeypatch.setenv("PATH", ":/opt/rel:.:./bin:/usr/bin:/bin")
    _, env, _, _ = proc.prepare_unit(st, "ok", ["echo", "hi"], "r1", "2026-12-05T00:00:00Z", create_state=False)
    assert env["PATH"] == "/opt/rel:/usr/bin:/bin"

    # Symlinked .bf/state/<loop> rejected in prepare_unit and validate_loop_scripts.
    st_dir = private_dir(st, ".bf", "state")
    evil_target = tmp_path / "outside"
    evil_target.mkdir()
    (st_dir.root / "ok").symlink_to(evil_target)
    with pytest.raises(Error, match="symlinks"):
        proc.prepare_unit(st, "ok", ["echo", "hi"], "r1", "2026-12-05T00:00:00Z", create_state=False)
    with pytest.raises(Error, match="state"):
        config.validate_loop_scripts(st, ["python3", "{{state}}/run.py"], "ok")
    (st_dir.root / "ok").unlink()

    # Bidi/ANSI stripped in #anchor section reads and bf read --format text.
    st.write(
        "concepts/bidi.md",
        (
            "---\ntype: concept\nstatus: stable\ncreated: 2026-11-01\nupdated: 2026-11-01\n"
            "description: Bidi test.\n---\n# Title\n\n## Sec {#sec}\n\nHi \u202ebidi\n"
        ).encode(),
    )
    engine.build(st)
    sec_json = reader.read_target(st, "concepts/bidi.md#sec")
    assert "\u202e" not in sec_json["text"]
    txt_out = reader.read_target(st, "concepts/bidi.md", fmt="text")
    assert "\u202e" not in txt_out
    rendered_ansi = render_text.format_read_text(
        {"kind": "file", "ref": "actions/a/out.txt", "text": "Hi \x1b[31mred\x1b[0m\u202ebidi"}, color=False
    )
    assert "\x1b" not in rendered_ansi
    assert "\u202e" not in rendered_ansi

    # bf check warns on loose permissions on memories/, .bf/, logs/ and errors on symlinks inside .bf/.
    (root / "memories").chmod(0o755)
    (root / NOTES_FILE).chmod(0o644)
    (root / ".bf").chmod(0o755)
    (root / "logs").chmod(0o755)
    (root / "logs" / "ok.jsonl").write_text("{}\n")
    (root / "logs" / "ok.jsonl").chmod(0o644)
    (root / ".bf" / "state" / "ok").mkdir(mode=0o755)
    (root / ".bf" / "state" / "badlink.json").symlink_to(evil_target)
    chk = verify.validate(st)
    assert chk["ok"] is False
    probs = "\n".join(chk["problems"])
    assert "memories: warning: permissions should be 0700" in probs
    assert f"{NOTES_FILE}: warning: permissions should be 0600" in probs
    assert ".bf: warning: permissions should be 0700" in probs
    assert ".bf/state/ok: warning: permissions should be 0700" in probs
    assert "logs: warning: permissions should be 0700" in probs
    assert "logs/ok.jsonl: warning: permissions should be 0600" in probs
    assert ".bf/state/badlink.json: symlinks are not allowed" in probs

    # Restore perms so state show --no-color works cleanly.
    (root / ".bf" / "state" / "badlink.json").unlink()
    (root / ".bf" / "state" / "ok").chmod(0o700)
    (root / ".bf").chmod(0o700)
    (root / "logs").chmod(0o700)
    (root / "logs" / "ok.jsonl").chmod(0o600)
    (root / "memories").chmod(0o700)
    (root / NOTES_FILE).chmod(0o600)

    assert cli.run(["state", "show", "ok", "--no-color", "--brain", str(root)]) == 0
    out_nc = capsys.readouterr().out
    assert "\x1b[" not in out_nc
    assert '"loop":"ok"' in out_nc


def test_watch_sigterm_exits_143_and_record_run_defaults(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "sig"
    engine.init_brain(root, name="sig")
    st = Store(root)
    real_build = engine.build
    sent_term = [False]

    def _term_after_build(store: Store, **kw: Any) -> dict[str, Any]:
        res_b = real_build(store, **kw)
        if not sent_term[0]:
            sent_term[0] = True
            os.kill(os.getpid(), signal.SIGTERM)
        return res_b

    monkeypatch.setattr(engine, "build", _term_after_build)
    res = watch.serve(st, fmt="jsonl", color=False)
    assert sent_term[0] is True
    assert res["exit_code"] == 143
    # loop_exec still handles record_run cleanly without emit_loop_event kwarg.
    summary = loop_exec.record_run(
        st, "missing-loop", "r1", "2026-12-05T00:00:00Z", ended=datetime(2026, 12, 5, tzinfo=UTC), dur_ms=1, code=0
    )
    assert summary == {}


def test_read_outline_compact_note_json_and_full_flag(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = tmp_path / "tok-read"
    engine.init_brain(root, name="tok-read")
    st = Store(root)
    st.write(
        "projects/plan.md",
        (
            b"---\ntype: project\nstatus: active\ncreated: 2026-12-01\nupdated: 2026-12-05\n"
            b"tags: [core, perf]\ndescription: Plan summary.\n---\n"
            b"# Plan Title {#plan-title}\n\nTop intro.\n\n"
            b"## Goals {#goals owner=eng}\n\nShip [welcome](../concepts/welcome.md){rel=cites}.\n\n"
            b"### Milestones {#milestones}\n\n- [ ] First task\n- [x] Done task\n"
        ),
    )
    st.write(
        "actions/bundle/index.md",
        b"---\ntype: action\nstatus: open\ncreated: 2026-12-05\n---\n# Bundle\n",
    )
    st.write("actions/bundle/notes.txt", b"Line one\nLine two\n")
    engine.build(st)
    records.ingest(
        st,
        "issues",
        b'[{"id":"1","title":"Issue One","text":"Body text.","links":["projects/plan.md"]}]',
    )

    # Default JSON for note omits derived arrays; --full includes them.
    compact = reader.read_target(st, "projects/plan.md")
    assert compact["kind"] == "note"
    assert compact["record"]["title"] == "Plan Title"
    assert "text" in compact["record"]
    for dropped in ("headings", "links", "tasks", "sha256"):
        assert dropped not in compact["record"]

    full_doc = reader.read_target(st, "projects/plan.md", full=True)
    for kept in ("headings", "links", "tasks", "sha256"):
        assert kept in full_doc["record"]

    # Memory record keeps links intact even without --full.
    mem_doc = reader.read_target(st, "issues:1")
    assert len(mem_doc["record"]["links"]) == 1

    # Outline JSON for note carries heading sizes matching section reads, without body text.
    ol = reader.read_target(st, "projects/plan.md", outline=True)
    assert (ol["kind"], ol["target_kind"], ol["links_count"], ol["open_tasks"]) == ("outline", "note", 1, 1)
    assert "text" not in ol
    assert "record" not in ol
    assert [h["id"] for h in ol["headings"]] == ["plan-title", "goals", "milestones"]
    goals_h = ol["headings"][1]
    goals_sec = reader.read_target(st, "projects/plan.md#goals")
    assert goals_h["bytes"] == len(goals_sec["text"].encode("utf-8"))
    assert goals_h["lines"] == len(goals_sec["text"].split("\n"))
    assert goals_h["meta"] == {"owner": "eng"}

    # Outline text output is compact and scannable.
    ol_txt = reader.read_target(st, "projects/plan.md", fmt="text", outline=True)
    assert "Plan Title  projects/plan.md" in ol_txt
    assert "links=1  open_tasks=1" in ol_txt
    assert "H2  #goals  Goals" in ol_txt
    assert "H3  #milestones  Milestones" in ol_txt

    # Outline works on memory records and bundle attachments, and respects --max-bytes.
    mem_ol = reader.read_target(st, "issues:1", outline=True)
    assert (mem_ol["kind"], mem_ol["target_kind"], mem_ol["links_count"], mem_ol["headings"]) == (
        "outline",
        "memory",
        1,
        [],
    )
    file_ol = reader.read_target(st, "actions/bundle/notes.txt", outline=True)
    assert (file_ol["kind"], file_ol["target_kind"], file_ol["lines"]) == ("outline", "file", 2)
    capped_ol = reader.read_target(st, "projects/plan.md", outline=True, max_bytes=420)
    assert capped_ol["kind"] == "outline"
    assert capped_ol["truncated"] is True
    assert len(capped_ol["headings"]) < len(ol["headings"])

    # CLI flags & invalid combinations fail closed with exit 2.
    assert cli.run(["read", "projects/plan.md", "--outline", "--format", "text", "--brain", str(root)]) == 0
    assert "#goals" in capsys.readouterr().out
    assert cli.run(["read", "projects/plan.md", "--full", "--brain", str(root)]) == 0
    assert '"headings":' in capsys.readouterr().out
    for bad_args in (
        ["read", "projects/plan.md", "--outline", "--full", "--brain", str(root)],
        ["read", "projects/plan.md", "--outline", "--format", "raw", "--brain", str(root)],
        ["read", "projects/plan.md", "--full", "--format", "text", "--brain", str(root)],
        ["read", "projects/plan.md#goals", "--outline", "--brain", str(root)],
    ):
        assert cli.run(bad_args) == 2
        capsys.readouterr()


def test_status_text_omits_healthy_loops_unless_loops_flag_and_query_skips_h1_anchor(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "tok-sq"
    engine.init_brain(root, name="tok-sq")
    st = Store(root)
    st.write(
        "bf.yaml",
        (
            f"version: {FORMAT}\nname: tok-sq\nloops:\n"
            f"  healthy-job:\n    when: 1h\n    run: [{sys.executable!r}, -c, 'print(1)']\n"
            f"  broken-job:\n    when: 1h\n    run: [{sys.executable!r}, -c, 'import sys; sys.exit(1)']\n"
            f"  muted-job:\n    when: 1h\n    run: [{sys.executable!r}, -c, 'print(1)']\n"
        ).encode(),
    )
    now = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
    assert loops.run_loops(st, ["healthy-job"], now=now)["ok"] is True
    assert loops.run_loops(st, ["broken-job"], now=now)["ok"] is False
    state.pause_loops(st, ["muted-job"], now=now)

    # Default bf status --format text omits healthy-job, shows broken-job attention + paused muted-job.
    assert cli.run(["status", "--format", "text", "--brain", str(root)]) == 0
    out_compact = capsys.readouterr().out
    assert "ATTENTION (1)" in out_compact
    assert "broken-job" in out_compact
    assert "paused: muted-job" in out_compact
    assert "healthy-job" not in out_compact

    # Passing --loops includes healthy-job in the full loop table.
    assert cli.run(["status", "--loops", "--format", "text", "--brain", str(root)]) == 0
    out_full = capsys.readouterr().out
    assert "healthy-job" in out_full
    assert "broken-job" in out_full

    # bf query omits H1 whole-note anchors while keeping H2+ anchors.
    st.write(
        "concepts/hierarchy.md",
        (
            b"---\ntype: concept\nstatus: stable\ncreated: 2026-12-01\nupdated: 2026-12-05\n---\n"
            b"# Unique TopHeading {#top-h1}\n\nIntrotop paragraph.\n\n- [ ] topcheck item\n\n"
            b"## Sub Detail {#sub-detail}\n\nSubbody token.\n\n- [ ] subcheck item\n"
        ),
    )
    engine.build(st)
    for top_q in ("TopHeading", "Introtop", "topcheck"):
        res = query.query(st, top_q, scope="concepts/hierarchy.md")
        assert res["count"] == 1
        assert "anchor" not in res["items"][0]
    for sub_q in ("Sub Detail", "Subbody", "subcheck"):
        res = query.query(st, sub_q, scope="concepts/hierarchy.md")
        assert res["count"] == 1
        assert res["items"][0]["anchor"] == "sub-detail"


def test_review_hardening_text_accuracy_sanitization_batch_perf_and_runtime_edges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "hardened"
    engine.init_brain(root, name="hardened")
    st = Store(root)
    st.write(
        "concepts/rich.md",
        (
            b"---\ntype: concept\nstatus: deprecated\ncreated: 2026-11-01\n"
            b"description: Superseded pricing policy.\n"
            b"links:\n  - bf:///concepts/welcome.md?rel=follows\n---\n"
            b"# Rich Policy\n\n"
            b"## Pricing {#pricing owner=finance}\n\n"
            b"See [Brief](issues:1){rel=cites}.\n\n"
            b"| Tier | Cost |\n| --- | --- |\n| Pro | $20 |\n"
        ),
    )
    st.write("actions/b/index.md", b"---\ntype: action\nstatus: open\ncreated: 2026-12-01\n---\n# B\n")
    st.write("actions/b/raw.txt", "Hi \x1b[31mred\x1b[0m\u202ebidi\U000e0041\n".encode())
    engine.build(st)
    records.ingest(
        st,
        "issues",
        (
            b'[{"id":"1","title":"Issue 1","created":"2026-11-10T09:00:00Z","description":"Bug desc.",'
            b'"priority":"high","links":["concepts/rich.md"],"text":"Issue body."}]'
        ),
    )

    # Full-note --format text keeps Markdown tables, inline links, frontmatter links, and accurate created= label.
    note_txt = reader.read_target(st, "concepts/rich.md", fmt="text")
    assert "status=deprecated" in note_txt
    assert "created=2026-11-01" in note_txt
    assert "updated=" not in note_txt
    assert "Superseded pricing policy." in note_txt
    assert "links=concepts/welcome.md" in note_txt
    assert "[Brief](issues:1){rel=cites}" in note_txt
    assert "| Pro | $20 |" in note_txt

    # Section --format text and JSON surface parent status/created and heading meta.
    sec_txt = reader.read_target(st, "concepts/rich.md#pricing", fmt="text")
    assert "status=deprecated" in sec_txt
    assert "created=2026-11-01" in sec_txt
    assert "owner=finance" in sec_txt

    # Outline uses created= when updated is absent.
    ol_txt = reader.read_target(st, "concepts/rich.md", fmt="text", outline=True)
    assert "created=2026-11-01" in ol_txt
    assert "updated=" not in ol_txt

    # Memory --format text keeps description, domain fields, and links.
    mem_txt = reader.read_target(st, "issues:1", fmt="text")
    assert "priority=high" in mem_txt
    assert "Bug desc." in mem_txt
    assert "links=concepts/rich.md" in mem_txt

    # Query --format text surfaces status, YYYY-MM-DD date, and ~size on unanchored note hits.
    q_anchored = render_text.format_query_text(query.query(st, "pricing", scope="concepts/rich.md"), color=False)
    assert "[deprecated, 2026-11-01]" in q_anchored
    assert "~" not in q_anchored
    q_unanchored = render_text.format_query_text(
        query.query(st, None, kind="note", scope="concepts/rich.md"), color=False
    )
    assert "[deprecated, 2026-11-01, ~" in q_unanchored

    # Raw/file reads strip ANSI, bidi overrides, and invisible Unicode Tag chars.
    raw_file = reader.read_target(st, "actions/b/raw.txt", fmt="raw")
    json_file = reader.read_target(st, "actions/b/raw.txt")
    for payload in (raw_file, json_file["text"]):
        assert "\x1b" not in payload
        assert "\u202e" not in payload
        assert "\U000e0041" not in payload

    # Colored --format text --max-bytes never splits CSI escapes and terminates with reset.
    colored_cap = reader.read_target(st, "concepts/rich.md", fmt="text", max_bytes=28, color=True)
    assert len(colored_cap.encode("utf-8")) <= 28
    assert colored_cap.endswith("\033[0m")
    assert not colored_cap.endswith("\033[")

    # Status text shows (outside) when inside_brain=False and escapes tainted state in _fmt_detail.
    outside_txt = render.format_status_text(
        {
            "brain": "hardened",
            "ok": False,
            "inside_brain": False,
            "counts": {"notes": 1, "memories": 1, "loops": 1},
            "events_seq": 0,
            "loops": {
                "bad": {
                    "enabled": True,
                    "status": "ok\x1b[31m\u202e",
                    "consecutive_failures": 2,
                    "error": "boom",
                }
            },
        },
        color=False,
    )
    assert "(outside)" in outside_txt
    assert "\x1b[" not in outside_txt
    assert "\u202e" not in outside_txt

    # Batch read reuses config.load (1x) and open_readonly (1x) across targets.
    cfg_calls = ro_calls = 0
    orig_load, orig_ro = config.load, index.open_readonly

    def _spy_load(*a: Any, **kw: Any) -> config.Config:
        nonlocal cfg_calls
        cfg_calls += 1
        return orig_load(*a, **kw)

    def _spy_ro(*a: Any, **kw: Any) -> sqlite3.Connection | None:
        nonlocal ro_calls
        ro_calls += 1
        return orig_ro(*a, **kw)

    with monkeypatch.context() as mp:
        mp.setattr(config, "load", _spy_load)
        mp.setattr(index, "open_readonly", _spy_ro)
        batch = reader.read_targets(st, ["issues:1", "concepts/rich.md", "concepts/welcome.md"])
    assert batch["ok"] is True
    assert cfg_calls == 1
    assert ro_calls == 1

    # loop_exec._compact_summary preserves 'forgotten' alongside operational counts.
    compacted = loop_exec._compact_summary({"records": 5, "forgotten": 2, "blob": "x" * 5000}, ())  # noqa: SLF001
    assert compacted == {"records": 5, "forgotten": 2, "truncated": True}


def test_check_private_locks_unreadable_dir_byte_cursor_flush_and_daemon_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "ops-hard"
    engine.init_brain(root, name="ops-hard")
    st = Store(root)

    # Top-level .bf/*.lock loose permissions and unreadable private dir are caught by bf check.
    top_lock = root / ".bf" / "write.lock"
    top_lock.write_text("")
    top_lock.chmod(0o644)
    unreadable = root / ".bf" / "locks"
    unreadable.mkdir(mode=0o700, exist_ok=True)
    unreadable.chmod(0o000)
    try:
        chk = verify.validate(st, only="config")
    finally:
        unreadable.chmod(0o700)
        top_lock.chmod(0o600)
    probs = "\n".join(chk["problems"])
    assert ".bf/write.lock: warning: permissions should be 0600" in probs
    if os.geteuid() != 0:
        assert chk["ok"] is False
        assert ".bf/locks: unreadable directory" in probs

    # Byte-based cursor flush prevents byte compaction from overtaking deferred non-matching cursors.
    st.write(
        "bf.yaml",
        (
            f"version: {FORMAT}\nname: ops-hard\nloops:\n"
            f"  idle-ev:\n    when:\n      event:\n        kind: never.hits\n"
            f"    run: [{sys.executable!r}, -c, 'print(1)']\n"
            f"  short-daemon:\n    mode: daemon\n    emit: d.ev\n"
            f'    run: [{sys.executable!r}, -c, \'import json; print(json.dumps({{"id":"fin"}}), flush=True)\']\n'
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

    # DaemonStream drains final stdout event emitted right before process exit.
    stop_ev, wake_ev = threading.Event(), threading.Event()
    ds = daemon.DaemonStream(st, cfg.loops["short-daemon"], stop_ev, wake_ev)
    assert ds.in_backoff is False
    _, _, _, _ = ds._run_child_once(  # noqa: SLF001
        cfg.loops["short-daemon"].run,
        os.environ,
        "r-fin",
        "2026-12-05T12:00:00Z",
        "loops.short-daemon",
        (),
    )
    evs, _ = events.read_events(st)
    assert any(e["kind"] == "d.ev" and e["data"].get("id") == "fin" for e in evs)

    # Watch recovery: wake_retry sets last_recover_mono (cooldown) and loop_recovered wakes backoff daemons even when no other scheduled loop failed.
    sup = watch._WatchSupervisor(st, cfg, fmt="jsonl", color=False, stop_event=threading.Event())  # noqa: SLF001
    sup._append_wake_retries(cfg, now, frozenset(), [], [], wake_retry=True, now_m=100.0)  # noqa: SLF001
    assert sup.last_recover_mono == 100.0

    woken: list[bool] = []
    emitted_ev: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(sup, "_has_backoff_daemons", lambda: True)
    monkeypatch.setattr(sup, "_wake_daemons", lambda: woken.append(True))
    monkeypatch.setattr(sup, "_emit_event", lambda k, p: emitted_ev.append((k, p)))
    # Within 300s cooldown -> suppressed.
    sup._append_wake_retries(cfg, now, frozenset(), [], [], wake_retry=False, recovered_by="a", now_m=200.0)  # noqa: SLF001
    assert woken == []
    # Past 300s cooldown -> wakes backoff daemons even with zero other failed scheduled loops.
    sup._append_wake_retries(cfg, now, frozenset(), [], [], wake_retry=False, recovered_by="a", now_m=500.0)  # noqa: SLF001
    assert woken == [True]
    assert emitted_ev == [("watch.recover", {"ok": True, "reason": "loop_recovered", "loop": "a"})]
