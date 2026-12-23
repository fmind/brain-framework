"""Tests for `bf read`, SQLite FTS5 BM25 + JSONL fallback `bf query`, alias lookup, and fd-safe `proc.drain_tail`."""

from __future__ import annotations

import fcntl
import io
import json
import os
import resource
import shutil
import sqlite3
import subprocess
import sys
import threading
from collections.abc import Generator
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from tests.conftest import CliRunner, make_brain, open_ro, wait_until

from bf import (
    cli,
    config,
    engine,
    events,
    index,
    index_sync,
    loops,
    markdown,
    models,
    proc,
    query,
    reader,
    reader_io,
    records,
    render,
    render_text,
    review,
    schemas,
    state,
    verify,
)
from bf import status as status_m
from bf.models import FORMAT, NOTES_FILE, Error, InputError, terminal
from bf.storage import Store


def test_read_target_urls_anchors_cross_brain_aliases_and_allowlist(tmp_path: Path, brain: Store) -> None:
    with pytest.raises(InputError, match="target is required"):
        reader.read_target(brain, "")
    with pytest.raises(InputError, match="format must be"):
        reader.read_target(brain, "projects/offline.md", fmt="xml")

    sec = reader.read_target(brain, "/projects/offline.md#decision")
    assert sec["ok"] is True
    assert sec["kind"] == "section"
    assert sec["heading"]["title"] == "Decision"
    assert "## Decision" in sec["text"]
    assert "## Next actions" not in sec["text"]
    assert "record" not in sec
    raw_sec = reader.read_target(brain, "/projects/offline.md#decision", fmt="raw")
    assert isinstance(raw_sec, str)
    assert "## Decision" in raw_sec
    assert "## Next actions" not in raw_sec

    ext_sec = reader.read_target(brain, "projects/offline#decision")
    assert ext_sec["heading"]["title"] == "Decision"

    brain.write(
        "concepts/fenced.md",
        b"---\ntype: guide\nstatus: stable\n---\n# Top\n\n## `cmd` flag\n\n"
        b"```python\n# fake comment\n## not a heading\n```\n\nBody.\n\n## Next\n\nOther.\n",
    )
    engine.build(brain)
    fenced_sec = reader.read_target(brain, "concepts/fenced.md#cmd-flag")
    assert "## not a heading" in fenced_sec["text"]
    assert "## Next" not in fenced_sec["text"]

    brain.write(
        "concepts/collisions.md",
        b"---\ntype: guide\nstatus: stable\n---\n# Top\n\n"
        b"## Decisions {#decisions}\n\nWrong plural.\n\n"
        b"## Decision {#decision}\n\nRight singular.\n\n"
        b"## Summary {#intro}\n\nWrong intro.\n\n"
        b"## Summary\n\nRight summary.\n\n"
        b"## Notes\n\nFirst notes.\n\n"
        b"## Notes\n\nSecond notes.\n",
    )
    engine.build(brain)
    assert "Right singular." in reader.read_target(brain, "concepts/collisions.md#decision")["text"]
    assert "Wrong plural." not in reader.read_target(brain, "concepts/collisions.md#decision")["text"]
    assert "Right summary." in reader.read_target(brain, "concepts/collisions.md#summary")["text"]
    assert "Wrong intro." not in reader.read_target(brain, "concepts/collisions.md#summary")["text"]
    assert "Second notes." in reader.read_target(brain, "concepts/collisions.md#notes_1")["text"]
    assert "First notes." not in reader.read_target(brain, "concepts/collisions.md#notes_1")["text"]

    brain.write(
        "concepts/setext.md",
        b"---\ntype: guide\nstatus: stable\n---\n# Top\n\n"
        b"## Cost_benefit & *risk*\n\nInline body.\n\n"
        b"Setext Section\n--------------\n\nSetext body.\n\n"
        b"## [MCP][m]\n\nRef body.\n\n"
        b"## Tail\n\nTail body.\n\n[m]: https://example.com\n",
    )
    engine.build(brain)
    inline_sec = reader.read_target(brain, "concepts/setext.md#cost_benefit-risk")
    assert "Inline body." in inline_sec["text"]
    assert "Setext body." not in inline_sec["text"]
    setext_sec = reader.read_target(brain, "concepts/setext.md#setext-section")
    assert "Setext body." in setext_sec["text"]
    assert "Ref body." not in setext_sec["text"]
    assert "Ref body." in reader.read_target(brain, "concepts/setext.md#mcp")["text"]

    brain.write("actions/att/index.md", b"---\ntype: action\nstatus: open\ncreated: 2026-11-16\n---\n# Att\n")
    brain.write("actions/att/outputs/draft.md", b"# Draft Output\n")
    assert reader.read_target(brain, "actions/att/outputs/draft.md")["kind"] == "file"
    assert reader.read_target(brain, "actions/att/outputs/draft.md", fmt="raw") == "# Draft Output\n"
    with pytest.raises(Error, match="missing anchor"):
        reader.read_target(brain, "actions/att/outputs/draft.md#head")

    for blocked in ("logs/events.jsonl", "Logs/events.jsonl", ".vale.ini", "AGENTS.md", "bf.yaml", ".env"):
        with pytest.raises((InputError, Error)):
            reader.read_target(brain, blocked)

    with pytest.raises(Error, match="missing anchor #nope"):
        reader.read_target(brain, "projects/offline.md#nope")

    rec = reader.read_target(brain, "meetings:decision-1")
    assert rec["ok"] is True
    assert rec["ref"] == "meetings:decision-1"
    assert rec["kind"] == "memory"
    assert rec["path"] == "memories/meetings.jsonl"
    assert rec["record"]["title"] == "Preserve durable evidence"
    assert "offline JSONL retrieval" in reader.read_target(brain, "meetings:decision-1", fmt="raw")
    with pytest.raises(InputError, match="JSON records do not support #fragments"):
        reader.read_target(brain, "meetings:decision-1#.title")

    records.ingest(
        brain,
        "repos",
        json.dumps(
            [
                {"id": "r1", "title": "Brain Repo", "text": "Core repo", "aliases": ["repo:fmind/bf", "brain-core"]},
                {"id": "org/.github/issues/1", "title": "Dot Repo Issue"},
            ]
        ).encode(),
    )
    assert reader.read_target(brain, "repos:org/.github/issues/1")["record"]["title"] == "Dot Repo Issue"
    assert reader.read_target(brain, "repo:fmind/bf")["ref"] == "repos:r1"
    assert reader.read_target(brain, "urn:repo:fmind/bf")["ref"] == "repos:r1"
    assert reader.read_target(brain, "brain-core")["ref"] == "repos:r1"
    assert reader.read_target(brain, "brain-core", fmt="raw") == "Core repo"

    sib_root = tmp_path / "sib"
    engine.init_brain(sib_root, name="sib")
    sib = Store(sib_root)
    sib.write(
        "concepts/topic.md",
        b"---\ntype: guide\nstatus: stable\naliases: [repo:acme/demo]\n---\n# Sib Topic\n\n## Core {#core}\n\nHello sib.\n",
    )
    sib.write("concepts/100%25.md", b"---\ntype: guide\nstatus: stable\n---\n# Literal Percent\n")
    engine.build(sib)
    brain.write("bf.yaml", f"version: {FORMAT}\nname: fixture\nbrains:\n  sib: {sib_root}\n".encode())

    cross = reader.read_target(brain, "sib/concepts/topic#core")
    assert cross["brain"] == "sib"
    assert "Hello sib." in cross["text"]
    cross_pct = reader.read_target(brain, "../sib/concepts/100%2525.md")
    assert cross_pct["brain"] == "sib"
    assert cross_pct["record"]["title"] == "Literal Percent"
    assert reader.read_target(brain, "sib/concepts/topic.md")["record"]["title"] == "Sib Topic"
    records.ingest(
        sib,
        "docs",
        json.dumps([{"id": "a%2Fb", "title": "Encoded Slash"}]).encode(),
    )
    sib.write("actions/a/inputs/secret.txt", b"private\n")
    # Cross-brain reads strictly confine to sibling notes (blocking sibling aliases, memories, and action I/O).
    for denied_cross in (
        "sib/repo:acme/demo",
        "sib/docs:a%2Fb",
        "sib/docs:a%2Fb#.title",
        "sib/memories/docs.jsonl",
        "../sib/memories/docs.jsonl",
        "sib/actions/a/inputs/secret.txt",
        "../sib/actions/a/inputs/secret.txt",
        "bf://sib/concepts/topic.md",
    ):
        with pytest.raises(InputError, match=r"cross-brain|private|bf://"):
            reader.read_target(brain, denied_cross)

    for bad, exc in (
        ("https://example.com", InputError),
        ("../bad/no-such.md", Error),
        ("concepts/missing.md", Error),
        ("meetings:missing", Error),
        ("nonexistent-plain-alias", Error),
    ):
        with pytest.raises(exc):
            reader.read_target(brain, bad)


def test_query_fts5_ranking_filters_accent_folding_and_readonly_scan_fallback(brain: Store) -> None:
    brain.write(
        "concepts/cafe-guide.md",
        b"---\ntype: guide\nstatus: stable\ncreated: 2026-10-01\nupdated: 2026-10-15\ntags: [architecture, paris]\n---\n\n"
        b"# Caf\xc3\xa9 Architecture\n\nDurable offline retrieval with r\xc3\xa9sum\xc3\xa9 search.\n",  # typos: ignore-line
    )
    brain.write(
        "projects/api.md",
        b"---\ntype: project\nstatus: active\nupdated: 2026-11-01\ntags: [api]\n---\n# API\n\nneedle-scope\n",
    )
    brain.write(
        "projects/api-v2.md",
        b"---\ntype: project\nstatus: paused\nupdated: 2026-11-02\ntags: [api]\n---\n# API v2\n\nneedle-scope\n",
    )
    records.ingest(
        brain,
        "docs",
        json.dumps(
            [
                {
                    "id": "d-long",
                    "title": "EarlyHead",
                    "type": "doc",
                    "status": "open",
                    "tags": ["noise"],
                    "updated": "2026-09-15T10:00:00Z",
                    "text": ("Café — " * 50) + "deep-centered-needle" + (" omega" * 50),
                },
                {
                    "id": "d-durable",
                    "title": "Durable note competition",
                    "text": "Durable offline retrieval repeated durable durable.",
                    "updated": "2026-11-10T10:00:00Z",
                },
            ]
        ).encode(),
    )
    engine.build(brain)

    fts_hits = query.query(brain, "durable", limit=1)
    assert fts_hits["ok"] is True
    assert fts_hits["engine"] == "fts5"
    assert len(fts_hits["items"]) == 1
    assert fts_hits["truncated"] is True
    assert fts_hits["items"][0]["kind"] == "note"  # 2.5x note boost ranks notes above memories.
    assert "score" in fts_hits["items"][0]

    accent_hit = query.query(brain, "cafe resume", kind="note")
    assert accent_hit["engine"] == "fts5"
    assert [it["ref"] for it in accent_hit["items"]] == ["concepts/cafe-guide.md"]

    deep_hit = query.query(brain, "deep-centered-needle", scope="docs")
    assert deep_hit["count"] == 1
    assert "deep-centered-needle" in deep_hit["items"][0]["snippet"]
    assert len(deep_hit["items"][0]["snippet"]) <= 240

    assert [it["ref"] for it in query.query(brain, "needle-scope", scope="projects/api")["items"]] == [
        "projects/api.md"
    ]

    for use_fallback in (False, True):
        if use_fallback:
            brain.delete(f".bf/cache/{index.INDEX_NAME}")
        exp_engine = "scan" if use_fallback else "fts5"

        r_type = query.query(brain, rtype="project", status="active")
        assert r_type["engine"] == exp_engine
        assert all(it["kind"] == "note" for it in r_type["items"])
        assert "projects/api.md" in [it["ref"] for it in r_type["items"]]
        assert "projects/api-v2.md" not in [it["ref"] for it in r_type["items"]]

        r_tag = query.query(brain, tag="architecture")
        assert [it["ref"] for it in r_tag["items"]] == ["concepts/cafe-guide.md"]

        r_since = query.query(brain, kind="note", since="2026-11-01")
        since_refs = {it["ref"] for it in r_since["items"]}
        assert {"projects/api.md", "projects/api-v2.md"} <= since_refs
        assert "concepts/cafe-guide.md" not in since_refs

        r_excl = query.query(brain, "durable", exclude=("docs", "meetings"))
        assert all(it["source"] not in {"docs", "meetings"} for it in r_excl["items"])

        r_mem = query.query(brain, scope="memories", all_items=True)
        assert r_mem["truncated"] is False
        assert r_mem["count"] == 4
        assert query.query(brain, scope="memories/_notes.jsonl", kind="note")["count"] >= 4
        assert query.query(brain, scope="memories/docs.jsonl")["count"] == 2
        assert query.query(brain, "zzz-never-matches-zzz")["items"] == []
        if use_fallback:
            assert r_type["index_stale"] is True
        else:
            assert "index_stale" not in r_type

    brain.write(f".bf/cache/{index.INDEX_NAME}", b"not a sqlite db", mode=0o600)
    (brain.root / ".bf").chmod(0o500)
    try:
        fb = query.query(brain, "cafe", kind="note")
        assert fb["engine"] == "scan"
        assert fb["index_stale"] is True
        assert [it["ref"] for it in fb["items"]] == ["concepts/cafe-guide.md"]
        assert reader_io.find_by_alias(brain, "meetings:nonexistent") is None
        assert reader.read_target(brain, "meetings:decision-1")["record"]["title"] == "Preserve durable evidence"
    finally:
        (brain.root / ".bf").chmod(0o700)

    for bad_fn in (
        lambda: query.query(brain),
        lambda: query.query(brain, ""),
        lambda: query.query(brain, "x", limit=0),
        lambda: query.query(brain, "x", limit=5001),
        lambda: query.query(brain, "x", kind="usage"),
        lambda: query.query(brain, "x", scope="   "),
        lambda: query.query(brain, "x", scope="../outside"),
        lambda: query.query(brain, "x", scope="nonexistent-source"),
        lambda: query.query(brain, "x", scope="memories", kind="note"),
        lambda: query.query(brain, "x", scope="memories/_notes.jsonl", kind="memory"),
        lambda: query.query(brain, "x", scope="memories/docs.jsonl", kind="note"),
        lambda: query.query(brain, "x", scope="memories/sub/bad"),
        lambda: query.query(brain, "x", scope="docs", kind="note"),
        lambda: query.query(brain, "x", scope="concepts", kind="memory"),
        lambda: query.query(brain, since="not-a-date"),
    ):
        with pytest.raises(InputError):
            bad_fn()


def test_read_modes_max_bytes_unbuilt_hints_and_escaped_json_scan(tmp_path: Path) -> None:
    b_root = tmp_path / "fresh"
    engine.init_brain(b_root, name="fresh")
    st = Store(b_root)

    st.write(
        "projects/unbuilt.md",
        b"---\ntype: project\nstatus: active\n---\n# Unbuilt\n\nneedle-beta in fresh project.\n",
    )
    unbuilt_q = query.query(st, "needle-beta", kind="note")
    assert unbuilt_q["items"] == []
    assert unbuilt_q["unbuilt_notes"] == ["projects"]
    engine.build(st)
    assert query.query(st, "needle-beta", kind="note")["items"][0]["ref"] == "projects/unbuilt.md"
    assert "unbuilt_notes" not in query.query(st, "needle-beta", kind="note")

    st.write(
        "concepts/unbuilt2.md",
        b"---\ntype: guide\nstatus: stable\n---\n# Unbuilt Two\n\nneedle-alpha\n",
    )
    assert status_m.status_summary(st)["unbuilt_notes"] == ["concepts"]
    assert query.query(st, "needle-alpha", scope="concepts")["unbuilt_notes"] == ["concepts"]
    engine.build(st)
    assert status_m.status_summary(st)["unbuilt_notes"] == []

    st.delete("projects/unbuilt.md")
    assert status_m.status_summary(st)["unbuilt_notes"] == ["projects"]
    engine.build(st)
    assert status_m.status_summary(st)["unbuilt_notes"] == []

    st.write(NOTES_FILE, b"{corrupt\n")
    assert status_m.status_summary(st)["unbuilt_notes"] == ["actions", "concepts", "projects"]
    engine.build(st)
    assert status_m.status_summary(st)["unbuilt_notes"] == []

    # Fast mtime check uses ctime too so mv renames of older notes are caught.
    mem_p = b_root / NOTES_FILE
    future_ns = mem_p.stat().st_mtime_ns + 5_000_000_000
    os.utime(mem_p, ns=(future_ns, future_ns))
    assert engine.unbuilt_note_dirs(st, ("concepts", "projects", "actions"), fast=True) == []
    raw_c = st.read(NOTES_FILE)
    st.write(NOTES_FILE, raw_c + raw_c.splitlines(keepends=True)[0])
    os.utime(mem_p, ns=(future_ns, future_ns))
    assert engine.unbuilt_note_dirs(st, ("concepts",), fast=True) == ["concepts"]
    engine.build(st)
    old_note = tmp_path / "moved-old.md"
    old_note.write_text("---\ntype: guide\nstatus: stable\n---\n# Moved\n")
    old_ns = mem_p.stat().st_mtime_ns - 60_000_000_000
    os.utime(old_note, ns=(old_ns, old_ns))
    old_note.replace(b_root / "concepts" / "moved.md")
    assert "concepts" in engine.unbuilt_note_dirs(st, ("concepts",), fast=True)
    st.delete("concepts/moved.md")
    engine.build(st)

    st.write(
        "concepts/mb.md",
        ("---\ntype: guide\nstatus: stable\n---\n# MB 🚀 日本語\n\n" + ("🚀日本語éàü " * 20) + "\n").encode(),
    )
    engine.build(st)
    untruncated = reader.read_target(st, "concepts/mb.md", max_bytes=10000)
    assert "truncated" not in untruncated
    for budget in (300, 260):
        capped = reader.read_target(st, "concepts/mb.md", max_bytes=budget)
        assert capped["truncated"] is True
        assert "record" in capped
        assert capped["record"]["ref"] == "concepts/mb.md"
        assert len(terminal(capped)) <= budget
    raw_capped = reader.read_target(st, "concepts/mb.md", fmt="raw", max_bytes=35)
    assert len(raw_capped.encode("utf-8")) <= 35
    for too_small in (1, 10, 80, 140):
        with pytest.raises(InputError, match="too small"):
            reader.read_target(st, "concepts/mb.md", max_bytes=too_small)
    with pytest.raises(InputError, match="at least 1"):
        reader.read_target(st, "concepts/mb.md", max_bytes=0)

    st.write("concepts/mb.md", b"---\ntype: guide\nstatus: stable\n---\n# MB\n\nDirty2\n")
    (b_root / ".bf").chmod(0o500)
    (b_root / "memories").chmod(0o500)
    try:
        ro_res = reader.read_target(st, "concepts/mb.md")
        assert "Dirty2" in ro_res["record"]["text"]
    finally:
        (b_root / ".bf").chmod(0o700)
        (b_root / "memories").chmod(0o700)

    st.write("actions/act/index.md", b"---\ntype: action\nstatus: open\ncreated: 2026-10-01\n---\n# Act One\n")
    st.write("projects/bnd/index.md", b"---\ntype: project\nstatus: active\n---\n# Bundle P\n")
    engine.build(st)
    assert reader.read_target(st, "actions/act")["ref"] == "actions/act/index.md"
    assert reader.read_target(st, "projects/bnd")["ref"] == "projects/bnd/index.md"

    st.write("concepts/a.md", b"---\ntype: guide\nstatus: stable\n---\n# A\n")
    st.write("concepts/a/index.md", b"---\ntype: guide\nstatus: stable\n---\n# Collide\n")
    with pytest.raises(Error, match="collides with"):
        markdown.authored_notes(st)
    st.delete("concepts/a/index.md")

    st.write(
        "memories/escaped.jsonl",
        b'{"id":"caf\\u00e9","ref":"escaped:caf\\u00e9","source":"escaped","kind":"memory","title":"Cafe","text":"",'  # typos: ignore-line
        b'"aliases":["https:\\/\\/example.com\\/caf\\u00e9"]}\n',  # typos: ignore-line
    )
    st.delete(f".bf/cache/{index.INDEX_NAME}")
    assert reader.read_target(st, "escaped:café")["ref"] == "escaped:café"
    assert reader_io.find_by_alias(st, "https://example.com/café") is not None
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(models, "MAX_TOTAL_FILES", 1)
        with pytest.raises(Error, match="total scan limit"):
            reader_io.find_by_alias(st, "no-such-alias")
    st.delete("memories/escaped.jsonl")
    shutil.rmtree(b_root / "memories")
    assert query.query(st, "anything", kind="memory")["items"] == []


def test_proc_drain_tail_os_dup_redaction_and_high_fd() -> None:
    tail_t, tail_snap = proc.drain_tail(
        io.BytesIO(b"prefix line\nBearer top_secret_value_12345\n" + b"x" * 2000 + b"\nTAIL\n"),
        32,
        secrets=("top_secret_value_12345",),
    )
    tail_t.join(timeout=2)
    out_tail = tail_snap()
    assert "TAIL" in out_tail
    assert "top_secret_value_12345" not in out_tail

    red_t, red_snap = proc.drain_tail(
        io.BytesIO(b"leak exact_custom_secret_value_99\n"),
        64,
        secrets=("exact_custom_secret_value_99",),
    )
    red_t.join(timeout=2)
    assert red_snap() == "leak [REDACTED]"

    over_marker = "OVERSIZE_EXACT_VALUE_99887766"
    over_payload = (b"a" * 65_520) + over_marker.encode() + b" Bearer tok_oversize_val_12345\nAFTER_OVER\n"
    over_seen: list[str] = []
    ov_t, ov_snap = proc.drain_tail(
        io.BytesIO(over_payload),
        128,
        on_line=lambda raw: (over_seen.append(raw.decode("utf-8", "replace")), raw.decode("utf-8", "replace"))[1],
        secrets=(over_marker,),
    )
    ov_t.join(timeout=2)
    ov_joined = "\n".join(over_seen) + "\n" + ov_snap()
    assert over_marker not in ov_joined
    assert "OVERSIZE_EXACT_" not in ov_joined
    assert "tok_oversize_val_12345" not in ov_joined
    assert "AFTER_OVER" in ov_snap()

    stop_err = threading.Event()
    with subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import subprocess, sys; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(3)']); sys.stderr.write('boom\\n'); sys.stderr.flush()",
        ],
        stderr=subprocess.PIPE,
        start_new_session=True,
    ) as gc_proc:
        assert gc_proc.stderr is not None
        gt, gsnap = proc.drain_tail(gc_proc.stderr, 64, stop_err)
        gc_proc.wait(timeout=5)
        stop_err.set()
        gt.join(timeout=2)
        assert not gt.is_alive()
        assert "boom" in gsnap()
        proc.stop_proc(gc_proc)

    # High-fd (>=1024) poll test is split below so low RLIMIT_NOFILE skips explicitly.


def test_drain_tail_supports_high_fd_above_1024(monkeypatch: pytest.MonkeyPatch) -> None:
    soft, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
    if soft <= 1030:
        pytest.skip("RLIMIT_NOFILE <= 1030")
    dup_cmd = getattr(fcntl, "F_DUPFD_CLOEXEC", fcntl.F_DUPFD)
    duped_fds: list[int] = []

    def _high_dup(fd: int) -> int:
        hi = fcntl.fcntl(fd, dup_cmd, 1025)
        duped_fds.append(hi)
        return hi

    r_fd, w_fd = os.pipe()
    high_fd = -1
    try:
        high_fd = fcntl.fcntl(r_fd, dup_cmd, 1025)
        os.close(r_fd)
        r_fd = -1
        stop_ev = threading.Event()
        with (
            monkeypatch.context() as mp,
            os.fdopen(high_fd, "rb", buffering=0) as high_stream,
        ):
            high_fd = -1
            mp.setattr(os, "dup", _high_dup)
            ht, hsnap = proc.drain_tail(high_stream, 64, stop_ev)
            assert duped_fds
            assert all(fd >= 1024 for fd in duped_fds)
            os.write(w_fd, b"hello-high-fd\n")
            assert wait_until(lambda: hsnap() == "hello-high-fd", timeout=3.0)
            # Keep w_fd open to prove select.poll() exits on stop_ev for fd >= 1024.
            stop_ev.set()
            ht.join(timeout=2)
            assert not ht.is_alive()
    finally:
        for fd_i in (r_fd, w_fd, high_fd):
            if fd_i >= 0:
                os.close(fd_i)


def test_query_snippets_headings_tasks_and_plain_alias_raw_note(brain: Store) -> None:
    brain.write(
        "concepts/snip-test.md",
        b"---\ntype: guide\nstatus: stable\naliases: [plain-note-alias]\n---\n\n"
        b"# Overview\n\n## Quantum Heading {#quantum}\n\nIntro.\n\n- [ ] Calibrate photonics sensor\n",
    )
    engine.build(brain)
    h_hit = query.query(brain, "Quantum Heading", scope="concepts/snip-test.md")
    assert h_hit["items"][0]["anchor"] == "quantum"
    t_hit = query.query(brain, "photonics", scope="concepts/snip-test.md")
    assert t_hit["items"][0]["anchor"] == "quantum"
    assert "photonics" in t_hit["items"][0]["snippet"]
    raw_al = reader.read_target(brain, "plain-note-alias", fmt="raw", max_bytes=30)
    assert isinstance(raw_al, str)
    assert len(raw_al.encode("utf-8")) <= 30
    json_al = reader.read_target(brain, "plain-note-alias", max_bytes=280)
    assert json_al["ref"] == "concepts/snip-test.md"
    assert json_al["truncated"] is True
    assert "record" in json_al
    al_sec = reader.read_target(brain, "plain-note-alias#quantum")
    assert al_sec["kind"] == "section"
    assert al_sec["ref"] == "concepts/snip-test.md"
    assert "Quantum Heading" in al_sec["text"]
    assert query.query(brain, "!!!")["items"] == []

    with pytest.raises(InputError, match="scope must be nonempty"):
        query.query(brain, "x", scope="   ")
    with pytest.raises(InputError, match="unknown memory source"):
        query.query(brain, "x", scope="memories/no-such.jsonl")
    brain.write("concepts/sub/deep.md", b"---\ntype: guide\nstatus: stable\n---\n# Deep\n\n" + (b"word " * 80) + b"\n")
    engine.build(brain)
    # Drop SQLite index to force scan fallback.
    brain.delete(f".bf/cache/{index.INDEX_NAME}")
    sf1 = query.query(brain, None, scope="concepts/sub", exclude=["meetings"])
    assert sf1["engine"] == "scan"
    assert [it["ref"] for it in sf1["items"]] == ["concepts/sub/deep.md"]
    sf2 = query.query(brain, "word", kind="note", exclude=["actions"])
    assert sf2["engine"] == "scan"
    assert any(it["ref"] == "concepts/sub/deep.md" for it in sf2["items"])
    sf3 = query.query(brain, None, kind="memory", scope="meetings")
    assert all(it["kind"] == "memory" for it in sf3["items"])
    snip_none, anc_none, sec_bytes_none, extras_none = query._extract_match_context(  # noqa: SLF001
        {"description": "x " * 200}, "nomatch", width=40
    )
    assert len(snip_none) == 40
    assert (anc_none, sec_bytes_none, extras_none) == ("", 0, [])
    raw_full = reader.read_target(brain, "concepts/snip-test.md", fmt="raw", max_bytes=10_000)
    assert "# Overview" in raw_full
    sec_cap = reader.read_target(brain, "concepts/snip-test.md#quantum", max_bytes=150)
    assert sec_cap["truncated"] is True

    ed = make_brain(brain.root.parent, "eng-edges")
    ed.write("schemas/record.json", b'{"type":"object"}')
    assert any("reserved schema name 'record'" in p for p in verify.validate(ed)["problems"])
    ed.delete("schemas/record.json")
    ed.write(
        "concepts/ok.md", b"---\ntype: guide\nstatus: stable\nupdated: 2026-10-01\n---\n# Good Title\n\n[M](docs:m1)\n"
    )
    assert engine.build(ed)["ok"]
    ed.write("memories/docs.forgotten", b"\xff\xfe")
    v_f = verify.validate(ed)
    assert any("not valid UTF-8" in p for p in v_f["problems"])
    ed.delete("memories/docs.forgotten")
    with pytest.raises(InputError, match="between 1 and 5000"):
        review.review(ed, limit=0)
    ed.write(
        "memories/docs.jsonl",
        b'{"id":"m1","ref":"docs:m1","source":"docs","kind":"memory","title":"M","text":"","updated":"2026-11-01"}\n{corrupt\n',
    )
    ed.delete(f".bf/cache/{index.INDEX_NAME}")
    rv_fb = review.review(ed, now=datetime(2026, 11, 15, tzinfo=UTC))
    assert any("memories/docs.jsonl:2" in p for p in rv_fb["problems"])
    assert rv_fb["stale"][0]["ref"] == "concepts/ok.md"
    ed.write(NOTES_FILE, b"{corrupt\n")
    assert review.review(ed)["problems"]
    ed.delete("memories/docs.jsonl")
    for n_path in markdown.authored_notes(ed):
        ed.delete(n_path)
    assert engine.build(ed)["ok"]
    assert not ed.exists(NOTES_FILE)

    ed.write("concepts/a.md", b"---\ntype: guide\nstatus: stable\n---\n# Alpha\n")
    ed.write("projects/p.md", b"---\ntype: project\nstatus: active\n---\n# Proj\n")
    assert engine.build(ed)["ok"]
    q_sc = query.query(ed, "Alpha", scope="concepts")
    assert "unbuilt_notes" not in q_sc
    st_before = ed.stat(NOTES_FILE)
    ev_before = events.latest_event_seq(ed)
    b_noop = engine.build(ed)
    assert (b_noop["written"], b_noop["reused"]) == (0, 2)
    assert ed.stat(NOTES_FILE).st_ino == st_before.st_ino
    assert events.latest_event_seq(ed) == ev_before
    ed.write(NOTES_FILE, ed.read(NOTES_FILE) + b"{corrupt\n")
    ed.delete(f".bf/cache/{index.INDEX_NAME}")
    assert engine.build(ed)["ok"]
    assert b"{corrupt" not in ed.read(NOTES_FILE)
    q_rep = query.query(ed, "Alpha")
    assert q_rep["engine"] == "fts5"
    assert q_rep["count"] == 1
    assert "index_stale" not in q_rep
    ed.write(NOTES_FILE, ed.read(NOTES_FILE) + b"{}\n")
    assert engine.build(ed)["ok"]
    assert b"\n{}\n" not in ed.read(NOTES_FILE)
    # Partial failure backdates _notes.jsonl so fast mtime check still flags it.
    ed.write("concepts/a.md", b"---\ntype: guide\nstatus: stable\n---\n# Alpha v2\n")
    ed.write("projects/p.md", b"---\nstatus: [\n---\n# Broken\n")
    b_part = engine.build(ed)
    assert not b_part["ok"]
    assert b_part["written"] == 1
    assert ed.stat(NOTES_FILE).st_mtime_ns < ed.stat("projects/p.md").st_mtime_ns
    assert "projects" in engine.unbuilt_note_dirs(ed, ("concepts", "projects", "actions"), fast=True)
    ed.write("projects/p.md", b"---\ntype: project\nstatus: active\n---\n# Proj\n")
    assert engine.build(ed)["ok"]

    # Brain paths containing # and ? must stay read-only (no SQLite URI parsing bug).
    tricky_parent = brain.root.parent / "work#1?v=2"
    tricky_root = tricky_parent / "brain"
    engine.init_brain(tricky_root, name="tricky")
    t_st = Store(tricky_root)
    assert query.query(t_st, "Welcome")["engine"] == "fts5"
    assert status_m.status_summary(t_st)["counts"]["notes"] >= 1
    assert not (brain.root.parent / "work").exists()

    t_st.write(
        "bf.yaml",
        f"version: {FORMAT}\nname: tricky\nsources:\n  noisy:\n    search: exclude\nloops:\n  empty-loop:\n    run: [echo, '[]']\n    ingest: upsert\n".encode(),
    )
    t_st.write(
        "concepts/day-note.md",
        b"---\ntype: guide\nstatus: stable\nupdated: 2026-11-15\ndescription: Brain-framework guide.\naliases: [guide:bf]\n---\n\n"
        b"# Brain-Framework Guide\n\nExact phrase search works with brain-framework and [alpha](alpha:1).\n",
    )
    engine.build(t_st)
    records.ingest(
        t_st,
        "alpha",
        b'[{"id":"1","title":"A1","tags":["foo_bar","CLI"],"text":"hello exact phrase","links":["/concepts/day-note.md"]},'
        b'{"id":"2","title":"A2","tags":["fooxbar","cli"],"text":"hello wordother"}]',
    )
    records.ingest(t_st, "beta", b'[{"id":"9","title":"B9","text":"beta-rec","links":["urn:guide:bf"]}]')
    records.ingest(t_st, "noisy", b'[{"id":"n1","title":"Noisy","text":"hello noisy-only-term"}]')
    with pytest.MonkeyPatch.context() as mp_rd:
        mp_rd.setattr(
            reader_io, "find_record_scan", lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("scanned!"))
        )
        assert reader.read_target(t_st, "alpha:1")["ref"] == "alpha:1"
        with pytest.raises(Error, match="not found"):
            reader.read_target(t_st, "alpha:does-not-exist")
    for delete_idx in (False, True):
        if delete_idx:
            t_st.delete(f".bf/cache/{index.INDEX_NAME}")
        assert [it["ref"] for it in query.query(t_st, None, tag="foo_bar")["items"]] == ["alpha:1"]
        assert [it["ref"] for it in query.query(t_st, None, tag="%")["items"]] == []
        assert [it["ref"] for it in query.query(t_st, None, tag="CLI")["items"]] == ["alpha:1"]
        assert query.query(t_st, "---")["items"] == []
        q_def = query.query(t_st, "noisy-only-term")
        assert q_def["items"] == []
        assert q_def["excluded_count"] == 1
        assert "excluded_sources" not in q_def
        assert [it["ref"] for it in query.query(t_st, "noisy-only-term", all_sources=True)["items"]] == ["noisy:n1"]
        assert [it["ref"] for it in query.query(t_st, "noisy-only-term", scope="noisy")["items"]] == ["noisy:n1"]
        assert query.query(t_st, None, scope="empty-loop")["items"] == []
        lt_refs = {it["ref"] for it in query.query(t_st, links_to="concepts/day-note.md")["items"]}
        assert lt_refs == {"alpha:1", "beta:9"}
        assert [it["ref"] for it in query.query(t_st, links_to="alpha:1")["items"]] == ["concepts/day-note.md"]
        assert any(
            it["ref"] == "concepts/day-note.md"
            for it in query.query(t_st, kind="note", since="2026-11-15T00:00:00Z")["items"]
        )
        assert [it["ref"] for it in query.query(t_st, "brain-frame*")["items"]] == ["concepts/day-note.md"]
        assert {it["ref"] for it in query.query(t_st, '"exact phrase"')["items"]} == {"concepts/day-note.md", "alpha:1"}
        assert query.query(t_st, "word")["items"] == []  # Must not substring-match wordother.
        day_row = query.query(t_st, "brain-frame*")["items"][0]
        assert day_row["description"] == "Brain-framework guide."
        assert day_row["type"] == "guide"
        assert day_row["status"] == "stable"

    # Keep valid user_version so open_readonly succeeds and search_fts hits sqlite3.Error fallback.
    engine.build(t_st)
    with closing(sqlite3.connect(str(t_st.root / ".bf" / "cache" / index.INDEX_NAME))) as con_bad, con_bad:
        con_bad.execute("DROP TABLE fts")
    q_fb = query.query(t_st, "hello")
    assert q_fb["engine"] == "scan"
    assert q_fb["index_stale"] is True
    assert len(q_fb["items"]) == 2
    assert reader.read_target(t_st, "alpha:1")["ref"] == "alpha:1"

    engine.build(t_st)
    assert {it["ref"] for it in query.query(t_st, links_to="concepts/day-note")["items"]} == {"alpha:1", "beta:9"}
    assert {it["ref"] for it in query.query(t_st, links_to="guide:bf")["items"]} == {"alpha:1", "beta:9"}
    assert {it["ref"] for it in query.query(t_st, links_to="urn:guide:bf")["items"]} == {"alpha:1", "beta:9"}
    assert query.query(t_st, "hello", exclude=["memories/alpha.jsonl"])["items"] == []
    for bad_q in (
        lambda: query.query(t_st, "a" * 1025),
        lambda: query.query(t_st, " ".join(f"w{i}" for i in range(65))),
        lambda: query.query(t_st, rtype="   "),
        lambda: query.query(t_st, "x", exclude=[""]),
        lambda: query.query(t_st, "x", exclude=["BAD_SRC"]),
        lambda: query.query(t_st, links_to="#only"),
    ):
        with pytest.raises(InputError):
            bad_q()

    db_t = t_st.root / ".bf" / "cache" / index.INDEX_NAME
    for bad_sql in (
        "UPDATE records SET file_offset = 999999 WHERE ref = 'alpha:1'",
        "UPDATE records SET file_offset = 0, byte_len = 5 WHERE ref = 'alpha:1'",
        "DELETE FROM sources WHERE source = 'alpha'",
    ):
        index_sync.sync_all(t_st, "tricky")
        with closing(sqlite3.connect(str(db_t))) as con_m, con_m:
            con_m.execute(bad_sql)
        q_rec = query.query(t_st, "exact", scope="alpha")
        assert q_rec["engine"] == "scan"
        assert [it["ref"] for it in q_rec["items"]] == ["alpha:1"]

    bulk = [{"id": f"k{i:03d}", "title": f"Item {i:03d}", "text": "bulkterm"} for i in range(215)]
    records.ingest(t_st, "bulk", json.dumps(bulk).encode())
    t_st.delete(f".bf/cache/{index.INDEX_NAME}")
    q_bulk_txt = query.query(t_st, "bulkterm", scope="bulk", limit=5)
    assert (q_bulk_txt["engine"], len(q_bulk_txt["items"]), q_bulk_txt["truncated"]) == ("scan", 5, True)
    q_bulk_flt = query.query(t_st, None, scope="bulk", limit=5)
    assert (q_bulk_flt["engine"], len(q_bulk_flt["items"]), q_bulk_flt["truncated"]) == ("scan", 5, True)

    records.ingest(
        t_st,
        "parity",
        json.dumps([{"id": "p1", "title": "Résumé 한글 データ", "text": "check stale_after config"}]).encode(),
    )
    for q_str in ("stale", '"stale after"', "stale*", "re\u0301sume\u0301", "한글", "データ"):
        r_fts = query.query(t_st, q_str, scope="parity")
        assert (r_fts["engine"], [i["ref"] for i in r_fts["items"]]) == ("fts5", ["parity:p1"]), q_str
    assert query.query(t_st, "テータ", scope="parity")["items"] == []
    t_st.delete(f".bf/cache/{index.INDEX_NAME}")
    for q_str in ("stale", '"stale after"', "stale*", "re\u0301sume\u0301", "한글", "データ"):
        r_scan = query.query(t_st, q_str, scope="parity")
        assert (r_scan["engine"], [i["ref"] for i in r_scan["items"]]) == ("scan", ["parity:p1"]), q_str
    assert query.query(t_st, "テータ", scope="parity")["items"] == []

    eb = make_brain(t_st.root.parent, "zero-brain")
    for n_p in markdown.authored_notes(eb):
        eb.delete(n_p)
    assert engine.build(eb)["ok"] is True
    eb.delete(f".bf/cache/{index.INDEX_NAME}")
    assert "index_stale" not in status_m.status_summary(eb)

    eb.write(
        "bf.yaml",
        f"version: {FORMAT}\nname: zero-brain\nloops:\n  gmail-2025:\n    enabled: false\n    ingest: {{schema: gmail}}\n    run: [sensors/archived.py]\n".encode(),
    )
    eb.write(
        "schemas/gmail.json",
        b'{"type":"object","properties":{"attributes":{"type":"object","required":["thread_id"]}},"required":["attributes"]}\n',
    )
    eb.write(
        "memories/gmail-2025.jsonl",
        b'{"id":"m1","ref":"gmail-2025:m1","source":"gmail-2025","kind":"memory","title":"Old Mail"}\n',
    )
    v_dis = verify.validate(eb)
    assert v_dis["ok"] is False
    assert any("attributes" in p for p in v_dis["problems"])

    eb.write("bf.yaml", f"version: {FORMAT}\nname: zero-brain\n".encode())
    eb.delete("memories/gmail-2025.jsonl")
    eb.write("concepts/c1.md", b"---\ntype: guide\nstatus: stable\n---\n# C1\n")
    eb.write("projects/p1.md", b"---\ntype: project\nstatus: active\n---\n# P1\n")
    assert engine.build(eb)["ok"] is True
    eb.write("schemas/concepts.json", b"{broken json")
    eb.write("concepts/c1.md", b"---\ntype: guide\nstatus: stable\n---\n# C1 Edited\n")
    eb.write("projects/p1.md", b"---\ntype: project\nstatus: active\n---\n# P1 Edited\n")
    b_part = engine.build(eb)
    assert b_part["ok"] is False
    eb.delete("schemas/concepts.json")
    assert "concepts" in engine.unbuilt_note_dirs(eb, ("concepts", "projects", "actions"), fast=True)

    eb.write(
        "concepts/null-opt.md",
        b"---\ntype: guide\nstatus: stable\ncreated:\nupdated:\nurl:\n---\n# Null Opt\n",
    )
    comp_null = markdown.compile_note("concepts/null-opt.md", eb.read("concepts/null-opt.md"), brain_name="zero-brain")
    assert all(k not in comp_null for k in ("created", "updated", "url"))
    assert schemas.validate_core_record(comp_null, "concepts/null-opt.md") == []
    assert engine.build(eb)["ok"] is True
    assert all(k not in reader.read_target(eb, "concepts/null-opt.md")["record"] for k in ("created", "updated", "url"))


def test_partial_staleness_per_source_sqlite_reads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """When one memory source is stale, status/review/alias/check --only notes keep using SQLite for every fresh source."""
    root = tmp_path / "partial-stale"
    engine.init_brain(root, name="p-stale")
    st = Store(root)
    st.write(
        "concepts/hub.md",
        b"---\n"
        b"type: concept\n"
        b"status: stable\n"
        b"entity: urn:hub\n"
        b"updated: 2026-10-01\n"
        b"---\n"
        b"# Hub\n\n"
        b"See [fresh](fresh-a:1), [stale](stale-b:1), and [forgotten](fresh-a:gone).\n",
    )
    st.write("memories/fresh-a.forgotten", b"fresh-a:gone\n")
    records.ingest(
        st,
        "fresh-a",
        b'[{"id":"1","title":"Fresh Item","updated":"2026-10-10","aliases":["fresh-only","shared-al"],"links":["concepts/hub.md"]}]',
    )
    records.ingest(
        st,
        "stale-b",
        b'[{"id":"1","title":"Stale Seed","updated":"2026-09-01","aliases":["stale-only","shared-al"]}]',
    )
    assert engine.build(st)["ok"] is True

    # Mutate only stale-b on disk so fresh-a and _notes stay fresh in SQLite.
    st.write(
        "memories/stale-b.jsonl",
        b'{"id":"1","ref":"stale-b:1","source":"stale-b","kind":"memory","title":"Stale New","text":"",'
        b'"updated":"2026-10-12","aliases":["stale-only","shared-al"],"links":[{"kind":"note","to":"concepts/hub.md"}]}\n',
    )

    scanned: list[str] = []
    real_iter = Store.iter_lines

    def _spy_iter(self: Store, name: str, limit: int = models.MAX_FILE) -> Generator[bytes]:
        scanned.append(name)
        return real_iter(self, name, limit)

    cfg = config.load(st)
    with monkeypatch.context() as mp:
        mp.setattr(Store, "iter_lines", _spy_iter)

        scanned.clear()
        counts, _, is_st = status_m.corpus_counts(st, cfg, scale_warnings=[])
        assert (counts["memories"], counts["sources"], is_st) == (2, 2, True)
        assert "memories/stale-b.jsonl" in scanned
        assert "memories/fresh-a.jsonl" not in scanned

        scanned.clear()
        rev = review.review(st, now=datetime(2026, 11, 15, tzinfo=UTC))
        assert rev["index_stale"] is True
        hub_item = next(it for it in rev["stale"] if it["ref"] == "concepts/hub.md")
        assert set(hub_item["newer"]) == {"fresh-a:1", "stale-b:1"}
        assert "memories/stale-b.jsonl" in scanned
        assert "memories/fresh-a.jsonl" not in scanned

        scanned.clear()
        hit_note = reader_io.find_by_alias(st, "urn:hub")
        assert hit_note is not None
        assert hit_note[0] == "concepts/hub.md"
        assert "memories/fresh-a.jsonl" not in scanned
        assert "memories/stale-b.jsonl" not in scanned

        scanned.clear()
        hit_fresh = reader_io.find_by_alias(st, "fresh-only")
        assert hit_fresh is not None
        assert hit_fresh[1]["ref"] == "fresh-a:1"
        assert "memories/fresh-a.jsonl" not in scanned

        scanned.clear()
        hit_stale = reader_io.find_by_alias(st, "stale-only")
        assert hit_stale is not None
        assert hit_stale[1]["ref"] == "stale-b:1"
        assert "memories/fresh-a.jsonl" not in scanned

        scanned.clear()
        hit_shared = reader_io.find_by_alias(st, "shared-al")
        assert hit_shared is not None
        assert hit_shared[1]["ref"] == "fresh-a:1"
        assert "memories/fresh-a.jsonl" not in scanned

        assert reader_io.find_by_alias(st, "no-such-alias") is None

        scanned.clear()
        chk = verify.validate(st, only="notes")
        assert chk["ok"] is True
        assert chk["summary"]["warnings"] == 1
        assert any("fresh-a:gone" in p and "forgotten" in p for p in chk["problems"])
        assert "memories/stale-b.jsonl" in scanned
        assert "memories/fresh-a.jsonl" not in scanned

    raw_notes = st.read(models.NOTES_FILE)
    st.write(models.NOTES_FILE, raw_notes + b"\n")
    hit_stale_note = reader_io.find_by_alias(st, "urn:hub")
    assert hit_stale_note is not None
    assert hit_stale_note[0] == "concepts/hub.md"

    with open_ro(st) as con_ro:
        assert index.lookup_alias(con_ro, st, "fresh-only", kind="memory", sources=[]) is None


def test_query_until_and_repeatable_scope_fts5_and_scan_parity(tmp_path: Path) -> None:
    """`--until` (excluding undated records) and repeatable `-s/--scope` stay identical across FTS5 and JSONL scan."""
    st = make_brain(
        tmp_path,
        "q-multi",
        yaml_extra="sources:\n  noisy:\n    search: exclude\n  noisy2:\n    search: exclude\n",
    )
    st.write(
        "concepts/early.md",
        b"---\ntype: guide\nstatus: stable\nupdated: 2026-10-10\n---\n# Early\n\nshared-token\n",
    )
    st.write(
        "concepts/undated.md",
        b"---\ntype: guide\nstatus: stable\n---\n# Undated\n\nshared-token\n",
    )
    st.write(
        "projects/mid.md",
        b"---\ntype: project\nstatus: active\nupdated: 2026-11-01\n---\n# Mid\n\nshared-token\n",
    )
    st.write(
        "projects/sub/deep.md",
        b"---\ntype: project\nstatus: active\nupdated: 2026-11-05\n---\n# Deep\n\nshared-token\n",
    )
    st.write(
        "actions/late.md",
        b"---\ntype: action\nstatus: open\ncreated: 2026-11-20\n---\n# Late\n\nshared-token\n",
    )
    records.ingest(
        st,
        "gmail",
        json.dumps(
            [
                {"id": "g1", "title": "Mail AM", "text": "shared-token", "updated": "2026-11-10T10:00:00Z"},
                {"id": "g2", "title": "Mail PM", "text": "shared-token", "updated": "2026-11-10T18:00:00+02:00"},
                {"id": "g3", "title": "Mail Undated", "text": "shared-token"},
            ]
        ).encode(),
    )
    records.ingest(
        st,
        "gchat",
        json.dumps(
            [{"id": "c1", "title": "Chat Nov", "text": "shared-token", "updated": "2026-11-01T12:00:00Z"}]
        ).encode(),
    )
    records.ingest(
        st,
        "noisy",
        json.dumps(
            [{"id": "n1", "title": "Noisy One", "text": "shared-token", "updated": "2026-11-01T08:00:00Z"}]
        ).encode(),
    )
    records.ingest(
        st,
        "noisy2",
        json.dumps(
            [{"id": "n2", "title": "Noisy Two", "text": "shared-token", "updated": "2026-11-01T08:00:00Z"}]
        ).encode(),
    )
    engine.build(st)

    for use_scan in (False, True):
        if use_scan:
            st.delete(f".bf/cache/{index.INDEX_NAME}")
        exp_eng = "scan" if use_scan else "fts5"

        # `--until` upper bound excludes newer records AND excludes undated records.
        r_until = query.query(st, until="2026-11-01", all_items=True)
        assert r_until["engine"] == exp_eng
        until_refs = {it["ref"] for it in r_until["items"]}
        assert until_refs == {"concepts/early.md", "projects/mid.md", "gchat:c1"}
        assert "concepts/undated.md" not in until_refs
        assert "gmail:g3" not in until_refs

        # Closed interval `--since` + `--until` (same day and multi-day).
        r_day = query.query(st, since="2026-11-01", until="2026-11-01", all_items=True)
        assert {it["ref"] for it in r_day["items"]} == {"projects/mid.md", "gchat:c1"}

        # Timezone-aware `--until`: 18:00+02:00 == 16:00Z > 12:00Z.
        r_tz = query.query(st, scope="gmail", until="2026-11-10T12:00:00Z")
        assert [it["ref"] for it in r_tz["items"]] == ["gmail:g1"]

        # Multi-note scopes: union of concepts + projects, excluding actions and memories.
        r_notes = query.query(st, "shared-token", scope=("concepts", "projects"), all_items=True)
        assert r_notes["engine"] == exp_eng
        assert {it["ref"] for it in r_notes["items"]} == {
            "concepts/early.md",
            "concepts/undated.md",
            "projects/mid.md",
            "projects/sub/deep.md",
        }

        # Multi-memory scopes: union of gmail + gchat.
        r_mems = query.query(st, "shared-token", scope=("gmail", "gchat"), all_items=True)
        assert {it["ref"] for it in r_mems["items"]} == {"gmail:g1", "gmail:g2", "gmail:g3", "gchat:c1"}

        # Mixed note + memory scopes (no --kind conflict when kind=="").
        r_mixed = query.query(st, "shared-token", scope=("projects/sub", "gchat"), all_items=True)
        assert [it["ref"] for it in r_mixed["items"]] == ["projects/sub/deep.md", "gchat:c1"]

        # Equivalent / duplicate scopes produce zero duplicate rows.
        r_dup = query.query(st, "shared-token", scope=("gchat", "memories/gchat.jsonl"), all_items=True)
        assert [it["ref"] for it in r_dup["items"]] == ["gchat:c1"]

        # Explicitly naming an excluded source alongside another source includes it with no excluded_count.
        r_exp_excl = query.query(st, "shared-token", scope=("noisy", "gchat"), all_items=True)
        assert {it["ref"] for it in r_exp_excl["items"]} == {"noisy:n1", "gchat:c1"}
        assert "excluded_count" not in r_exp_excl

        # Broad `memories` + explicit excluded `noisy` keeps `noisy` while still excluding `noisy2`.
        r_broad_plus = query.query(st, "shared-token", scope=("memories", "noisy"), all_items=True)
        assert "noisy:n1" in {it["ref"] for it in r_broad_plus["items"]}
        assert "noisy2:n2" not in {it["ref"] for it in r_broad_plus["items"]}
        assert r_broad_plus["excluded_count"] == 1

        # Broad `memories` + note scope applies default exclude unless --all-sources is set.
        r_broad_note = query.query(st, "shared-token", scope=("memories", "actions"), all_items=True)
        assert "actions/late.md" in {it["ref"] for it in r_broad_note["items"]}
        assert "noisy:n1" not in {it["ref"] for it in r_broad_note["items"]}
        assert r_broad_note["excluded_count"] == 2

    # Per-source freshness: dirty unrelated source does not force scan on scoped multi-source FTS5 query.
    engine.build(st)
    st.write("memories/noisy2.jsonl", st.read("memories/noisy2.jsonl") + b"\n")
    r_fresh = query.query(st, "shared-token", scope=("gmail", "gchat"))
    assert r_fresh["engine"] == "fts5"
    assert "index_stale" not in r_fresh

    # Scoped `unbuilt_notes` reports only unbuilt folders inside the requested note scopes.
    st.write("actions/new-unbuilt.md", b"---\ntype: action\nstatus: open\ncreated: 2026-12-01\n---\n# New\n")
    assert "unbuilt_notes" not in query.query(st, "shared-token", scope=("concepts", "projects"))
    assert query.query(st, "shared-token", scope=("concepts", "actions"))["unbuilt_notes"] == ["actions"]
    st.delete("actions/new-unbuilt.md")

    # Validation errors fail closed with InputError.
    for bad_call in (
        lambda: query.query(st, until="not-a-date"),
        lambda: query.query(st, until="2026-11-01T10:00:00"),
        lambda: query.query(st, since="2026-11-02", until="2026-11-01"),
        lambda: query.query(st, since="2026-11-10T15:00:00Z", until="2026-11-10T10:00:00Z"),
        lambda: query.query(st, scope=("concepts", "")),
        lambda: query.query(st, scope=("concepts", "   ")),
        lambda: query.query(st, scope=("concepts", "unknown-src")),
        lambda: query.query(st, scope=("concepts", "gmail"), kind="note"),
        lambda: query.query(st, scope=("concepts", "gmail"), kind="memory"),
        lambda: query.query(st, scope=["concepts"] * 101),
    ):
        with pytest.raises(InputError):
            bad_call()


def test_ingest_search_exclude_compact_query_and_unused_exclude_warning(tmp_path: Path) -> None:
    st = make_brain(
        tmp_path,
        "ing-excl",
        yaml_extra=(
            "sources:\n  ghost-feed:\n    search: exclude\nloops:\n  bulk-rss:\n    ingest:\n      mode: upsert\n"
            f"      search: exclude\n    run: [{sys.executable!r}, -c, 'print(\"[]\")']\n"
        ),
    )
    records.ingest(st, "bulk-rss", b'[{"id":"r1","title":"RSS Item","text":"unique-rss-needle"}]')

    cfg = config.load(st)
    assert cfg.loops["bulk-rss"].search_exclude is True
    assert set(cfg.search_exclude) == {"bulk-rss", "ghost-feed"}

    q_default = query.query(st, "unique-rss-needle")
    assert q_default["items"] == []
    assert q_default["excluded_count"] == 2
    assert "excluded_sources" not in q_default
    q_all = query.query(st, "unique-rss-needle", all_sources=True)
    assert [it["ref"] for it in q_all["items"]] == ["bulk-rss:r1"]
    assert "excluded_count" not in q_all
    assert [it["ref"] for it in query.query(st, "unique-rss-needle", scope="bulk-rss")["items"]] == ["bulk-rss:r1"]

    chk = verify.validate(st, strict=True)
    assert chk["ok"] is True


def test_read_outline_compact_note_json_and_full_flag(tmp_path: Path, run_cli: CliRunner) -> None:
    st = make_brain(tmp_path, "tok-read")
    st.write(
        "projects/plan.md",
        (
            b"---\ntype: project\nstatus: active\ncreated: 2026-12-01\nupdated: 2026-12-05\n"
            b"tags: [core, perf]\ndescription: Plan summary.\n---\n"
            b"# Plan Title {#plan-title}\n\nTop intro.\n\n"
            b"## Goals {#goals owner=eng}\n\nShip [welcome](../concepts/welcome.md).\n\n"
            b"### Milestones {#milestones}\n\n- [ ] First task\n- [x] Done task\n"
        ),
    )
    st.write("actions/bundle/index.md", b"---\ntype: action\nstatus: open\ncreated: 2026-12-05\n---\n# Bundle\n")
    st.write("actions/bundle/notes.txt", b"Line one\nLine two\n")
    engine.build(st)
    records.ingest(st, "issues", b'[{"id":"1","title":"Issue One","text":"Body text.","links":["projects/plan.md"]}]')

    compact = reader.read_target(st, "projects/plan.md")
    assert compact["kind"] == "note"
    assert compact["record"]["title"] == "Plan Title"
    assert "text" in compact["record"]
    assert all(k not in compact["record"] for k in ("headings", "links", "tasks", "sha256"))
    full_doc = reader.read_target(st, "projects/plan.md", full=True)
    assert all(k in full_doc["record"] for k in ("headings", "links", "tasks", "sha256"))
    assert len(reader.read_target(st, "issues:1")["record"]["links"]) == 1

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

    ol_txt = reader.read_target(st, "projects/plan.md", fmt="text", outline=True)
    assert all(
        s in ol_txt
        for s in (
            "Plan Title  projects/plan.md",
            "links=1  open_tasks=1",
            "H2  #goals  Goals",
            "H3  #milestones  Milestones",
        )
    )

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

    root = str(st.root)
    assert "#goals" in run_cli.text(["read", "projects/plan.md", "--outline", "--format", "text", "--brain", root])
    assert '"headings":' in run_cli.text(["read", "projects/plan.md", "--full", "--brain", root])
    for bad_args in (
        ["read", "projects/plan.md", "--outline", "--full", "--brain", root],
        ["read", "projects/plan.md", "--outline", "-f", "raw", "--brain", root],
        ["read", "projects/plan.md", "--full", "-f", "text", "--brain", root],
        ["read", "projects/plan.md#goals", "--outline", "--brain", root],
        ["read", "projects/plan.md", "issues:1", "-f", "raw", "--brain", root],
    ):
        run_cli.fail(bad_args, code=2)


def test_status_text_omits_healthy_loops_unless_loops_flag_and_query_skips_h1_anchor(
    tmp_path: Path, run_cli: CliRunner
) -> None:
    st = make_brain(
        tmp_path,
        "tok-sq",
        yaml_extra=(
            f"loops:\n"
            f"  healthy-job:\n    when: 1h\n    run: [{sys.executable!r}, -c, 'print(1)']\n"
            f"  broken-job:\n    when: 1h\n    run: [{sys.executable!r}, -c, 'import sys; sys.exit(1)']\n"
            f"  muted-job:\n    when: 1h\n    run: [{sys.executable!r}, -c, 'print(1)']\n"
        ),
    )
    now = datetime.now(UTC)
    assert loops.run_loops(st, ["healthy-job"], now=now)["ok"] is True
    assert loops.run_loops(st, ["broken-job"], now=now)["ok"] is False
    state.pause_loops(st, ["muted-job"], now=now)

    out_compact = run_cli.text(["status", "--format", "text", "--brain", str(st.root)])
    assert "ATTENTION (1)" in out_compact
    assert "broken-job" in out_compact
    assert "paused: muted-job" in out_compact
    assert "healthy-job" not in out_compact
    out_full = run_cli.text(["status", "--loops", "--format", "text", "--brain", str(st.root)])
    assert "healthy-job" in out_full
    assert "broken-job" in out_full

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
    st = make_brain(tmp_path, "hardened")
    st.write(
        "concepts/rich.md",
        (
            b"---\ntype: concept\nstatus: deprecated\ncreated: 2026-11-01\n"
            b"description: Superseded pricing policy.\n"
            b"links:\n  - { to: /concepts/welcome.md, rel: follows }\n---\n"
            b"# Rich Policy\n\n## Pricing {#pricing owner=finance}\n\n"
            b"See [Brief](issues:1).\n\n| Tier | Cost |\n| --- | --- |\n| Pro | $20 |\n"
        ),
    )
    st.write("actions/b/index.md", b"---\ntype: action\nstatus: open\ncreated: 2026-12-01\n---\n# B\n")
    st.write("actions/b/raw.txt", "Hi \x1b[31mred\x1b[0m\u202ebidi\U000e0041\n".encode())
    engine.build(st)
    records.ingest(
        st,
        "issues",
        b'[{"id":"1","title":"Issue 1","created":"2026-11-10T09:00:00Z","description":"Bug desc.","priority":"high","links":["concepts/rich.md"],"text":"Issue body."}]',
    )

    note_txt = reader.read_target(st, "concepts/rich.md", fmt="text")
    assert all(
        s in note_txt
        for s in (
            "status=deprecated",
            "created=2026-11-01",
            "Superseded pricing policy.",
            "links=concepts/welcome.md",
            "[Brief](issues:1)",
            "| Pro | $20 |",
        )
    )
    assert "updated=" not in note_txt
    sec_txt = reader.read_target(st, "concepts/rich.md#pricing", fmt="text")
    assert all(s in sec_txt for s in ("status=deprecated", "created=2026-11-01", "owner=finance"))
    ol_txt = reader.read_target(st, "concepts/rich.md", fmt="text", outline=True)
    assert "created=2026-11-01" in ol_txt
    assert "updated=" not in ol_txt
    mem_txt = reader.read_target(st, "issues:1", fmt="text")
    assert all(s in mem_txt for s in ("priority=high", "Bug desc.", "links=concepts/rich.md"))

    q_anchored = render_text.format_query_text(query.query(st, "pricing", scope="concepts/rich.md"), color=False)
    assert "[deprecated, 2026-11-01, ~36 B]" in q_anchored
    q_unanchored = render_text.format_query_text(
        query.query(st, None, kind="note", scope="concepts/rich.md"), color=False
    )
    assert "[deprecated, 2026-11-01, ~" in q_unanchored

    for payload in (
        reader.read_target(st, "actions/b/raw.txt", fmt="raw"),
        reader.read_target(st, "actions/b/raw.txt")["text"],
    ):
        assert "\x1b" not in payload
        assert "\u202e" not in payload
        assert "\U000e0041" not in payload

    colored_cap = reader.read_target(st, "concepts/rich.md", fmt="text", max_bytes=28, color=True)
    assert len(colored_cap.encode("utf-8")) <= 28
    assert colored_cap.endswith("\033[0m")
    assert not colored_cap.endswith("\033[")

    outside_txt = render.format_status_text(
        {
            "brain": "hardened",
            "ok": False,
            "inside_brain": False,
            "counts": {"notes": 1, "memories": 1, "loops": 1},
            "events_seq": 0,
            "loops": {
                "bad": {"enabled": True, "status": "ok\x1b[31m\u202e", "consecutive_failures": 2, "error": "boom"}
            },
        },
        color=False,
    )
    assert "(outside)" in outside_txt
    assert "\x1b[" not in outside_txt
    assert "\u202e" not in outside_txt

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
    assert state.compact_summary({"records": 5, "forgotten": 2, "blob": "x" * 5000}, ()) == {
        "records": 5,
        "forgotten": 2,
        "truncated": True,
    }
    assert cli.run(["read", "concepts/rich.md", "--brain", str(st.root)]) == 0

    # NFD combining marks before a matched heading or body term preserve exact snippet alignment.
    nfd_prefix = "cafe\u0301 " * 120
    nfd_rec = {
        "ref": "concepts/nfd.md",
        "title": "NFD Note",
        "headings": [{"id": "resume", "title": "Re\u0301sume\u0301 Plan", "level": 2}],
        "text": f"{nfd_prefix}Re\u0301sume\u0301 Plan details for launch.",
    }
    snip_h, anc_h, sec_bytes_h, extras_h = query._extract_match_context(nfd_rec, "resume", width=80)  # noqa: SLF001
    assert anc_h == "resume"
    assert sec_bytes_h > 0
    assert extras_h == []
    assert "details for launch" in snip_h
    nfd_body = f"{nfd_prefix}re\u0301sume\u0301 target needle here"
    centered = query._center_snippet(nfd_body, ["needle"], width=60)  # noqa: SLF001
    assert "needle" in centered
