"""Unit and integration tests for v37 (`bf.yaml` version 21) features, security bounds, and optimizations."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from tests.conftest import OBJ_SCHEMA, CliRunner, make_brain

from bf import (
    config,
    engine,
    events,
    index,
    index_sync,
    loops,
    markdown,
    models,
    query,
    reader,
    records,
    refs,
    render,
    review,
    status,
    storage,
    verify,
    watch,
)
from bf.models import FORMAT, NOTES_FILE, Error, InputError
from bf.storage import Store


def test_declared_external_sources_bind_schemas_exclude_search_and_pass_strict_ci(tmp_path: Path) -> None:
    """`bf.yaml` `sources:` binds shared schemas and search exclusions even when `memories/` is empty."""
    st = make_brain(tmp_path, "ext-sources")
    usage_schema = (
        b'{"type":"object","required":["harness"],"properties":{"harness":{"type":"string","minLength":1}}}\n'
    )
    st.write("schemas/usages.json", usage_schema)
    st.write("schemas/orphan.json", OBJ_SCHEMA)
    st.write(
        "bf.yaml",
        (
            f"version: {FORMAT}\n"
            "name: ext-sources\n"
            "sources:\n"
            "  claude-usage:\n"
            "    description: External Claude Code telemetry.\n"
            "    schema: usages\n"
            "    search: exclude\n"
            "  gemini-usage:\n"
            "    schema: usages\n"
            "    search: exclude\n"
        ).encode(),
    )
    assert engine.build(st)["ok"]

    res = verify.validate(st)
    assert res["ok"] is True
    assert not any("schemas/usages.json" in p for p in res["problems"])
    assert any("schemas/orphan.json" in p and "unused schema" in p for p in res["problems"])

    (st.root / "schemas" / "orphan.json").unlink()
    assert verify.validate(st, strict=True)["ok"] is True

    with pytest.raises(Error, match="harness"):
        records.ingest(st, "claude-usage", b'[{"id":"bad","title":"Missing harness"}]')
    assert records.ingest(st, "claude-usage", b'[{"id":"ok1","title":"Session 1","harness":"claude"}]')["ok"]
    assert verify.validate(st, strict=True)["ok"] is True
    assert verify.validate(st, only="memories", strict=True)["ok"] is True

    unscoped = query.query(st, "Session")
    assert unscoped["count"] == 0
    assert unscoped.get("excluded_count") == 2
    assert query.query(st, "Session", scope="claude-usage")["count"] == 1
    assert query.query(st, "Session", scope="gemini-usage")["count"] == 0
    assert query.query(st, "Session", scope="memories/gemini-usage.jsonl")["count"] == 0

    # Missing explicit schema fails both `bf check --only config` and `bf ingest`.
    st.write(
        "bf.yaml",
        (
            f"version: {FORMAT}\nname: ext-sources\nsources:\n"
            "  claude-usage:\n    schema: missing-schema\n"
            "  missing-same:\n    schema: missing-same\n"
        ).encode(),
    )
    miss_cfg = verify.validate(st, only="config")
    assert miss_cfg["ok"] is False
    assert any("schemas/missing-schema.json not found" in p for p in miss_cfg["problems"])
    assert any("schemas/missing-same.json not found" in p for p in miss_cfg["problems"])
    with pytest.raises(Error, match=r"schemas/missing-same\.json: explicitly requested schema not found"):
        records.ingest(st, "missing-same", b'[{"id":"s1","title":"Same-name missing schema"}]')

    # Schema conflict between `sources:` and ingesting `loops:` fails closed.
    st.write(
        "bf.yaml",
        (
            f"version: {FORMAT}\nname: ext-sources\nsources:\n  feed:\n    schema: usages\n"
            "loops:\n  feed:\n    run: [echo, '[]']\n    ingest:\n      schema: other\n"
        ).encode(),
    )
    with pytest.raises(Error, match=r"conflicts with sources\.feed"):
        config.load(st)


def test_concurrency_pool_timeouts_and_inheritance(tmp_path: Path) -> None:
    """`concurrency:` pools accept integer workers or `{workers?, timeout?}` and loops inherit their pool timeout."""
    st = make_brain(
        tmp_path,
        "pool-to",
        yaml_extra=(
            "concurrency:\n"
            "  default:\n"
            "    workers: 4\n"
            "    timeout: 10m\n"
            "  agents:\n"
            "    workers: 2\n"
            "    timeout: 20m\n"
            "  fast: 3\n"
            "  slow-only:\n"
            "    timeout: 15m\n"
            "loops:\n"
            "  a-default:\n"
            "    run: [echo, ok]\n"
            "  a-agent:\n"
            "    pool: agents\n"
            "    run: [echo, ok]\n"
            "  a-agent-override:\n"
            "    pool: agents\n"
            "    timeout: 45s\n"
            "    run: [echo, ok]\n"
            "  a-fast:\n"
            "    pool: fast\n"
            "    run: [echo, ok]\n"
            "  a-slow:\n"
            "    pool: slow-only\n"
            "    run: [echo, ok]\n"
        ),
    )
    cfg = config.load(st)
    assert cfg.effective_pools() == {"default": 4, "agents": 2, "fast": 3, "slow-only": 4}
    assert cfg.loops["a-default"].timeout == 600
    assert cfg.loops["a-agent"].timeout == 1200
    assert cfg.loops["a-agent-override"].timeout == 45
    assert cfg.loops["a-fast"].timeout == 600
    assert cfg.loops["a-slow"].timeout == 900

    for bad_conc in (
        "concurrency:\n  agents: {}\n",
        "concurrency:\n  agents:\n    timeout: 0s\n",
        "concurrency:\n  agents:\n    timeout: 48h\n",
        "concurrency:\n  agents:\n    timeout: '300'\n",
    ):
        st.write("bf.yaml", f"version: {FORMAT}\nname: pool-to\n{bad_conc}".encode())
        with pytest.raises(Error):
            config.load(st)


def test_concurrency_pool_env_from_inheritance_validation_and_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`concurrency.<pool>.env_from` inherits onto loops with `pool: <name>`, unions cleanly, and blocks protected keys."""
    probe_script = (
        "import json, os, sys; "
        "print(f\"leaked={os.environ.get('GWS_CLIENT_ID', '')}\", file=sys.stderr); "
        "print(json.dumps({'id': 'p1', 'title': 'Probe', 'text': json.dumps("
        "{k: os.environ.get(k) for k in ('GWS_CLIENT_ID', 'SHARED_KEY', 'EXTRA_KEY', 'DEFAULT_ONLY', 'WITHHELD')}"
        ")}))"
    )
    st = make_brain(
        tmp_path,
        "pool-env",
        yaml_extra=(
            "concurrency:\n"
            "  default:\n"
            "    workers: 4\n"
            "    env_from: [DEFAULT_ONLY]\n"
            "  gws:\n"
            "    workers: 2\n"
            "    timeout: 10m\n"
            "    env_from: [GWS_CLIENT_ID, SHARED_KEY]\n"
            "  env-only:\n"
            "    env_from: [POOL_ONLY_KEY]\n"
            "  plain-pool: 2\n"
            "loops:\n"
            "  no-pool:\n"
            "    run: [echo, ok]\n"
            "    env_from: [OWN_KEY]\n"
            "  no-pool-empty:\n"
            f"    run: [{json.dumps(sys.executable)}, -c, {json.dumps(probe_script)}]\n"
            "    ingest: upsert\n"
            "  explicit-default:\n"
            "    pool: default\n"
            "    run: [echo, ok]\n"
            "  gws-only:\n"
            "    pool: gws\n"
            "    run: [echo, ok]\n"
            "  gws-union:\n"
            "    pool: gws\n"
            "    env_from: [SHARED_KEY, EXTRA_KEY]\n"
            f"    run: [{json.dumps(sys.executable)}, -c, {json.dumps(probe_script)}]\n"
            "    ingest: upsert\n"
            "  env-only-loop:\n"
            "    pool: env-only\n"
            "    run: [echo, ok]\n"
            "  plain-loop:\n"
            "    pool: plain-pool\n"
            "    run: [echo, ok]\n"
            "  daemon-loop:\n"
            "    mode: daemon\n"
            "    run: [echo, ok]\n"
            "    env_from: [DAEMON_KEY]\n"
        ),
    )
    cfg = config.load(st)
    assert cfg.effective_pools() == {"default": 4, "gws": 2, "env-only": 4, "plain-pool": 2}
    assert cfg.pool_env_from == {
        "default": ("DEFAULT_ONLY",),
        "gws": ("GWS_CLIENT_ID", "SHARED_KEY"),
        "env-only": ("POOL_ONLY_KEY",),
    }
    assert cfg.loops["no-pool"].env_from == ("OWN_KEY",)
    assert cfg.loops["no-pool-empty"].env_from == ()
    assert cfg.loops["explicit-default"].env_from == ("DEFAULT_ONLY",)
    assert cfg.loops["gws-only"].env_from == ("GWS_CLIENT_ID", "SHARED_KEY")
    assert cfg.loops["gws-union"].env_from == ("GWS_CLIENT_ID", "SHARED_KEY", "EXTRA_KEY")
    assert cfg.loops["env-only-loop"].env_from == ("POOL_ONLY_KEY",)
    assert cfg.loops["plain-loop"].env_from == ()
    assert cfg.loops["daemon-loop"].env_from == ("DAEMON_KEY",)

    assert verify.validate(st, strict=True)["ok"] is True

    # Runtime forwarding, least-privilege isolation, dry-run missing_env_from, and stderr log redaction.
    monkeypatch.delenv("POOL_ONLY_KEY", raising=False)
    st.write(
        ".env",
        (
            b"GWS_CLIENT_ID=synth-gws-secret-111\n"
            b"SHARED_KEY=synth-shared-secret-222\n"
            b"EXTRA_KEY=synth-extra-secret-333\n"
            b"DEFAULT_ONLY=synth-default-secret-444\n"
            b"WITHHELD=synth-withheld-555\n"
        ),
        mode=0o600,
    )
    dry = loops.run_loops(st, ("env-only-loop",), dry_run=True)
    assert dry["ok"] is True
    assert dry["results"][0]["missing_env_from"] == ["POOL_ONLY_KEY"]

    assert loops.run_loops(st, ("gws-union", "no-pool-empty"))["ok"] is True
    gws_obs = json.loads(reader.read_target(st, "gws-union:p1")["record"]["text"])
    assert gws_obs == {
        "GWS_CLIENT_ID": "synth-gws-secret-111",
        "SHARED_KEY": "synth-shared-secret-222",
        "EXTRA_KEY": "synth-extra-secret-333",
        "DEFAULT_ONLY": None,
        "WITHHELD": None,
    }
    log_txt = st.read("logs/gws-union.jsonl").decode("utf-8")
    assert "synth-gws-secret-111" not in log_txt
    assert "[REDACTED]" in log_txt

    unpooled_obs = json.loads(reader.read_target(st, "no-pool-empty:p1")["record"]["text"])
    assert unpooled_obs["DEFAULT_ONLY"] is None
    assert unpooled_obs["GWS_CLIENT_ID"] is None

    # Fail-closed validation on blocked keys, duplicates, invalid names, and non-strings.
    for bad_pool_env in (
        "env_from: [PATH]",
        "env_from: [HOME]",
        "env_from: [BF_CUSTOM]",
        "env_from: [UV_CACHE_DIR]",
        "env_from: [PIP_INDEX_URL]",
        "env_from: [LD_PRELOAD]",
        "env_from: [SSLKEYLOGFILE]",
        "env_from: [FOO, FOO]",
        "env_from: [123]",
        "env_from: [BAD-NAME]",
        "env_from: FOO",
    ):
        st.write("bf.yaml", f"version: {FORMAT}\nname: pool-env\nconcurrency:\n  gws:\n    {bad_pool_env}\n".encode())
        with pytest.raises(Error):
            config.load(st)


def test_status_loops_exposes_backoff_until_json_and_text(tmp_path: Path) -> None:
    """`bf status --loops` surfaces ISO UTC `backoff_until` and text `(backoff ... left)` while backoff is active."""
    st = make_brain(
        tmp_path,
        "backoff-st",
        yaml_extra=(
            "loops:\n"
            "  sched-fail:\n"
            "    when: 1h\n"
            f"    run: [{json.dumps(sys.executable)}, -c, 'import sys; sys.exit(1)']\n"
            "  ev-fail:\n"
            "    when:\n"
            "      - event: custom.ping\n"
            f"    run: [{json.dumps(sys.executable)}, -c, 'import sys; sys.exit(1)']\n"
        ),
    )
    t0 = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
    # First `--due` run executes `sched-fail` (entering schedule backoff) and anchors `ev-fail`'s event cursor at 0.
    assert loops.run_loops(st, due_only=True, now=t0)["ok"] is False
    events.append_event(st, "custom.ping", "test", {"id": "1"}, now=t0)
    # Second `--due` run skips backed-off `sched-fail` and executes `ev-fail` (entering event backoff).
    assert loops.run_loops(st, due_only=True, now=t0)["ok"] is False

    t1 = t0 + timedelta(seconds=5)
    summary = status.status_summary(st, include_loops=True, now=t1)
    sched_entry = summary["loops"]["sched-fail"]
    ev_entry = summary["loops"]["ev-fail"]
    assert "backoff_until" in sched_entry
    assert "backoff_until" in ev_entry
    assert models.parse_iso_utc(sched_entry["backoff_until"]) is not None
    assert models.parse_iso_utc(ev_entry["backoff_until"]) is not None
    txt = render.format_status_text(summary, color=False, now=t1)
    assert "(backoff " in txt

    # Once backoff expires, `backoff_until` is omitted cleanly.
    t_later = t0 + timedelta(hours=3)
    later_summary = status.status_summary(st, include_loops=True, now=t_later)
    assert "backoff_until" not in later_summary["loops"]["sched-fail"]
    assert "backoff_until" not in later_summary["loops"]["ev-fail"]


def test_excluded_sources_skip_fts5_keep_sqlite_metadata_and_toggle_cleanly(tmp_path: Path) -> None:
    """`search: exclude` skips FTS5 tokenization, keeps SQLite metadata for O(1) structured reads, and scans cleanly on explicit free-text."""
    st = make_brain(
        tmp_path,
        "fts-skip",
        yaml_extra=("sources:\n  bulk:\n    search: exclude\n"),
    )
    records.ingest(
        st,
        "normal",
        b'[{"id":"n1","title":"Normal","type":"msg","text":"commonword alpha"}]',
    )
    records.ingest(
        st,
        "bulk",
        b'[{"id":"b1","title":"Bulk One","type":"trace","text":"commonword bulkneedle","aliases":["tr:b1"]}]',
    )

    con = sqlite3.connect(str(st.root / ".bf" / "cache" / index.INDEX_NAME))
    try:
        assert con.execute("PRAGMA user_version").fetchone()[0] == index.SCHEMA_VERSION
        fts_map = dict(con.execute("SELECT source, fts_indexed FROM sources").fetchall())
        assert fts_map["normal"] == 1
        assert fts_map["bulk"] == 0
        # `records` and `aliases` contain `bulk:b1`, while `fts` contains ZERO rows for `bulk`!
        assert con.execute("SELECT count(*) FROM records WHERE source = 'bulk'").fetchone()[0] == 1
        assert con.execute("SELECT count(*) FROM aliases WHERE alias = 'tr:b1'").fetchone()[0] == 1
        assert con.execute("SELECT count(*) FROM fts WHERE fts MATCH '\"bulkneedle\"'").fetchone()[0] == 0
    finally:
        con.close()

    # Unscoped query uses FTS5; structured filter on excluded source ALSO uses SQLite (`engine == "fts5"`).
    q_def = query.query(st, "commonword")
    assert q_def["engine"] == "fts5"
    assert [it["ref"] for it in q_def["items"]] == ["normal:n1"]
    assert q_def["excluded_count"] == 1
    assert "index_stale" not in q_def

    q_struct = query.query(st, None, scope="bulk", rtype="trace")
    assert q_struct["engine"] == "fts5"
    assert [it["ref"] for it in q_struct["items"]] == ["bulk:b1"]
    assert "index_stale" not in q_struct

    # Explicit free-text on excluded source or `--all-sources` falls back cleanly to scan without reporting `index_stale`.
    q_scope = query.query(st, "bulkneedle", scope="bulk")
    assert q_scope["engine"] == "scan"
    assert [it["ref"] for it in q_scope["items"]] == ["bulk:b1"]
    assert "index_stale" not in q_scope

    q_all = query.query(st, "commonword", all_sources=True)
    assert q_all["engine"] == "scan"
    assert {it["ref"] for it in q_all["items"]} == {"normal:n1", "bulk:b1"}
    assert "index_stale" not in q_all

    # Direct `read` and alias lookup still hit O(1) SQLite without scanning `bulk.jsonl`.
    assert reader.read_target(st, "bulk:b1")["record"]["title"] == "Bulk One"
    assert reader.read_target(st, "tr:b1")["ref"] == "bulk:b1"

    # Toggling `search: exclude` -> `include` marks index stale immediately until `bf build` re-indexes `bulk` into FTS5.
    st.write("bf.yaml", f"version: {FORMAT}\nname: fts-skip\nsources:\n  bulk: {{}}\n".encode())
    assert status.status_summary(st)["index_stale"] is True
    q_after_toggle = query.query(st, "bulkneedle")
    assert q_after_toggle["index_stale"] is True
    assert [it["ref"] for it in q_after_toggle["items"]] == ["bulk:b1"]

    assert engine.build(st)["ok"]
    q_rebuilt = query.query(st, "bulkneedle")
    assert q_rebuilt["engine"] == "fts5"
    assert "index_stale" not in q_rebuilt
    assert [it["ref"] for it in q_rebuilt["items"]] == ["bulk:b1"]

    # Toggling back `include -> exclude` purges FTS rows on rebuild, and delta ingest into excluded source stays FTS-free.
    st.write("bf.yaml", f"version: {FORMAT}\nname: fts-skip\nsources:\n  bulk:\n    search: exclude\n".encode())
    assert engine.build(st)["ok"]
    assert records.ingest(st, "bulk", b'[{"id":"b2","title":"Bulk Two","type":"trace","text":"secondbulk"}]')["ok"]
    con2 = sqlite3.connect(str(st.root / ".bf" / "cache" / index.INDEX_NAME))
    try:
        assert con2.execute("SELECT fts_indexed FROM sources WHERE source = 'bulk'").fetchone()[0] == 0
        assert con2.execute("SELECT count(*) FROM fts WHERE fts MATCH '\"bulkneedle\"'").fetchone()[0] == 0
        assert con2.execute("SELECT count(*) FROM fts WHERE fts MATCH '\"secondbulk\"'").fetchone()[0] == 0
    finally:
        con2.close()

    # `_WatchSupervisor.reconcile_config()` marks corpus dirty when `search: exclude` toggles.
    sup = watch._WatchSupervisor(st, config.load(st), fmt="jsonl", stop_event=None, color=False)  # noqa: SLF001
    sup.note_dirty.clear()
    st.write("bf.yaml", f"version: {FORMAT}\nname: fts-skip\nsources:\n  bulk: {{}}\n".encode())
    assert sup.reconcile_config() is True
    assert sup.note_dirty.is_set() is True


def test_upsert_preserves_order_and_uses_append_fast_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Pure-append `bf ingest --mode upsert` writes atomically, preserves line order, and skips `_refresh_shifted_offsets`."""
    st = make_brain(tmp_path, "append-fast")
    assert records.ingest(
        st,
        "feed",
        b'[{"id":"z-first","title":"First","text":"one"},{"id":"a-second","title":"Second","text":"two"}]',
    )["ok"]
    mem_path = st.root / "memories" / "feed.jsonl"
    lines_before = [json.loads(ln)["id"] for ln in mem_path.read_text(encoding="utf-8").splitlines()]
    assert lines_before == ["a-second", "z-first"]

    shifted_calls = [0]
    real_shift = index_sync._refresh_shifted_offsets  # noqa: SLF001

    def _spy_shift(*args: Any, **kwargs: Any) -> None:
        shifted_calls[0] += 1
        real_shift(*args, **kwargs)

    monkeypatch.setattr(index_sync, "_refresh_shifted_offsets", _spy_shift)

    # Pure append (`updated == 0 and removed == 0`) preserves exact prefix offsets and skips `_refresh_shifted_offsets`!
    res_app = records.ingest(
        st,
        "feed",
        b'[{"id":"m-third","title":"Third","text":"three"},{"id":"b-fourth","title":"Fourth","text":"four"}]',
    )
    assert (res_app["added"], res_app["updated"], res_app["removed"]) == (2, 0, 0)
    assert (mem_path.stat().st_mode & 0o777) == 0o600
    assert shifted_calls[0] == 0
    lines_after_app = [json.loads(ln)["id"] for ln in mem_path.read_text(encoding="utf-8").splitlines()]
    assert lines_after_app == ["a-second", "z-first", "b-fourth", "m-third"]

    # Every record (old and newly appended) hydrates accurately via SQLite `os.pread`.
    for rid, exp_title in (("a-second", "Second"), ("z-first", "First"), ("b-fourth", "Fourth"), ("m-third", "Third")):
        assert reader.read_target(st, f"feed:{rid}")["record"]["title"] == exp_title
    assert query.query(st, "three")["engine"] == "fts5"
    assert [it["ref"] for it in query.query(st, "three")["items"]] == ["feed:m-third"]

    # Updating an existing record rewrites atomically while preserving existing line order.
    res_upd = records.ingest(st, "feed", b'[{"id":"z-first","title":"First Updated","text":"one-v2"}]')
    assert (res_upd["added"], res_upd["updated"]) == (0, 1)
    assert shifted_calls[0] == 1
    lines_after_upd = [json.loads(ln)["id"] for ln in mem_path.read_text(encoding="utf-8").splitlines()]
    assert lines_after_upd == ["a-second", "z-first", "b-fourth", "m-third"]
    assert reader.read_target(st, "feed:z-first")["record"]["title"] == "First Updated"

    # Non-clean file (missing trailing newline) falls back cleanly to refreshing offsets.
    mem_path.write_bytes(mem_path.read_bytes().rstrip(b"\n"))
    assert engine.build(st)["ok"]
    assert records.ingest(st, "feed", b'[{"id":"k-fifth","title":"Fifth","text":"five"}]')["added"] == 1
    assert shifted_calls[0] == 2
    assert reader.read_target(st, "feed:k-fifth")["record"]["title"] == "Fifth"

    # Snapshot mode still rewrites deterministically in sorted key order.
    res_snap = records.ingest(
        st,
        "feed",
        b'[{"id":"m-third","title":"T3","text":"3"},{"id":"a-second","title":"T2","text":"2"}]',
        mode="snapshot",
        allow_removal=True,
    )
    assert res_snap["records"] == 2
    assert [json.loads(ln)["id"] for ln in mem_path.read_text(encoding="utf-8").splitlines()] == ["a-second", "m-third"]

    # `storage.append_regular` refuses hardlinked files fail-closed.
    st.write("logs/h.jsonl", b'{"ok":true}\n', mode=0o600)
    hard_dst = tmp_path / "outside-hardlink.jsonl"
    os.link(st.root / "logs" / "h.jsonl", hard_dst)
    with pytest.raises(Error, match="hardlinked"):
        storage.append_regular(st, "logs/h.jsonl", b'{"ok":false}\n', mode=0o600)


def test_unbuilt_note_dirs_skips_notes_jsonl_line_scan_when_sqlite_fresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Steady-state `query`, `status`, and `review --ref` reuse open SQLite `_notes` count without scanning `_notes.jsonl`."""
    st = make_brain(tmp_path, "fast-sync")
    assert engine.build(st)["ok"]
    # Bump `_notes.jsonl` mtime ahead of note `ctime` (which POSIX updates on `utime`) and sync SQLite cleanly.
    st.utime(NOTES_FILE, time.time_ns() + 10_000_000_000)
    assert index_sync.sync_all(st, "fast-sync")["reindexed"] == 1

    notes_scans = [0]
    real_iter = Store.iter_lines

    def _spy_iter(self: Store, name: str, limit: int = models.MAX_FILE) -> Any:
        if name == NOTES_FILE:
            notes_scans[0] += 1
        return real_iter(self, name, limit)

    monkeypatch.setattr(Store, "iter_lines", _spy_iter)
    assert query.query(st, "Welcome")["count"] >= 1
    assert status.status_summary(st)["unbuilt_notes"] == []
    assert review.review(st, refs=("concepts/welcome.md",))["ok"] is True
    assert notes_scans[0] == 0

    # Unreadable `_notes.jsonl` still fails closed even when `notes_count` is supplied.
    if os.geteuid() != 0:
        notes_p = st.root / NOTES_FILE
        notes_p.chmod(0)
        try:
            assert engine.unbuilt_note_dirs(st, fast=True, notes_count=1) == ["actions", "concepts", "projects"]
        finally:
            notes_p.chmod(0o600)


def test_declarative_views_enforce_fail_closed_allowlists_across_all_commands(
    tmp_path: Path, run_cli: CliRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`bf.yaml` `views:` (`--view` / `BF_VIEW`) confines `query`, `read`, `review`, and `status` fail-closed."""
    sib = make_brain(tmp_path, "sib-brain")
    st = make_brain(
        tmp_path,
        "home-brain",
        yaml_extra=(
            f"brains:\n  sib: {sib.root}\n"
            "sources:\n"
            "  cal:\n"
            "    search: exclude\n"
            "  bank: {}\n"
            "views:\n"
            "  family:\n"
            "    description: Shared household view.\n"
            "    notes:\n"
            "      - concepts/shared.md\n"
            "      - projects/house\n"
            "    sources:\n"
            "      - cal\n"
            "  notes-only:\n"
            "    notes: [concepts/shared.md]\n"
            "  actions-view:\n"
            "    notes: [actions]\n"
        ),
    )
    st.write(
        "concepts/shared.md",
        b"---\ntype: concept\nstatus: stable\nupdated: 2026-11-01\nreview_aliases: true\n"
        b"aliases: [topic:shared, shared-alias]\nlinks:\n  - concepts/aa-private.md\n---\n# Shared\n\nShared wifi password info.\n",
    )
    st.write(
        "concepts/shared/secret.md",
        b"---\ntype: concept\nstatus: stable\nupdated: 2026-11-01\n---\n# Subtree Secret\n\nShared stem escape secret.\n",
    )
    st.write(
        "concepts/aa-private.md",
        b"---\ntype: concept\nstatus: stable\nupdated: 2026-12-01\n"
        b"aliases: [shared-alias]\nlinks:\n  - concepts/shared.md\n---\n# Private\n\nSecret tax info.\n",
    )
    st.write(
        "projects/house/index.md",
        b"---\ntype: project\nstatus: active\nupdated: 2026-11-01\n---\n# House\n\nShared renovation plan.\n",
    )
    st.write("projects/house/floorplan.txt", b"Kitchen 4x5m\n")
    st.write("actions/trip/index.md", b"---\ntype: action\nstatus: open\ncreated: 2026-11-01\n---\n# Trip\n")
    st.write("actions/trip/inputs/passport.txt", b"secret-id\n")
    assert engine.build(st)["ok"]

    records.ingest(
        st,
        "cal",
        b'[{"id":"c1","title":"Plumber","text":"Shared plumber visit","updated":"2026-11-10T10:00:00Z","links":["concepts/shared.md"]}]',
    )
    records.ingest(
        st,
        "bank",
        b'[{"id":"b1","title":"Salary","text":"Shared bank secret","updated":"2026-11-12T10:00:00Z","links":["concepts/shared.md"],"aliases":["acct:main","bank-only-alias"]}]',
    )

    # 1. `query --view`: returns ONLY view-allowed notes & sources (including view-allowlisted `search: exclude` source!).
    for drop_idx in (False, True):
        if drop_idx:
            (st.root / ".bf" / "cache" / index.INDEX_NAME).unlink()
        q_fam = query.query(st, "Shared", view="family")
        assert q_fam["view"] == "family"
        assert {it["ref"] for it in q_fam["items"]} == {"concepts/shared.md", "projects/house/index.md", "cal:c1"}
        assert "excluded_count" not in q_fam
        # `--all-sources` cannot escape the view.
        q_all = query.query(st, "Shared", all_sources=True, view="family")
        assert {it["ref"] for it in q_all["items"]} == {"concepts/shared.md", "projects/house/index.md", "cal:c1"}
        # Scopes inside the view work; scopes outside fail closed with identical error (no private source oracle!).
        assert [it["ref"] for it in query.query(st, "Shared", scope="concepts", view="family")["items"]] == [
            "concepts/shared.md"
        ]
        assert [it["ref"] for it in query.query(st, "Shared", scope="cal", view="family")["items"]] == ["cal:c1"]
        with pytest.raises(InputError):
            query.query(st, "Shared", scope="bank", view="family")
        with pytest.raises(InputError):
            query.query(st, "Shared", scope="concepts/aa-private.md", view="family")
        with pytest.raises(InputError):
            query.query(st, "Shared", scope="actions", view="family")
        # Extensionless `--scope concepts/shared` MUST NOT widen to `concepts/shared/secret.md` when only `concepts/shared.md` is allowlisted!
        q_stem = query.query(st, "Shared", scope="concepts/shared", view="family")
        assert [it["ref"] for it in q_stem["items"]] == ["concepts/shared.md"]
        assert query.query(st, "escape", scope="concepts/shared", view="family")["items"] == []
        # `--links-to` must not probe out-of-view note existence (`concepts/aa-private` -> `concepts/aa-private.md`).
        assert query.query(st, links_to="concepts/aa-private", view="family")["items"] == []
        # Notes-only view returns 0 hits for `--kind memory`.
        assert query.query(st, "Shared", kind="memory", view="notes-only")["items"] == []

        # 2. `read --view`: allows view notes, bundle files, view sources, and skips out-of-view alias collisions!
        r_note = reader.read_target(st, "concepts/shared.md", view="family")
        assert (r_note["ref"], r_note["view"]) == ("concepts/shared.md", "family")
        assert reader.read_target(st, "projects/house/floorplan.txt", view="family")["kind"] == "file"
        assert reader.read_target(st, "cal:c1", view="family")["record"]["title"] == "Plumber"
        # `concepts/aa-private.md` sorts before `concepts/shared.md`, yet `shared-alias` MUST resolve to `concepts/shared.md`!
        assert reader.read_target(st, "shared-alias", view="family")["ref"] == "concepts/shared.md"
        assert reader.read_target(st, "topic:shared", view="family")["ref"] == "concepts/shared.md"
        # Out-of-view notes, memory sources, namespaced aliases, and cross-brain targets are blocked fail-closed without an oracle.
        for blocked_target in (
            "concepts/aa-private.md",
            "concepts/shared/secret.md",
            "bank:b1",
            "acct:main",
            "bf://sib/concepts/welcome.md",
            "../sib/concepts/welcome.md",
            "sib/concepts/welcome.md",
            "actions/trip/inputs/passport.txt",
        ):
            with pytest.raises(InputError):
                reader.read_target(st, blocked_target, view="family")
        # Even a view allowing `actions` blocks `actions/*/**/{inputs,outputs}` case-insensitively (APFS protection).
        assert refs.is_action_io_path("actions/trip/Inputs/passport.txt") is True
        assert refs.is_action_io_path("actions/trip/OUTPUTS/report.md") is True
        assert refs.is_cross_brain_note_path("actions/trip/Inputs/passport.txt") is False
        for io_target in ("actions/trip/inputs/passport.txt", "actions/trip/Inputs/passport.txt"):
            with pytest.raises(InputError):
                reader.read_target(st, io_target, view="actions-view")
        with pytest.raises(InputError):
            reader.read_target(st, "sib/actions/trip/Inputs/passport.txt")
        with pytest.raises(Error, match="not found"):
            reader.read_target(st, "bank-only-alias", view="family")

        # 3. `review --view`: evaluates ONLY view notes (both full & `--ref`) and excludes private note/memory evidence from `newer`.
        rev = review.review(st, now=datetime(2026, 12, 10, tzinfo=UTC), view="family")
        assert rev["view"] == "family"
        assert [it["ref"] for it in rev["stale"]] == ["concepts/shared.md"]
        assert rev["stale"][0]["newer"] == ["cal:c1"]
        rev_ref = review.review(st, refs=("concepts/shared.md",), now=datetime(2026, 12, 10, tzinfo=UTC), view="family")
        assert [it["ref"] for it in rev_ref["stale"]] == ["concepts/shared.md"]
        assert rev_ref["stale"][0]["newer"] == ["cal:c1"]
        with pytest.raises(InputError):
            review.review(st, refs=("concepts/aa-private.md",), view="family")

    assert engine.build(st)["ok"]

    # 4. `status --view`: reports ONLY view counts, rejects `--loops`, ignores out-of-view unbuilt notes & symlinks, and detects deleted view sources.
    st.write("concepts/aa-private.md", b"---\ntype: concept\nstatus: stable\n---\n# Modified Private\n")
    (st.root / "projects" / "private-link.md").symlink_to(st.root / "bf.yaml")
    (st.root / "memories" / "hidden-link.jsonl").symlink_to(st.root / "bf.yaml")
    try:
        st_view = status.status_summary(st, view="family")
        assert st_view["view"] == "family"
        assert st_view["ok"] is True
        assert st_view["problems"] == []
        assert st_view["counts"] == {"notes": 2, "memories": 1, "sources": 1, "loops": 0}
        assert st_view["unbuilt_notes"] == []
        assert "view=family" in render.format_status_text(st_view, color=False)
        assert query.query(st, "Shared", view="family")["ok"] is True
        assert reader.read_target(st, "shared-alias", view="family")["ref"] == "concepts/shared.md"
        assert review.review(st, view="family")["problems"] == []
    finally:
        (st.root / "projects" / "private-link.md").unlink()
        (st.root / "memories" / "hidden-link.jsonl").unlink()
    with pytest.raises(InputError, match="--loops"):
        status.status_summary(st, include_loops=True, view="family")

    # Deleting a view-allowed source marks `index_stale: true` consistently across `status`, `review`, and `query`.
    cal_bytes = (st.root / "memories" / "cal.jsonl").read_bytes()
    (st.root / "memories" / "cal.jsonl").unlink()
    try:
        assert status.status_summary(st, view="family").get("index_stale") is True
        assert review.review(st, view="family").get("index_stale") is True
    finally:
        st.write("memories/cal.jsonl", cal_bytes, mode=0o600)
        assert engine.build(st)["ok"]

    # 5. CLI & `BF_VIEW` confinement: blocks write/admin commands, refuses overriding `BF_VIEW`, and refuses overriding `BF_BRAIN`.
    cli = run_cli.bind(st.root)
    assert cli.json(["status", "--view", "family"])["view"] == "family"
    monkeypatch.setenv("BF_VIEW", "family")
    monkeypatch.setenv("BF_BRAIN", str(st.root))
    assert cli.json(["query", "Shared"])["view"] == "family"
    assert cli.json(["read", "concepts/shared.md", "--view", "family"])["ref"] == "concepts/shared.md"
    cli.fail(["read", "concepts/shared.md", "--view", "notes-only"], code=2)
    run_cli.fail(["--brain", str(sib.root), "status"], code=2)
    cli.fail(["status", "--watch"], code=2)
    for forbidden_cmd in (
        ["build"],
        ["ingest", "cal"],
        ["emit", "custom.ev"],
        ["events"],
        ["logs"],
        ["check"],
        ["state", "prune"],
    ):
        cli.fail(forbidden_cmd, code=2)

    # Broken `bf.yaml` under `BF_VIEW` still rejects `--loops` and omits `events_seq`.
    bad_yaml_bak = (st.root / "bf.yaml").read_bytes()
    st.write("bf.yaml", b"version: 999\nname: broken\n")
    try:
        with pytest.raises(InputError, match="--loops"):
            status.status_summary(st, include_loops=True)
        err_st = status.status_summary(st)
        assert err_st["ok"] is False
        assert err_st["view"] == "family"
        assert err_st["events_seq"] == 0
    finally:
        st.write("bf.yaml", bad_yaml_bak)

    # Invalid view configs (empty notes+sources, action inputs, dotfiles) are rejected by `bf.yaml` schema/parser.
    for bad_view in (
        "views:\n  bad:\n    description: No allowlist\n",
        "views:\n  bad:\n    notes: [actions/trip/inputs]\n",
        "views:\n  bad:\n    notes: [concepts/.hidden.md]\n",
        "views:\n  bad:\n    sources: [concepts]\n",
    ):
        st.write("bf.yaml", f"version: {FORMAT}\nname: home-brain\n{bad_view}".encode())
        with pytest.raises(Error):
            config.load(st)


def test_ported_review_fixes_env_secrets_rename_forgotten_and_max_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify ported Phase-1 security & reliability fixes (blocked env, whitespace secrets, rename staleness, forgotten snapshot guard, MAX_FILE)."""
    for key in ("TMPDIR", "VIRTUAL_ENV", "CDPATH", "EXECIGNORE", "GLOBIGNORE", "FTP_PROXY", "HOSTALIASES", "LOCPATH"):
        assert config.is_blocked_env_key(key)
    assert "opaque-secret-123" in models.normalize_secrets(("  opaque-secret-123  ",))
    age_key = "AGE-SECRET-KEY-" + "1" + ("Q" * 52)
    assert "[REDACTED]" in models.redact_secrets(f"key={age_key}")

    # Brain rename invalidates read-only SQLite index, and URL `#fragment` aliases stay exact across FTS5 & scan.
    st = make_brain(tmp_path, "oldname")
    st.write(
        "concepts/alice.md",
        b"---\ntype: concept\nstatus: stable\nupdated: 2026-11-01\nreview_aliases: true\n"
        b"entity: person:alice\n"
        b"aliases: [repo:demo, team:core, 'https://example.com/spec#part-2']\n"
        b"---\n# Alice\n",
    )
    st.write(
        "concepts/z-spec.md",
        b"---\ntype: concept\nstatus: stable\nupdated: 2026-11-01\n"
        b"aliases: ['https://example.com/spec']\n---\n# Spec\n",
    )
    assert engine.build(st)["ok"]
    records.ingest(
        st,
        "feed",
        json.dumps(
            [
                {
                    "id": "m1",
                    "title": "Mentions Alice",
                    "updated": "2026-12-01T10:00:00Z",
                    "links": ["person:alice"],
                },
                {
                    "id": "m2",
                    "title": "Links Spec Fragment",
                    "updated": "2026-12-02T10:00:00Z",
                    "links": ["https://example.com/spec#part-2"],
                },
            ]
        ).encode(),
    )
    for drop_idx in (False, True):
        if drop_idx:
            (st.root / ".bf" / "cache" / index.INDEX_NAME).unlink()
        assert reader.read_target(st, "person:alice")["ref"] == "concepts/alice.md"
        assert reader.read_target(st, "repo:demo")["ref"] == "concepts/alice.md"
        assert reader.read_target(st, "team:core")["ref"] == "concepts/alice.md"
        assert reader.read_target(st, "https://example.com/spec")["ref"] == "concepts/z-spec.md"
        assert reader.read_target(st, "https://example.com/spec#part-2")["ref"] == "concepts/alice.md"
        assert {it["ref"] for it in query.query(st, links_to="concepts/alice.md")["items"]} == {"feed:m1", "feed:m2"}
        assert {it["ref"] for it in query.query(st, links_to="https://example.com/spec#part-2")["items"]} == {
            "feed:m1",
            "feed:m2",
        }
        assert query.query(st, links_to="https://example.com/spec#other")["items"] == []
        assert [it["ref"] for it in query.query(st, links_to="concepts/z-spec.md")["items"]] == ["feed:m2"]
        rev_frag = review.review(st, now=datetime(2026, 12, 10, tzinfo=UTC))
        alice_stale = next(it for it in rev_frag["stale"] if it["ref"] == "concepts/alice.md")
        assert set(alice_stale["newer"]) == {"feed:m1", "feed:m2"}

    assert engine.build(st)["ok"]
    st.write("bf.yaml", f"version: {FORMAT}\nname: newname\n".encode())
    res_ren = reader.read_target(st, "team:core")
    assert (res_ren["brain"], res_ren["ref"]) == ("newname", "concepts/alice.md")
    q_ren = query.query(st, links_to="concepts/alice.md")
    assert q_ren["index_stale"] is True
    assert q_ren["engine"] == "scan"
    assert status.status_summary(st)["index_stale"] is True

    # Snapshot removal guard excludes `.forgotten` IDs.
    assert records.ingest(st, "solo", b'[{"id":"one","title":"One","text":"only"}]', mode="snapshot")["ok"]
    st.write("memories/solo.forgotten", b"one\n", mode=0o600)
    res_solo = records.ingest(st, "solo", b'[{"id":"one","title":"One","text":"only"}]', mode="snapshot")
    assert (res_solo["ok"], res_solo["records"], res_solo["removed"], res_solo["forgotten"]) == (True, 0, 1, 1)

    # `_write_notes_file` enforces `MAX_FILE`.
    monkeypatch.setattr(models, "MAX_FILE", 32)
    with pytest.raises(Error, match="exceeds 32 bytes"):
        engine._write_notes_file(  # noqa: SLF001
            st,
            engine._BuildAccum(  # noqa: SLF001
                existing={},
                existing_order=[],
                existing_clean=True,
                has_notes_file=False,
                desired={"concepts/a.md": b"x" * 64},
                written=1,
            ),
            removed=0,
        )

    # Linear-time markdown bad-attr and footnote-ref parsing.
    t0 = time.monotonic()
    markdown.compile_note(
        "concepts/p.md", b"---\ntype: guide\nstatus: stable\n---\n# P\n\n" + b"{#a?" * 6000, brain_name="b"
    )
    markdown.compile_note(
        "concepts/f.md", b"---\ntype: guide\nstatus: stable\n---\n# F\n\n" + b"[^" * 6000, brain_name="b"
    )
    assert time.monotonic() - t0 < 1.0
