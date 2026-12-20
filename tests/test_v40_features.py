"""Red-green tests for v40.0.0 security, durability, token efficiency, groups, and state kv features."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest

from bf import config, engine, models, views
from bf.storage import Store


def _write_brain(root: Path, yaml_body: str) -> Store:
    root.mkdir(parents=True, exist_ok=True)
    (root / "bf.yaml").write_text(f"version: {models.FORMAT}\nname: demo\ntimezone: UTC\n{yaml_body}", encoding="utf-8")
    return Store(root)


# ---------------------------------------------------------------------------
# Step 1: P0 view export hardening + 3.1 fail-closed live --view with exclude_attrs
# ---------------------------------------------------------------------------


def test_view_export_rejects_dotdot_and_symlink_targets(tmp_path: Path) -> None:
    src = tmp_path / "src"
    (src / "concepts").mkdir(parents=True)
    (src / "concepts" / "a.md").write_text(
        "---\ntype: concept\nstatus: stable\ndescription: Public\n---\n# A\nHello\n",
        encoding="utf-8",
    )
    store = _write_brain(src, "views:\n  pub:\n    notes: [concepts/a.md]\n")

    # Reject '..' before ancestor/resolve checks.
    with pytest.raises(models.InputError, match=r"\.\."):
        views.export_view(store, "pub", str(tmp_path / "foo" / ".." / "bar"))

    # Reject symlink ancestor.
    real_dir = tmp_path / "real_dir"
    real_dir.mkdir()
    link_dir = tmp_path / "link_dir"
    link_dir.symlink_to(real_dir)
    with pytest.raises(models.InputError, match="symlink"):
        views.export_view(store, "pub", str(link_dir / "out"))

    # Reject symlink marker inside existing destination.
    dest = tmp_path / "dest"
    dest.mkdir()
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps({"bf_view_export": 1}), encoding="utf-8")
    (dest / ".bf-view-export.json").symlink_to(outside)
    with pytest.raises((models.InputError, models.Error)):
        views.export_view(store, "pub", str(dest))

    # Reject symlink leaf note inside source view (skipped=None fails closed).
    (src / "concepts" / "sym.md").symlink_to(src / "concepts" / "a.md")
    with pytest.raises(models.Error, match="symlink"):
        views.export_view(store, "pub", str(tmp_path / "clean_out"))


def test_view_export_ast_scrubbing_frontmatter_setext_lists_and_classes(tmp_path: Path) -> None:
    src = tmp_path / "src"
    (src / "concepts").mkdir(parents=True)
    (src / "concepts" / "full-private.md").write_text(
        "---\ntype: concept\nstatus: stable\nscope: private\ndescription: Whole secret note\n---\n# Secret\nHidden\n",
        encoding="utf-8",
    )
    (src / "concepts" / "mixed.md").write_text(
        """---
type: concept
status: stable
description: Mixed note
---
# Public title

Intro line.

  ## Indented ATX Secret {: scope=private}

Indented secret body.

Public Setext
-------------

Visible paragraph start
still secret on line two {: scope=private}

- Public bullet
- Private parent {: scope=private}
  - Indented secret child
  - Another secret child
- Multi-line private task
  continuation {: .private-cls}
- Keep code `{: scope=private}` visible

Setext Secret {: class="public private"}
=============

Under setext secret.
""",
        encoding="utf-8",
    )
    store = _write_brain(
        src,
        """
views:
  shared:
    notes: [concepts]
    exclude_attrs:
      scope: private
      class: [private, private-cls]
""",
    )
    dest = tmp_path / "out"
    res = views.export_view(store, "shared", str(dest))
    assert res["ok"] is True
    assert res["notes"] == 1
    assert not (dest / "concepts" / "full-private.md").exists()
    text = (dest / "concepts" / "mixed.md").read_text(encoding="utf-8")
    assert "Public title" in text
    assert "Intro line." in text
    assert "Public Setext" in text
    assert "Public bullet" in text
    assert "Keep code `{: scope=private}` visible" in text
    for forbidden in (
        "Indented ATX Secret",
        "Indented secret body.",
        "Visible paragraph start",
        "still secret on line two",
        "Private parent",
        "Indented secret child",
        "Another secret child",
        "Multi-line private task",
        "continuation",
        "Setext Secret",
        "Under setext secret.",
    ):
        assert forbidden not in text, f"leaked: {forbidden!r}"

    # Verify list attribute values match in _attrs_match.
    assert views._attrs_match({"scope": ["public", "private"]}, {"scope": ("private",)}) is True  # noqa: SLF001
    assert views._attrs_match({"class": "foo bar"}, {"class": ("bar",)}) is True  # noqa: SLF001
    assert views._attrs_match({"class": ["foo baz"]}, {"class": ("baz",)}) is True  # noqa: SLF001
    assert views._attrs_match({"class": "foobar"}, {"class": ("bar",)}) is False  # noqa: SLF001

    # Preserve 4-space indented CommonMark code blocks containing {: scope=private}.
    code_note = src / "concepts" / "indented-code.md"
    code_note.write_text(
        "---\ntype: concept\nstatus: stable\ndescription: Code block\n---\n# Code\n\n    {: scope=private}\n",
        encoding="utf-8",
    )
    code_out = tmp_path / "code_out"
    views.export_view(store, "shared", str(code_out))
    assert "    {: scope=private}" in (code_out / "concepts" / "indented-code.md").read_text(encoding="utf-8")

    # Missing intermediate parent dirs created with mode 0700.
    nested = tmp_path / "p1" / "p2" / "nested_out"
    views.export_view(store, "shared", str(nested))
    assert stat.S_IMODE((tmp_path / "p1").stat().st_mode) == 0o700
    assert stat.S_IMODE((tmp_path / "p1" / "p2").stat().st_mode) == 0o700
    assert stat.S_IMODE(nested.stat().st_mode) == 0o700


def test_view_export_fails_closed_on_corrupt_memory_preserves_search_exclude_and_rolls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "src"
    (src / "concepts").mkdir(parents=True)
    (src / "memories").mkdir(parents=True)
    (src / "concepts" / "a.md").write_text(
        "---\ntype: concept\nstatus: stable\ndescription: A\n---\n# A\nPublic text\n",
        encoding="utf-8",
    )
    (src / "memories" / "feed.jsonl").write_text(
        json.dumps({"id": "1", "source": "feed", "kind": "memory", "title": "Ok", "text": "Public"}) + "\n",
        encoding="utf-8",
    )
    store = _write_brain(
        src,
        """
sources:
  feed:
    search: exclude
views:
  shared:
    notes: [concepts/a.md]
    sources: [feed]
    exclude_attrs:
      scope: private
""",
    )
    dest = tmp_path / "dest"
    views.export_view(store, "shared", str(dest))
    assert "search: exclude" in (dest / "bf.yaml").read_text(encoding="utf-8")

    # Corrupt memory JSONL fails closed rather than silently dropping lines.
    (src / "memories" / "feed.jsonl").write_text(
        json.dumps({"id": "1", "source": "feed", "kind": "memory", "title": "Ok", "text": "Public"}) + "\n{bad\n",
        encoding="utf-8",
    )
    with pytest.raises(models.Error, match="invalid JSON"):
        views.export_view(store, "shared", str(dest), force=True)

    # Restore valid memory; simulate engine.build index_warning -> must fail closed and keep previous export intact.
    (src / "memories" / "feed.jsonl").write_text(
        json.dumps({"id": "1", "source": "feed", "kind": "memory", "title": "Updated", "text": "New"}) + "\n",
        encoding="utf-8",
    )
    prev_marker = (dest / ".bf-view-export.json").read_text(encoding="utf-8")

    def _warn_build(_store: Store, **_kw: Any) -> dict[str, Any]:
        return {"ok": True, "index_warning": "sqlite disk full"}

    monkeypatch.setattr(engine, "build", _warn_build)
    with pytest.raises(models.Error, match="sqlite disk full"):
        views.export_view(store, "shared", str(dest), force=True)
    assert (dest / ".bf-view-export.json").read_text(encoding="utf-8") == prev_marker


def test_live_view_and_loop_view_reject_exclude_attrs(tmp_path: Path) -> None:
    src = tmp_path / "src"
    store = _write_brain(
        src,
        """
views:
  scrubbed:
    notes: [concepts]
    exclude_attrs:
      scope: private
""",
    )
    cfg = config.load(store)
    with pytest.raises(models.InputError, match="bf view export"):
        config.resolve_view(cfg, "scrubbed")

    bad_loop = tmp_path / "bad_loop"
    bad_store = _write_brain(
        bad_loop,
        """
views:
  scrubbed:
    notes: [concepts]
    exclude_attrs:
      scope: private
loops:
  worker:
    view: scrubbed
    run: [echo, hi]
""",
    )
    with pytest.raises(models.Error, match="bf view export"):
        config.load(bad_store)


def test_view_export_uses_destination_keyed_lock(tmp_path: Path) -> None:
    src = tmp_path / "src"
    (src / "concepts").mkdir(parents=True)
    (src / "concepts" / "a.md").write_text(
        "---\ntype: concept\nstatus: stable\ndescription: A\n---\n# A\nOk\n",
        encoding="utf-8",
    )
    store = _write_brain(src, "views:\n  pub:\n    notes: [concepts/a.md]\n")
    d1, d2 = tmp_path / "d1", tmp_path / "d2"
    views.export_view(store, "pub", str(d1))
    views.export_view(store, "pub", str(d2))
    lock_names = sorted(p.name for p in (src / ".bf" / "locks").glob("view-*.lock"))
    assert len(lock_names) == 2
    assert all(name != "view-pub.lock" for name in lock_names)
    assert (d1 / ".bf-view-export.json").is_file()


# ---------------------------------------------------------------------------
# Step 2: 1.1 reader_filter O(N) DoS + 2.1 query scoring, section_bytes,
#         secondary anchors, read --match -C/--context, record --outline
# ---------------------------------------------------------------------------


def test_reader_filter_linear_time_on_adversarial_brackets_and_backticks() -> None:
    import time

    from bf import reader_filter

    payloads = [
        "[" * 50_000,
        "[a](" * 25_000 + ")" * 24_999,
        "`" * 50_000,
        "![img](" + "(" * 25_000,
        "[x](" + "<" * 25_000,
    ]
    for payload in payloads:
        t0 = time.monotonic()
        stripped = reader_filter.strip_markdown_urls(payload)
        lmap = reader_filter.extract_link_map(payload)
        elapsed = time.monotonic() - t0
        assert elapsed < 0.5, f"quadratic blowup ({elapsed:.2f}s) on len={len(payload)}"
        assert isinstance(stripped, str)
        assert isinstance(lmap, dict)


def test_reader_filter_apostrophes_and_quoted_titles() -> None:
    from bf import reader_filter

    sample = (
        "It's [docs](https://example.com) and that's [more](https://example.org) "
        "(don't skip [link](https://example.net) it's live). [a](https://example.com \"title ) here\")"
    )
    stripped = reader_filter.strip_markdown_urls(sample)
    assert stripped == "It's docs and that's more (don't skip link it's live). a"
    lmap = reader_filter.extract_link_map(sample)
    assert list(lmap.values()) == ["https://example.com", "https://example.org", "https://example.net"]


def test_read_match_context_and_record_outline(tmp_path: Path) -> None:
    from bf import reader, reader_filter, render_text

    md = """# Guide

## Alpha

First alpha block.

Needle match block here.

Third alpha block.

Fourth alpha block.

## Beta

Beta should never leak into Alpha context.

| Key | Val |
| --- | --- |
| r1  | one |
| r2  | needle |
| r3  | three |
"""
    matched, count = reader_filter.filter_matching_blocks(md, "needle", context=1)
    assert count == 2
    assert "First alpha block." in matched
    assert "Needle match block here." in matched
    assert "Third alpha block." in matched
    assert "Fourth alpha block." not in matched
    assert "Beta should never leak" not in matched
    assert "| Key | Val |" in matched
    assert "| r1  | one |" in matched
    assert "| r2  | needle |" in matched
    assert "| r3  | three |" in matched

    # Wire through bf read validation & record --outline headings.
    src = tmp_path / "src"
    (src / "concepts").mkdir(parents=True)
    (src / "memories").mkdir(parents=True)
    (src / "concepts" / "guide.md").write_text(
        "---\ntype: concept\nstatus: stable\ndescription: Guide\n---\n" + md,
        encoding="utf-8",
    )
    (src / "memories" / "docs.jsonl").write_text(
        json.dumps(
            {
                "id": "d1",
                "ref": "docs:d1",
                "source": "docs",
                "kind": "memory",
                "title": "Runbook",
                "text": "# Runbook\n\n## Install\n\nStep one.\n\n## Deploy\n\nStep two.\n",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    store = _write_brain(src, "")
    engine.build(store)

    # --context requires --match
    with pytest.raises(models.InputError, match="--match"):
        reader.validate_read_args("concepts/guide.md", context=1)

    res_ctx = reader.read_target(store, "concepts/guide.md", match="needle", context=1)
    assert res_ctx["match_count"] == 2
    assert "First alpha block." in res_ctx["record"]["text"]
    assert "Third alpha block." in res_ctx["record"]["text"]
    assert "Fourth alpha block." not in res_ctx["record"]["text"]

    # Record --outline extracts Markdown headings
    ol = reader.read_target(store, "docs:d1", outline=True)
    assert [h["id"] for h in ol["headings"]] == ["runbook", "install", "deploy"]
    assert ol["headings"][1]["bytes"] > 0
    assert ol["headings"][2]["title"] == "Deploy"
    ol_txt = render_text.format_query_text({"engine": "fts5", "items": []}, color=False)
    assert "0 result(s)" in ol_txt


def test_query_scores_multi_term_sections_and_reports_section_bytes_and_secondary_anchors(tmp_path: Path) -> None:
    from bf import query as bf_query
    from bf import render_text

    src = tmp_path / "src"
    (src / "concepts").mkdir(parents=True)
    (src / "concepts" / "arch.md").write_text(
        """---
type: concept
status: stable
description: Architecture overview
---
# Architecture

## Overview

Brief overview mentioning caching once.

## Token Caching Strategy

Detailed explanation of token caching strategy and exact phrase match behavior.
More details padding out the section size so section_bytes is realistic.

## Fallback Caching

Another section mentioning caching and token limits separately.
""",
        encoding="utf-8",
    )
    store = _write_brain(src, "")
    engine.build(store)

    res = bf_query.query(store, "token caching")
    assert res["count"] == 1
    item = res["items"][0]
    # Must prefer the section matching both terms + exact phrase over earlier "Overview" (1 term).
    assert item["anchor"] == "token-caching-strategy"
    assert item["section_bytes"] > 0
    assert item["section_bytes"] < item["bytes"]
    assert "anchors" in item
    assert item["anchors"][0] == "token-caching-strategy"
    assert "fallback-caching" in item["anchors"]
    assert "overview" in item["anchors"]
    assert len(item["anchors"]) == 3

    rendered = render_text.format_query_text(res, color=False)
    assert "concepts/arch.md#token-caching-strategy" in rendered
    assert "~" in rendered  # shows section ~size even on anchored hits
    assert "+#" in rendered  # shows secondary anchor hint


# ---------------------------------------------------------------------------
# Step 3: 4.1 groups, plain concurrency, 1 MiB cache; 5.1 durable self-healing
#         logs, dead_lettered attention, first_failed_at, exit 75; 6.1 state kv;
#         8.1 remove state ack; e orphan locks & dead brain_name param
# ---------------------------------------------------------------------------


def test_groups_inheritance_override_plain_concurrency_and_1mib_cache(tmp_path: Path) -> None:
    src = tmp_path / "src"
    store = _write_brain(
        src,
        """
concurrency:
  default: 4
  sensors: 2
views:
  ro:
    notes: [concepts]
groups:
  sensor:
    pool: sensors
    timeout: 2m
    active_hours: "07:00-22:00"
    ingest:
      mode: snapshot
      search: exclude
    window:
      backfill: 7d
      overlap: 5m
    view: ro
    env:
      SHARED_A: "from-group"
      SHARED_B: "from-group"
    env_from: [GROUP_KEY]
loops:
  s1:
    group: sensor
    when: 1h
    run: [echo, ok]
    env:
      SHARED_B: "from-loop"
    env_from: [LOOP_KEY]
  s2:
    group: sensor
    ingest: false
    timeout: 10m
    run: [echo, ok]
  d1:
    group: sensor
    mode: daemon
    run: [echo, ok]
""",
    )
    cfg = config.load(store)
    assert not hasattr(cfg, "pool_timeouts")
    assert cfg.pools == {"default": 4, "sensors": 2}
    s1 = cfg.loops["s1"]
    assert s1.pool == "sensors"
    assert s1.timeout == 120
    assert s1.schedules[0].active_hours == (7 * 60, 22 * 60)
    assert (s1.ingest, s1.ingest_mode, s1.search_exclude) == ("s1", "snapshot", True)
    assert (s1.backfill, s1.overlap) == (7 * 86400, 300)
    assert s1.view == "ro"
    assert dict(s1.env) == {"SHARED_A": "from-group", "SHARED_B": "from-loop"}
    assert s1.env_from == ("GROUP_KEY", "LOOP_KEY")

    # ingest: false opts out cleanly; timeout overrides group default.
    s2 = cfg.loops["s2"]
    assert s2.ingest == ""
    assert s2.timeout == 600

    # daemon inherits view/env/env_from only (not pool/timeout/ingest/window/active_hours).
    d1 = cfg.loops["d1"]
    assert d1.view == "ro"
    assert d1.ingest == ""
    assert d1.env["SHARED_A"] == "from-group"

    # Reject old concurrency.<pool> object syntax.
    bad = tmp_path / "bad_conc"
    bad_store = _write_brain(bad, "concurrency:\n  sensors:\n    workers: 2\n")
    with pytest.raises(models.Error):
        config.load(bad_store)

    # Config > 64 KiB hits the 1 MiB (len, sha256) cache.
    big = tmp_path / "big"
    pad = "\n".join(f"  p-{i}: {{description: '{'x' * 80}', run: [echo, ok]}}" for i in range(600))
    big_store = _write_brain(big, f"loops:\n{pad}\n")
    raw_len = big_store.stat("bf.yaml").st_size
    assert raw_len > 65536
    assert config.load(big_store) is config.load(big_store)


def test_durable_self_healing_logs_and_check_tail_audit(tmp_path: Path) -> None:
    from bf import verify

    src = tmp_path / "src"
    store = _write_brain(src, "loops:\n  worker:\n    run: [echo, ok]\n")
    store.append_log("worker", models.log_line("first", loop="worker"))
    log_path = src / "logs" / "worker.jsonl"
    assert (src / ".bf" / "locks" / "log-worker.lock").is_file()
    assert not (src / ".bf" / "logs.lock").exists()

    # Corrupt tail with NUL bytes + partial JSON line -> bf check warns.
    with log_path.open("ab") as fh:
        fh.write(b'\x00\x00{"partial": ')
    chk = verify.validate(store, only="config")
    assert any("tail" in p.lower() for p in chk["problems"])

    # Next append self-heals dirty tail automatically.
    store.append_log("worker", models.log_line("second", loop="worker"))
    raw = log_path.read_bytes()
    assert b"\x00" not in raw
    rows = [json.loads(ln) for ln in raw.decode("utf-8").splitlines() if ln.strip()]
    assert [r["message"] for r in rows] == ["first", "second"]


def test_dead_letter_attention_first_failed_at_and_exit_75(tmp_path: Path) -> None:
    from datetime import UTC, datetime, timedelta

    from bf import loop_exec, loops, render, state, status

    src = tmp_path / "src"
    store = _write_brain(
        src,
        """
loops:
  ev:
    when:
      - event: job.go
    run: [python3, -c, "import sys; sys.exit(1)"]
  defer-job:
    when: 1h
    run: [python3, -c, "import sys; print('offline', file=sys.stderr); sys.exit(75)"]
""",
    )
    t0 = datetime(2026, 12, 20, 10, 0, tzinfo=UTC)
    loop_exec.record_run(store, "ev", "r1", models.now_utc(t0), ended=t0, dur_ms=1, code=1, err_msg="boom1")
    s1 = state.read_unit_state(store, "ev")
    assert s1 is not None
    assert s1["first_failed_at"] == models.now_utc(t0)

    t1 = t0 + timedelta(minutes=10)
    loop_exec.record_run(store, "ev", "r2", models.now_utc(t1), ended=t1, dur_ms=1, code=1, err_msg="boom2")
    s2 = state.read_unit_state(store, "ev")
    assert s2 is not None
    assert s2["first_failed_at"] == models.now_utc(t0)

    # Clear error state via reset --errors clears first_failed_at and dead_lettered.
    state.save_unit_state(
        store,
        {
            **s2,
            "status": "ok",
            "consecutive_failures": 0,
            "dead_lettered": 2,
            "last_dead_letter_seq": 15,
            "error": "",
        },
    )
    st = status.status_summary(store, include_loops=True, now=t1)
    assert st["ok"] is False
    assert any(
        a["name"] == "ev" and a["reason"] == "dead_lettered" and a["dead_lettered"] == 2 for a in st["attention"]
    )
    assert any("dead-lettered" in p for p in st["problems"])

    state.reset_loops(store, ["ev"], errors_only=True, now=t1)
    s3 = state.read_unit_state(store, "ev")
    assert s3 is not None
    assert s3["first_failed_at"] == ""
    assert s3["dead_lettered"] == 0

    # bf run --due exits ok=True when a loop exits 75 (deferred).
    run_res = loops.run_loops(store, ["defer-job"], now=t1)
    assert run_res["ok"] is True
    assert run_res["results"][0]["status"] == "deferred"

    # render._reason_detail renders 'deferred overdue' + error detail.
    detail = render._reason_detail(  # noqa: SLF001
        "overdue",
        {"status": "deferred", "error": "offline"},
        default_err="failed",
        wrap_degraded=False,
        state="deferred",
    )
    assert "deferred overdue" in detail
    assert "offline" in detail


def test_state_kv_roundtrip_cli_removed_ack_orphan_locks_and_refs(tmp_path: Path) -> None:
    import subprocess
    import sys

    from bf import refs, state

    src = tmp_path / "src"
    store = _write_brain(
        src,
        """
sources:
  kept: {}
loops:
  worker:
    run: [echo, ok]
""",
    )
    assert not hasattr(state, "ack_loop_state")
    # CLI rejects removed `bf state ack`.
    env = {**os.environ, "BF_BRAIN": str(src)}
    ack_proc = subprocess.run(
        [sys.executable, "-m", "bf", "state", "ack", "worker"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert ack_proc.returncode == 2

    # bf state kv set / get / del via CLI + BF_LOOP env.
    r_set = subprocess.run(
        [sys.executable, "-m", "bf", "state", "kv", "set", "--loop", "worker", "cursor", "42", "--json"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert r_set.returncode == 0, r_set.stderr
    kv_file = src / ".bf" / "state" / "worker" / "kv.json"
    assert stat.S_IMODE(kv_file.stat().st_mode) == 0o600
    r_get = subprocess.run(
        [sys.executable, "-m", "bf", "state", "kv", "get", "cursor"],
        capture_output=True,
        text=True,
        env={**env, "BF_LOOP": "worker"},
        check=False,
    )
    assert r_get.returncode == 0
    assert json.loads(r_get.stdout)["value"] == 42
    r_del = subprocess.run(
        [sys.executable, "-m", "bf", "state", "kv", "del", "--loop", "worker", "cursor"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert r_del.returncode == 0
    assert json.loads(r_del.stdout)["deleted"] is True

    # Orphan source-*.lock, log-*.lock, and view-*.lock are pruned.
    locks_dir = src / ".bf" / "locks"
    locks_dir.mkdir(parents=True, exist_ok=True)
    locks_dir.chmod(0o700)
    for nm in ("source-gone.lock", "source-kept.lock", "log-gone.lock", "view-deadbeef.lock"):
        p = locks_dir / nm
        p.write_bytes(b"")
        p.chmod(0o600)
    pruned = state.prune_state(store)
    assert "source-gone.lock" in pruned["pruned"]["locks"]
    assert "log-gone.lock" in pruned["pruned"]["locks"]
    assert "view-deadbeef.lock" in pruned["pruned"]["locks"]
    assert "source-kept.lock" not in pruned["pruned"]["locks"]
    assert (locks_dir / "source-kept.lock").exists()

    # Dead brain_name param removed from refs.strip_local_uri / link_match_targets.
    import inspect

    assert "brain_name" not in inspect.signature(refs.strip_local_uri).parameters
    assert "brain_name" not in inspect.signature(refs.link_match_targets).parameters
