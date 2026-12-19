"""Tests for init_brain, incremental build, unified memories/_notes.jsonl, optional schemas, validate, and review."""

from __future__ import annotations

import json
import os
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from tests.conftest import OBJ_SCHEMA, CliRunner, make_brain

from bf import (
    engine,
    index,
    markdown,
    markdown_syntax,
    models,
    query,
    reader,
    reader_io,
    records,
    refs,
    render,
    render_text,
    review,
    status,
    verify,
    verify_fs,
)
from bf.models import FORMAT, NOTES_FILE, Error, InputError, encode
from bf.storage import Store, iter_jsonl, memory_file


def test_init_brain_incremental_build_sync_and_note_pruning(tmp_path: Path) -> None:
    created = engine.init_brain(tmp_path / "123--My Brain!!")
    assert created["ok"] is True
    assert created["brain"] == "brain-123-my-brain"
    root = Path(created["path"])
    store = Store(root)
    assert not (root / ".agents").exists()
    assert not (root / "skills").exists()
    assert not (root / "usages").exists()
    assert not (root / "docs").exists()
    assert (root / NOTES_FILE).is_file()
    assert (root / ".bf" / "cache" / index.INDEX_NAME).is_file()
    for starter_schema in ("concepts.json", "projects.json", "actions.json"):
        assert (root / "schemas" / starter_schema).is_file()
    assert not (root / "schemas" / "usages.json").exists()
    assert (root / "evals" / "smoke.py").is_file()
    gi = (root / ".gitignore").read_text()
    assert "/memories/*\n!/memories/*.forgotten" in gi
    assert "/usages/" not in gi
    for folder in (
        "projects",
        "concepts",
        "actions",
        "memories",
        "schemas",
        "logs",
        "evals",
        "sensors",
        "routines",
        "agents",
    ):
        assert (root / folder).is_dir()
    for deferred in ("services", "channels", "prompts", "settings"):
        assert not (root / deferred).exists()
    assert verify.validate(store)["ok"]

    reuse_build = engine.build(store)
    assert reuse_build["ok"]
    assert reuse_build["notes"] == 1
    assert reuse_build["written"] == 0
    assert reuse_build["reused"] == 1
    assert reuse_build["output"] == NOTES_FILE
    assert reuse_build["dry_run"] is False

    (root / "actions" / "ship-jsonl" / "attachments").mkdir(parents=True)
    (root / "actions" / "ship-jsonl" / "attachments" / "ext-link").symlink_to(tmp_path)
    store.write(
        "actions/ship-jsonl/index.md", b"---\ntype: action\nstatus: open\ncreated: 2026-11-15\n---\n\n# Ship JSONL\n"
    )
    store.write("actions/ship-jsonl/notes.md", b"# Ignored sibling\n")

    before_dry = store.read(NOTES_FILE)
    dry_action = engine.build(store, dry_run=True)
    assert dry_action["ok"]
    assert dry_action["dry_run"] is True
    assert (dry_action["notes"], dry_action["written"], dry_action["reused"]) == (2, 1, 1)
    assert store.read(NOTES_FILE) == before_dry

    built_action = engine.build(store)
    assert built_action["ok"]
    assert (built_action["notes"], built_action["written"], built_action["reused"]) == (2, 1, 1)
    assert len(list(iter_jsonl(store, NOTES_FILE))) == 2
    assert verify.validate(store)["ok"]

    store.write(
        "schemas/concepts.json",
        json.dumps({"type": "object", "required": ["type", "status"], "additionalProperties": True}).encode(),
    )
    rebuilt_sig = engine.build(store)
    assert rebuilt_sig["ok"]
    assert rebuilt_sig["reused"] == 0

    raw_welcome = store.read("concepts/welcome.md")
    store.write("concepts/unbuilt.md", b"---\ntype: guide\nstatus: draft\n---\n\n# Unbuilt\n")
    val_unbuilt = verify.validate(store)
    assert not val_unbuilt["ok"]
    assert any("missing compiled note for concepts/unbuilt.md" in p for p in val_unbuilt["problems"])
    store.delete("concepts/unbuilt.md")
    assert verify.validate(store)["ok"]

    orig_notes = store.read(NOTES_FILE)
    store.write(
        NOTES_FILE,
        orig_notes + b'{"ref":"concepts/orphan.md","source":"concepts","kind":"note","title":"Orphan"}\n',
    )
    val_orphan = verify.validate(store)
    assert not val_orphan["ok"]
    assert any("orphaned compiled note" in p for p in val_orphan["problems"])
    engine.build(store)
    assert "concepts/orphan.md" not in store.read(NOTES_FILE).decode()
    assert verify.validate(store)["ok"]

    compiled_bytes = store.read(NOTES_FILE)
    store.write("concepts/welcome.md", raw_welcome + b"\nEdited without rebuild.\n")
    assert any("out of sync with concepts/welcome.md" in p for p in verify.validate(store)["problems"])
    store.write(NOTES_FILE, b"{corrupt\n")
    assert any("invalid JSON" in p for p in verify.validate(store)["problems"])
    store.write("concepts/welcome.md", raw_welcome)
    store.write(NOTES_FILE, compiled_bytes)
    assert verify.validate(store)["ok"]

    rows = [json.loads(ln) for ln in store.read(NOTES_FILE).decode().splitlines() if ln.strip()]
    for r in rows:
        if r["ref"] == "actions/ship-jsonl/index.md":
            r["title"] = "Tampered Title"
    store.write(NOTES_FILE, b"".join(encode(r) for r in rows))
    assert any("out of sync with actions/ship-jsonl/index.md" in p for p in verify.validate(store)["problems"])
    # Drop SQLite cache so build recompiles and rewrites the tampered note.
    store.delete(f".bf/cache/{index.INDEX_NAME}")
    assert engine.build(store)["written"] == 1
    assert verify.validate(store)["ok"]

    store.write("concepts/broken-fm.md", b"---\nstatus: [\n---\n# Broken\n")
    bad_build = engine.build(store)
    assert not bad_build["ok"]
    assert "concepts/welcome.md" in store.read(NOTES_FILE).decode()
    store.delete("concepts/broken-fm.md")
    assert engine.build(store)["ok"]

    # Deleting all notes removes memories/_notes.jsonl instead of leaving a 0-byte file.
    empty_b = tmp_path / "empty-notes"
    engine.init_brain(empty_b, name="empty-notes")
    empty_st = Store(empty_b)
    assert empty_st.exists(NOTES_FILE)
    empty_st.delete("concepts/welcome.md")
    assert engine.unbuilt_note_dirs(empty_st, ("concepts", "projects", "actions")) == [
        "actions",
        "concepts",
        "projects",
    ]
    built_after = engine.build(empty_st)
    assert built_after["removed"] == 1
    assert not empty_st.exists(NOTES_FILE)
    assert engine.unbuilt_note_dirs(empty_st, ("concepts", "projects", "actions")) == []
    empty_st.write("concepts/only.md", b"# Only\n")
    assert engine.unbuilt_note_dirs(empty_st, ("concepts", "projects", "actions")) == ["concepts"]
    empty_st.write(NOTES_FILE, b'{"ref":"retired/old.md","source":"retired","kind":"note","title":"Old"}\n')
    assert engine.unbuilt_note_dirs(empty_st, ("concepts", "projects", "actions")) == [
        "actions",
        "concepts",
        "projects",
    ]

    with pytest.raises(Error, match="not empty"):
        engine.init_brain(root)

    file_dst = tmp_path / "not-a-dir"
    file_dst.write_text("x")
    with pytest.raises(Error, match="not a real directory"):
        engine.init_brain(file_dst)

    with pytest.raises(InputError, match="lowercase letter"):
        engine.init_brain(tmp_path / "bad-name", name="Bad_Name")
    assert not (tmp_path / "bad-name").exists()

    dangling = tmp_path / "dangling-link"
    dangling.symlink_to(tmp_path / "missing-target")
    with pytest.raises(Error, match="not a real directory"):
        engine.init_brain(dangling)
    empty_real = tmp_path / "empty-real"
    empty_real.mkdir()
    sym_dir = tmp_path / "sym-empty-dir"
    sym_dir.symlink_to(empty_real)
    with pytest.raises(Error, match="not a real directory"):
        engine.init_brain(sym_dir)

    store.write(
        "concepts/norm-uri.md", b"---\ntype: guide\nstatus: stable\nlinks:\n  - /concepts/welcome.md\n---\n# N\n"
    )
    store.write(
        "concepts/up-uri.md",
        b"---\ntype: guide\nstatus: stable\nlinks:\n  - ../../sib/concepts/welcome.md\n---\n# U\n",
    )
    assert engine.build(store)["ok"] is False
    comp_up = markdown.compile_note(
        "concepts/up-uri.md",
        store.read("concepts/up-uri.md"),
        brain_name="renamed",
        sibling_roots={"sib": "../sib"},
    )
    assert comp_up["links"][0]["kind"] == "brain"
    assert comp_up["links"][0]["to"] == "sib/concepts/welcome.md"
    store.delete("concepts/up-uri.md")

    store.write("concepts/bundle-topic/index.md", b"---\ntype: concept\nstatus: stable\n---\n# Bundle Topic\n")
    store.write("concepts/bundle-topic/outputs/draft.md", b"# Ignored Output\n")
    assert engine.build(store)["ok"]
    assert verify.validate(store)["ok"]
    store.write("schemas/concepts.json", json.dumps({"type": "object", "required": ["owner"]}).encode())
    assert any("missing required 'owner'" in p for p in engine.build(store)["problems"])
    assert any("missing required 'owner'" in p for p in verify.validate(store)["problems"])
    store.write("schemas/concepts.json", OBJ_SCHEMA)
    assert engine.build(store)["ok"]
    assert verify.validate(store)["ok"]
    store.write("concepts/bundle-topic.md", b"---\ntype: concept\nstatus: stable\n---\n# Colliding Flat\n")
    assert any("collides with" in p for p in engine.build(store)["problems"])
    assert any("collides with" in p for p in verify.validate(store)["problems"])
    store.delete("concepts/bundle-topic.md")
    assert engine.build(store)["ok"]
    assert verify.validate(store)["ok"]
    assert reader.read_target(store, "concepts/bundle-topic")["ref"] == "concepts/bundle-topic/index.md"
    assert reader.read_target(store, "concepts/bundle-topic/outputs/draft.md")["kind"] == "file"
    assert query.query(store, "Bundle Topic", kind="note", scope="concepts")["count"] == 1
    with pytest.raises(InputError, match="conflicts with --kind memory"):
        query.query(store, "Bundle Topic", kind="memory", scope="concepts")
    with pytest.raises(InputError, match="reserved"):
        records.ingest(store, "concepts", b"[]")
    assert status.status_summary(store)["counts"]["notes"] >= 3


def test_validate_catches_schema_link_anchor_memory_and_cross_brain_errors(tmp_path: Path, brain: Store) -> None:
    assert verify.validate(brain)["ok"]

    bad_root = tmp_path / "bad-cfg"
    bad_root.mkdir()
    (bad_root / "bf.yaml").write_text("version: 99\nname: bad\n")
    invalid_cfg = verify.validate(Store(bad_root))
    assert not invalid_cfg["ok"]
    assert "version 99" in invalid_cfg["problems"][0]
    assert invalid_cfg["summary"]["errors"] == 1

    sib_root = tmp_path / "sib"
    engine.init_brain(sib_root, name="sib")
    sib = Store(sib_root)
    records.ingest(sib, "events", b'[{"id":"ev-1","title":"Event 1","aliases":["repo:acme/demo"]}]')
    sib.write("memories/corrupt.jsonl", b"{bad\n")
    sib.write("concepts/shared.md", b"---\ntype: guide\nstatus: stable\n---\n\n# Shared\n\n## Known {#known}\n")
    sib.write("concepts/badutf.md", b"\xff\xfe")
    engine.build(sib)

    brain.write(
        "bf.yaml",
        f"version: {FORMAT}\nname: fixture\nbrains:\n  sib: {sib_root}\n  missing-sib: {tmp_path / 'nope'}\n".encode(),
    )

    brain.write(".env", b'BAD_QUOTE="unclosed\\"\n', mode=0o600)
    brain.write("schemas/nested/extra.json", b"{}")
    brain.write("schemas/broken.json", b'{"type": "nope"}')
    brain.write("schemas/projects.json", json.dumps({"type": "object", "required": ["owner"]}).encode())
    brain.write("schemas/concepts.json", json.dumps({"type": "object", "required": ["status"]}).encode())
    brain.write("concepts/incomplete.md", b"---\ntype: guide\n---\n\n# Missing status\n")

    brain.write("actions/demo/index.md", b"---\ntype: action\nstatus: open\ncreated: 2026-11-15\n---\n\n# Demo\n")
    brain.write("actions/demo/outputs/report.md", b"# Report\n\n## Summary {#summary}\n")
    brain.write("actions/demo/outputs/bad.md", b"\xff\xfe")

    # memories/noschema.jsonl is valid because domain schemas are optional.
    brain.write("memories/stray.txt", b"bad")
    brain.write("memories/nested/old.json", b"{}\n")
    brain.write("memories/repos.forgotten", b"ignored\n")
    brain.write("memories/scalar.jsonl", b"123\n")
    brain.write("memories/notes.jsonl", b"{}\n")
    brain.write(
        "memories/noschema.jsonl",
        b'{"id":"n1","ref":"noschema:n1","source":"noschema","kind":"memory","title":"No Schema"}\n',
    )
    brain.write("memories/corrupt.jsonl", b"{broken\n")
    dupe_line = json.dumps(
        {
            "id": "d1",
            "ref": "wrong:d1",
            "source": "wrong",
            "kind": "memory",
            "title": "Dupe",
            "text": "",
            "tags": [],
            "links": [],
        }
    ).encode()
    brain.write("memories/dupes.jsonl", dupe_line + b"\n" + dupe_line + b"\n")
    brain.write(
        "memories/relbad.jsonl",
        json.dumps(
            {
                "id": "r1",
                "ref": "relbad:r1",
                "source": "relbad",
                "kind": "memory",
                "title": "Bad relations",
                "text": "",
                "tags": [],
                "links": [
                    {"to": "concepts:welcome", "kind": "record", "anchor": "", "meta": {}, "section": ""},
                    {"to": "projects:bad", "kind": "note", "anchor": "", "meta": {}, "section": ""},
                    {"to": "projects/../../etc/passwd", "kind": "note", "anchor": "", "meta": {}, "section": ""},
                    {"to": "javascript:alert(1)", "kind": "url", "anchor": "", "meta": {}, "section": ""},
                    {"to": "sib/notes:bad", "kind": "brain", "anchor": "", "meta": {}, "section": ""},
                    {"to": "meetings:decision-1", "kind": "record", "anchor": "frag", "meta": {}, "section": ""},
                ],
            }
        ).encode()
        + b"\n",
    )
    brain.write(
        "memories/wrongkind.jsonl",
        json.dumps(
            {"id": "k1", "ref": "wrongkind:k1", "source": "wrongkind", "kind": "concept", "title": "Wrong kind"}
        ).encode()
        + b"\n",
    )

    records.ingest(brain, "repos", b'[{"id":"r1","title":"Local repo","aliases":["repo:local/one"]}]')

    brain.write("projects/badstale.md", b"---\ntype: project\nstatus: draft\nowner: alice\nstale_after: -5\n---\n# S\n")
    brain.write(
        "projects/badstaledur.md", b"---\ntype: project\nstatus: draft\nowner: alice\nstale_after: nope\n---\n# S2\n"
    )
    brain.write(
        "projects/hugestale.md", b"---\ntype: project\nstatus: draft\nowner: alice\nstale_after: 999y\n---\n# S3\n"
    )
    brain.write(
        "projects/escape.md",
        b"---\ntype: project\nstatus: draft\nowner: alice\n---\n\n# Escape\n\n"
        b"- [Unknown brain](../../undeclared/concepts/x.md)\n",
    )
    brain.write(
        "projects/links.md",
        b"---\ntype: project\nstatus: draft\nowner: alice\nstale_after: 30d\nentity: org:acme\naliases: [proj:links]\n---\n\n"
        b"# Link Matrix\n\n"
        b"- [External](https://example.com)\n"
        b"- [Good memory](repos:r1)\n"
        b"- [Bad rec frag](repos:r1#.title)\n"
        b"- [Missing memory](repos:missing)\n"
        b"- [Good attachment](../actions/demo/outputs/report.md#summary)\n"
        b"- [Bad attachment anchor](../actions/demo/outputs/report.md#missing)\n"
        b"- [Unreadable attachment](../actions/demo/outputs/bad.md#sec)\n"
        b"- [Missing note](../concepts/ghost.md)\n"
        b"- [Missing anchor](../concepts/welcome.md#no-such-heading)\n"
        b"- [Good sib note](../../sib/concepts/shared.md#known)\n"
        b"- [Bad sib anchor](../../sib/concepts/shared.md#missing)\n"
        b"- [Bad sib note](../../sib/concepts/missing.md)\n"
        b"- [Corrupt sib heading](../../sib/concepts/badutf.md#sec)\n",
    )

    engine.build(brain)
    report = verify.validate(brain, all_problems=True)
    assert not report["ok"]
    joined = "\n".join(report["problems"])
    assert "noschema" not in joined
    for expected in (
        ".env:1: unclosed quote",
        "schemas/nested: schemas/ holds only flat",
        "schemas/broken.json: invalid JSON Schema",
        "projects/offline.md: missing required 'owner'",
        "projects/badstale.md:",
        "projects/badstaledur.md:",
        "projects/hugestale.md: stale_after",
        "concepts/incomplete.md: missing required 'status'",
        "memories/stray.txt: memories/ holds flat <source>.jsonl files",
        "memories/nested: memories/ holds flat <source>.jsonl files",
        "memories/scalar.jsonl:1: expected a JSON object",
        "memories/notes.jsonl: invalid or reserved source",
        "memories/corrupt.jsonl:1: invalid JSON",
        "duplicate record id 'd1' in dupes",
        "memories/dupes.jsonl:1: source must equal 'dupes'",
        "memories/dupes.jsonl:1: ref must equal 'dupes:d1'",
        "memories/relbad.jsonl:1: record link 'concepts:welcome' must use <source>:<id>",
        "memories/relbad.jsonl:1: note link 'projects:bad' must target a note directory",
        "memories/relbad.jsonl:1: note link 'projects/../../etc/passwd' must target a note directory",
        "memories/relbad.jsonl:1: url link must use https://",
        "memories/relbad.jsonl:1: cross-brain link 'sib/notes:bad' must target a sibling note under concepts/, projects/, or actions/",
        "memories/wrongkind.jsonl:1: kind must equal 'memory'",
        "bf.yaml brains.missing-sib:",
        "record links do not support #anchor fragments",
        "missing anchor #missing in actions/demo/outputs/report.md",
        "actions/demo/outputs/bad.md: note is not UTF-8",
        "broken link to concepts/ghost.md",
        "broken link to repos:missing",
        "missing anchor #no-such-heading in concepts/welcome.md",
        "leaves the brain",
        "missing cross-brain anchor sib/concepts/shared.md#missing",
        "broken cross-brain link sib/concepts/missing.md",
    ):
        assert expected in joined, f"missing expected problem {expected!r} in:\n{joined}"

    assert refs.record_link_problem({"kind": "record", "to": "github:foo\nbar", "anchor": ""})
    assert refs.record_link_problem({"kind": "url", "to": "https://example.com\n", "anchor": ""})
    assert refs.record_link_problem({"kind": "brain", "to": "sib\\x/concepts/a.md", "anchor": ""})


def test_review_computes_newer_evidence_due_future_updated_and_tasks(brain: Store) -> None:
    now = datetime(2026, 11, 15, 12, 0, tzinfo=UTC)

    brain.write(
        "concepts/old-dep.md",
        b"---\ntype: guide\nstatus: deprecated\nupdated: 2026-01-01\nstale_after: 1d\n---\n\n# Old\n\n- [ ] Ignored\n",
    )
    brain.write(
        "projects/done-proj.md",
        b"---\ntype: project\nstatus: done\nupdated: 2026-01-01\nstale_after: 1d\n---\n\n# Done\n\n- [ ] Ignored\n",
    )
    brain.write(
        "projects/archived-proj.md",
        b"---\ntype: project\nstatus: archived\nupdated: 2026-01-01\nstale_after: 1d\n---\n\n# Archived\n\n- [ ] Ignored\n",
    )
    brain.write(
        "actions/cancelled-act/index.md",
        b"---\ntype: action\nstatus: cancelled\ncreated: 2026-01-01\nstale_after: 1d\n---\n\n# Cancelled\n\n- [ ] Ignored\n",
    )
    brain.write(
        "actions/active/index.md",
        b"---\ntype: action\nstatus: open\ncreated: 2026-11-10\nupdated: '2026-11-10T12:00:00+02:00'\ndescription: Ship v1\n---\n\n# Ship v1\n\n- [ ] Task A\n",
    )
    brain.write(
        "projects/future.md",
        b"---\ntype: project\nstatus: active\nupdated: 2026-12-01\nstale_after: 2026-11-01T10:00:00+02:00\n---\n\n# Future\n",
    )
    brain.write(
        "projects/overdue.md",
        b"---\ntype: project\nstatus: active\nupdated: 2026-10-01\nstale_after: 14d\nentity: /projects/overdue.md\n---\n\n# Overdue\n",
    )
    brain.write(
        "projects/fresh-hours.md",
        b"---\ntype: project\nstatus: active\nupdated: '2026-11-15T06:00:00Z'\nstale_after: 12h\n---\n\n# Fresh Hours\n",
    )
    brain.write(
        "projects/overflow-dur.md",
        b"---\ntype: project\nstatus: active\nupdated: 2026-11-15\nstale_after: 9999y\n---\n\n# Overflow Dur\n",
    )
    records.ingest(
        brain,
        "jira",
        json.dumps(
            [
                {
                    "id": "WEB-9",
                    "title": "Launch update",
                    "updated": "2026-11-12T08:00:00Z",
                    "links": ["/projects/offline.md"],
                    "aliases": ["alias:web-9"],
                }
            ]
        ).encode(),
        now=now,
    )

    brain.write(
        "concepts/newer-note.md",
        b"---\ntype: guide\nstatus: stable\nupdated: 2026-11-14\n"
        b"links:\n"
        b"  - { to: /projects/overdue.md, rel: cites }\n"
        b"  - { to: 'https://example.com/acme/web#readme', rel: cites }\n"
        b"---\n\n# Newer {#top}\n\n"
        b"See [overdue](../projects/overdue.md), [self](#top), "
        b"and [repo](https://example.com/acme/web#readme).\n",
    )
    brain.write("memories/broken.jsonl", b"{bad\n")
    brain.write("memories/notes.jsonl", b"{}\n")
    brain.write("memories/scalar.jsonl", b"123\n")
    brain.write(
        "memories/rawlinks.jsonl",
        b'{"id":"r1","ref":"rawlinks:r1","source":"rawlinks","kind":"memory","title":"R","updated":"2026-11-13",'
        b'"links":[{"to":"projects/overdue.md#top","kind":"note","anchor":"top","meta":{},"section":""}]}\n',
    )

    brain.write(
        "projects/aliased.md",
        b"---\ntype: project\nstatus: active\nupdated: 2026-11-09\n"
        b"review_aliases: true\n"
        b"aliases: [repo:acme/web, https://example.com/acme/web]\n---\n\n# Aliased\n\n"
        b"Self reference to <https://example.com/acme/web>.\n",
    )
    brain.write(
        "concepts/created-only.md",
        b"---\ntype: guide\nstatus: stable\ncreated: '2026-11-10T12:00:00+02:00'\nstale_after: 30d\n---\n\n# Created Only\n",
    )
    brain.write(
        "concepts/tz-upd.md",
        b"---\ntype: guide\nstatus: stable\nupdated: '2026-11-15T13:30:00+02:00'\nstale_after: 15m\n---\n# TZ Upd\n",
    )
    brain.write(
        "concepts/undated-dur.md",
        b"---\ntype: guide\nstatus: stable\nstale_after: 7d\n---\n# Undated Dur\n",
    )
    records.ingest(
        brain,
        "github",
        json.dumps(
            [
                {
                    "id": "pr-7",
                    "title": "Alias PR",
                    "updated": "2026-11-10T11:00:00Z",
                    "links": [
                        {"to": "urn:repo:acme/web", "meta": {"rel": "repo"}},
                        {"to": "/concepts/created-only.md", "meta": {"rel": "topic"}},
                    ],
                }
            ]
        ).encode(),
        now=now,
    )

    engine.build(brain)
    # Drop SQLite index first to exercise JSONL fallback.
    brain.delete(f".bf/cache/{index.INDEX_NAME}")
    rep = review.review(brain, now=now)
    assert rep["brain"] == "fixture"
    assert rep["ok"] is False
    assert rep["index_stale"] is True
    assert len(rep["problems"]) == 1
    assert "memories/broken.jsonl" in rep["problems"][0]
    assert rep["total_tasks_open"] == 2
    assert "actions_open" not in rep
    assert rep["total_stale"] == len(rep["stale"])
    assert rep["truncated"] is False

    stale_by_ref = {item["ref"]: item for item in rep["stale"]}
    assert "projects/fresh-hours.md" not in stale_by_ref
    assert "projects/overflow-dur.md" not in stale_by_ref
    assert stale_by_ref["concepts/tz-upd.md"]["reasons"] == ["due"]
    assert stale_by_ref["concepts/undated-dur.md"]["reasons"] == ["due"]
    assert stale_by_ref["projects/future.md"]["reasons"] == ["future_updated", "due"]
    assert stale_by_ref["projects/overdue.md"] == {
        "ref": "projects/overdue.md",
        "title": "Overdue",
        "reasons": ["due", "newer_evidence"],
        "newer": ["concepts/newer-note.md", "rawlinks:r1"],
    }
    assert stale_by_ref["projects/offline.md"] == {
        "ref": "projects/offline.md",
        "title": "Offline retrieval",
        "reasons": ["newer_evidence"],
        "newer": ["jira:WEB-9"],
    }
    assert stale_by_ref["projects/aliased.md"] == {
        "ref": "projects/aliased.md",
        "title": "Aliased",
        "reasons": ["newer_evidence"],
        "newer": ["concepts/newer-note.md", "github:pr-7"],
    }
    assert stale_by_ref["concepts/created-only.md"] == {
        "ref": "concepts/created-only.md",
        "title": "Created Only",
        "reasons": ["newer_evidence"],
        "newer": ["github:pr-7"],
    }

    for bad_f in ("memories/broken.jsonl", "memories/notes.jsonl", "memories/scalar.jsonl", "projects/overflow-dur.md"):
        brain.delete(bad_f)
    assert engine.build(brain)["ok"]
    rep_idx = review.review(brain, now=now)
    assert rep_idx["ok"] is True
    assert "index_stale" not in rep_idx
    idx_by_ref = {item["ref"]: item for item in rep_idx["stale"]}
    assert idx_by_ref["projects/offline.md"] == stale_by_ref["projects/offline.md"]
    assert idx_by_ref["projects/aliased.md"] == stale_by_ref["projects/aliased.md"]
    assert idx_by_ref["concepts/created-only.md"] == stale_by_ref["concepts/created-only.md"]


def test_review_future_dated_memory_records_fall_back_to_ingested_at(
    brain: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
    ingested_before = datetime(2026, 11, 28, 10, 0, tzinfo=UTC)
    ingested_after = datetime(2026, 11, 30, 10, 0, tzinfo=UTC)

    brain.write(
        "projects/retirements.md",
        b"---\ntype: project\nstatus: active\nupdated: '2026-11-29'\nlinks:\n  - deadlines:model-a\n---\n# Retirements\n",
    )
    brain.write(
        "projects/conference.md",
        b"---\ntype: project\nstatus: active\nupdated: '2026-11-29'\n---\n# Conference\n",
    )
    brain.write(
        "projects/today-ev.md",
        b"---\ntype: project\nstatus: active\nupdated: '2026-11-25'\nlinks:\n  - events:today-date\n---\n# Today Ev\n",
    )
    brain.write(
        "projects/past-ev.md",
        b"---\ntype: project\nstatus: active\nupdated: '2026-11-20'\nlinks:\n  - past:item-1\n---\n# Past Ev\n",
    )
    records.ingest(
        brain,
        "past",
        json.dumps([{"id": "item-1", "title": "Past item", "created": "2026-11-25T10:00:00Z"}]).encode(),
        now=ingested_before,
    )
    records.ingest(
        brain,
        "deadlines",
        json.dumps([{"id": "model-a", "title": "Model A retirement", "created": "2027-07-12"}]).encode(),
        now=ingested_before,
    )
    records.ingest(
        brain,
        "events",
        json.dumps(
            [
                {
                    "id": "future-talk",
                    "title": "Upcoming talk",
                    "created": "2027-02-01T09:00:00Z",
                    "links": [{"to": "/projects/conference.md", "meta": {"rel": "about"}}],
                },
                {"id": "today-date", "title": "Date-only today", "created": "2026-11-30"},
            ]
        ).encode(),
        now=ingested_before,
    )
    engine.build(brain)

    for use_index in (True, False):
        if not use_index:
            brain.delete(f".bf/cache/{index.INDEX_NAME}")
        rep = review.review(brain, now=now)
        stale_by_ref = {item["ref"]: item for item in rep["stale"]}
        assert "projects/retirements.md" not in stale_by_ref
        assert "projects/conference.md" not in stale_by_ref
        assert stale_by_ref["projects/today-ev.md"]["reasons"] == ["newer_evidence"]
        assert stale_by_ref["projects/past-ev.md"]["reasons"] == ["newer_evidence"]

    # Mid-hydration IndexStaleError falls back atomically to full JSONL scan with `index_stale: True`.
    engine.build(brain)

    def _raise_stale(*_args: object, **_kwargs: object) -> dict[str, dict[str, object]]:
        raise index.IndexStaleError("simulated concurrent change during hydration")

    with monkeypatch.context() as mp:
        mp.setattr(index, "hydrate_rows", _raise_stale)
        rep_stale = review.review(brain, now=now)
    assert rep_stale["ok"] is True
    assert rep_stale["index_stale"] is True
    stale_fallback = {item["ref"]: item for item in rep_stale["stale"]}
    assert set(stale_fallback) == {"projects/today-ev.md", "projects/past-ev.md"}

    # Re-ingesting the future-dated record with a change bumps `ingested_at` past the note's `updated`, flagging it.
    records.ingest(
        brain,
        "deadlines",
        json.dumps([{"id": "model-a", "title": "Model A retirement moved", "created": "2027-09-01"}]).encode(),
        now=ingested_after,
    )
    engine.build(brain)
    for use_index in (True, False):
        if not use_index:
            brain.delete(f".bf/cache/{index.INDEX_NAME}")
        rep = review.review(brain, now=now)
        stale_by_ref = {item["ref"]: item for item in rep["stale"]}
        assert stale_by_ref["projects/retirements.md"]["reasons"] == ["newer_evidence"]
        assert stale_by_ref["projects/retirements.md"]["newer"] == ["deadlines:model-a"]


def test_review_excludes_related_to_links_from_newer_evidence(brain: Store) -> None:
    """`rel=related-to` links stay indexed/validated for query & check without cascading `newer_evidence`."""
    now = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)

    brain.write(
        "concepts/hub.md",
        b"---\ntype: concept\nstatus: stable\nupdated: 2026-11-20\n---\n\n# Hub\n\nSee [Older Nav](older-nav.md).\n",
    )
    brain.write(
        "concepts/older-nav.md",
        b"---\ntype: concept\nstatus: stable\nupdated: 2026-11-10\n"
        b"entity: topic:nav\n"
        b"links:\n"
        b"  - { to: /concepts/hub.md, rel: related-to }\n"
        b"  - { to: 'feed:m1', rel: related-to }\n"
        b"  - { to: 'feed:m2', rel: related-to }\n"
        b"---\n\n# Older Nav\n",
    )
    brain.write(
        "projects/cited-note.md",
        b"---\ntype: project\nstatus: active\nupdated: 2026-11-10\n"
        b"entity: topic:cited\n"
        b"links:\n"
        b"  - { to: /concepts/hub.md, rel: depends-on }\n"
        b"  - { to: 'feed:m1', rel: cites }\n"
        b"  - { to: /concepts/hub.md, rel: follows }\n"
        b"---\n\n# Cited Note\n\n"
        b"Evidence: [M1](feed:m1) and [Hub](../concepts/hub.md).\n",
    )
    brain.write(
        "projects/unmarked-note.md",
        b"---\ntype: project\nstatus: active\nupdated: 2026-11-10\n---\n\n# Unmarked Note\n\n"
        b"Links to [Hub](../concepts/hub.md) and [M2](feed:m2).\n",
    )

    records.ingest(
        brain,
        "feed",
        json.dumps(
            [
                {
                    "id": "m1",
                    "title": "Shared Evidence M1",
                    "updated": "2026-11-21T10:00:00Z",
                    "links": [
                        {"to": "/concepts/older-nav.md", "meta": {"rel": "related-to"}},
                        {"to": "urn:topic:nav", "meta": {"rel": "related-to"}},
                    ],
                },
                {
                    "id": "m2",
                    "title": "Evidence M2",
                    "updated": "2026-11-22T10:00:00Z",
                    "links": [
                        {"to": "/projects/cited-note.md", "meta": {"rel": "cites"}},
                        {"to": "urn:topic:cited"},
                    ],
                },
            ]
        ).encode(),
        now=now,
    )

    assert engine.build(brain)["ok"] is True
    assert verify.validate(brain)["ok"] is True

    for use_index in (True, False):
        if not use_index:
            brain.delete(f".bf/cache/{index.INDEX_NAME}")
        rep = review.review(brain, now=now)
        assert rep["ok"] is True
        stale_by_ref = {item["ref"]: item for item in rep["stale"]}

        # `related-to` links (note->note, note->record, and memory->note/alias) never trigger `newer_evidence`.
        assert "concepts/older-nav.md" not in stale_by_ref
        assert "concepts/hub.md" not in stale_by_ref

        # Explicit `cites`, `depends-on`, `follows`, and memory `<source>:<id>` links trigger `newer_evidence`,
        # while unmarked inline prose note links default to lateral `related-to`.
        assert stale_by_ref["projects/cited-note.md"]["reasons"] == ["newer_evidence"]
        assert stale_by_ref["projects/cited-note.md"]["newer"] == ["concepts/hub.md", "feed:m1", "feed:m2"]
        assert stale_by_ref["projects/unmarked-note.md"]["reasons"] == ["newer_evidence"]
        assert stale_by_ref["projects/unmarked-note.md"]["newer"] == ["feed:m2"]

        # `bf query --links-to` keeps returning both explicit and defaulted `related-to` links in SQLite and JSONL fallback.
        hub_backlinks = {item["ref"] for item in query.query(brain, links_to="concepts/hub.md")["items"]}
        assert {"concepts/older-nav.md", "projects/unmarked-note.md"} <= hub_backlinks
        m1_backlinks = {item["ref"] for item in query.query(brain, links_to="feed:m1")["items"]}
        assert {"concepts/older-nav.md", "projects/cited-note.md"} <= m1_backlinks
        nav_backlinks = {item["ref"] for item in query.query(brain, links_to="concepts/older-nav.md")["items"]}
        assert {"concepts/hub.md", "feed:m1"} <= nav_backlinks


def test_review_structural_links_skip_incoming_hub_noise_and_keep_outgoing_direction(brain: Store) -> None:
    """Incoming `owner`, `part-of`, and `depends-on` edges never mark target hubs stale, while outgoing edges still do."""
    now = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)

    brain.write(
        "concepts/team-owner.md",
        b"---\ntype: concept\nstatus: stable\nupdated: 2026-11-10\n"
        b"review_aliases: true\naliases: [team:core]\n---\n\n# Team Owner\n",
    )
    brain.write(
        "concepts/umbrella.md",
        b"---\ntype: concept\nstatus: stable\nupdated: 2026-11-10\n---\n\n# Umbrella\n",
    )
    brain.write(
        "concepts/platform.md",
        b"---\ntype: concept\nstatus: stable\nupdated: 2026-11-10\n---\n\n# Platform\n",
    )
    brain.write(
        "concepts/evidence-target.md",
        b"---\ntype: concept\nstatus: stable\nupdated: 2026-11-10\n---\n\n# Evidence Target\n",
    )
    brain.write(
        "concepts/newer-upstream.md",
        b"---\ntype: concept\nstatus: stable\nupdated: 2026-11-22\n---\n\n# Newer Upstream\n",
    )

    # Newer child/dependent notes pointing structurally to older hubs must NOT mark the hubs stale.
    brain.write(
        "projects/owned-app.md",
        b"---\ntype: project\nstatus: active\nupdated: 2026-11-20\n"
        b"links:\n  - { to: /concepts/team-owner.md, rel: owner }\n---\n\n# Owned App\n",
    )
    brain.write(
        "projects/sub-proj.md",
        b"---\ntype: project\nstatus: active\nupdated: 2026-11-20\n"
        b"links:\n  - { to: /concepts/umbrella.md, rel: part-of }\n---\n\n# Sub Project\n",
    )
    brain.write(
        "projects/consumer.md",
        b"---\ntype: project\nstatus: active\nupdated: 2026-11-20\n"
        b"links:\n  - { to: /concepts/platform.md, rel: depends-on }\n---\n\n# Consumer\n",
    )
    brain.write(
        "projects/citer.md",
        b"---\ntype: project\nstatus: active\nupdated: 2026-11-20\n"
        b"links:\n  - { to: /concepts/evidence-target.md, rel: evidence }\n---\n\n# Citer\n",
    )
    brain.write(
        "projects/lateral.md",
        b"---\ntype: project\nstatus: active\nupdated: 2026-11-20\n"
        b"links:\n  - { to: /concepts/team-owner.md, rel: related-to }\n---\n\n# Lateral\n",
    )

    # Older notes pointing structurally to a newer upstream note MUST still flag newer_evidence on the referencing note.
    brain.write(
        "projects/older-dependent.md",
        b"---\ntype: project\nstatus: active\nupdated: 2026-11-10\n"
        b"links:\n  - { to: /concepts/newer-upstream.md, rel: depends-on }\n---\n\n# Older Dependent\n",
    )
    brain.write(
        "projects/older-child.md",
        b"---\ntype: project\nstatus: active\nupdated: 2026-11-10\n"
        b"links:\n  - { to: /concepts/newer-upstream.md, rel: part-of }\n---\n\n# Older Child\n",
    )
    brain.write(
        "projects/older-owned.md",
        b"---\ntype: project\nstatus: active\nupdated: 2026-11-10\n"
        b"links:\n  - { to: /concepts/newer-upstream.md, rel: owner }\n---\n\n# Older Owned\n",
    )

    records.ingest(
        brain,
        "feed",
        json.dumps(
            [
                {
                    "id": "r-owner",
                    "title": "Owned Repo",
                    "updated": "2026-11-21T10:00:00Z",
                    "links": [
                        {"to": "/concepts/team-owner.md", "meta": {"rel": "owner"}},
                        {"to": "team:core", "meta": {"rel": "owner"}},
                    ],
                },
                {
                    "id": "r-part",
                    "title": "Sub Component",
                    "updated": "2026-11-21T10:00:00Z",
                    "links": [{"to": "/concepts/umbrella.md", "meta": {"rel": "part-of"}}],
                },
                {
                    "id": "r-dep",
                    "title": "Downstream Service",
                    "updated": "2026-11-21T10:00:00Z",
                    "links": [{"to": "/concepts/platform.md", "meta": {"rel": "depends-on"}}],
                },
                {
                    "id": "r-ev",
                    "title": "Fresh Audit",
                    "updated": "2026-11-21T10:00:00Z",
                    "links": [{"to": "/concepts/evidence-target.md", "meta": {"rel": "evidence"}}],
                },
            ]
        ).encode(),
        now=now,
    )

    assert engine.build(brain)["ok"] is True
    assert verify.validate(brain)["ok"] is True

    target_refs = (
        "concepts/team-owner.md",
        "concepts/umbrella.md",
        "concepts/platform.md",
        "concepts/evidence-target.md",
        "concepts/newer-upstream.md",
        "projects/older-dependent.md",
        "projects/older-child.md",
        "projects/older-owned.md",
    )

    for use_index in (True, False):
        if not use_index:
            brain.delete(f".bf/cache/{index.INDEX_NAME}")
        for rep in (review.review(brain, now=now), review.review(brain, now=now, refs=target_refs)):
            assert rep["ok"] is True
            stale_by_ref = {item["ref"]: item for item in rep["stale"]}

            # Incoming owner / part-of / depends-on edges (from notes, aliases, or memories) do NOT flag target hubs.
            assert "concepts/team-owner.md" not in stale_by_ref
            assert "concepts/umbrella.md" not in stale_by_ref
            assert "concepts/platform.md" not in stale_by_ref
            assert "concepts/newer-upstream.md" not in stale_by_ref

            # Incoming evidence edges still flag the target note.
            assert stale_by_ref["concepts/evidence-target.md"]["reasons"] == ["newer_evidence"]
            assert stale_by_ref["concepts/evidence-target.md"]["newer"] == ["feed:r-ev", "projects/citer.md"]

            # Outgoing depends-on / part-of / owner edges still flag referencing notes when upstream target is newer.
            for older_ref in ("projects/older-dependent.md", "projects/older-child.md", "projects/older-owned.md"):
                assert stale_by_ref[older_ref]["reasons"] == ["newer_evidence"]
                assert stale_by_ref[older_ref]["newer"] == ["concepts/newer-upstream.md"]

        # Structural backlinks stay indexed and queryable via `bf query --links-to`.
        owner_bl = {item["ref"] for item in query.query(brain, links_to="concepts/team-owner.md")["items"]}
        assert {"projects/owned-app.md", "projects/lateral.md", "feed:r-owner"} <= owner_bl
        umbrella_bl = {item["ref"] for item in query.query(brain, links_to="concepts/umbrella.md")["items"]}
        assert {"projects/sub-proj.md", "feed:r-part"} <= umbrella_bl
        platform_bl = {item["ref"] for item in query.query(brain, links_to="concepts/platform.md")["items"]}
        assert {"projects/consumer.md", "feed:r-dep"} <= platform_bl


def test_validate_warnings_strict_limit_and_review_caps(tmp_path: Path) -> None:
    created = engine.init_brain(tmp_path / "v20")
    store = Store(Path(created["path"]))
    now = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)

    store.write(
        "bf.yaml",
        (f"version: {FORMAT}\nname: v20\nloops:\n  snapsrc:\n    run: [echo, ok]\n    ingest: snapshot\n").encode(),
    )
    records.ingest(store, "snapsrc", b'[{"id":"kept","title":"Kept"}]\n', now=now)
    records.ingest(store, "fgsrc", b'[{"id":"gone","title":"Gone"}]\n', now=now)
    store.write("memories/fgsrc.forgotten", b"gone\n")
    store.delete("memories/fgsrc.jsonl")
    store.write(
        "concepts/refs.md",
        b"---\ntype: guide\nstatus: stable\nupdated: 2026-11-10\n---\n\n# Refs\n\n"
        b"[Snap](snapsrc:missing) [Forgotten](fgsrc:gone) [Unknown](unksrc:missing)\n",
    )
    engine.build(store)
    w_only = verify.validate(store, limit=2)
    assert not w_only["ok"]
    assert w_only["truncated"] is True
    assert len(w_only["problems"]) == 2
    assert w_only["summary"]["warnings"] == 2
    assert w_only["summary"]["errors"] == 1

    store.write(
        "concepts/refs.md",
        b"---\ntype: guide\nstatus: stable\nupdated: 2026-11-10\n---\n\n# Refs\n\n"
        b"[Snap](snapsrc:missing) [Forgotten](fgsrc:gone)\n",
    )
    engine.build(store)
    ok_warn = verify.validate(store)
    assert ok_warn["ok"] is True
    assert ok_warn["summary"]["warnings"] == 2
    assert not verify.validate(store, strict=True)["ok"]
    with pytest.raises(InputError):
        verify.validate(store, limit=0)
    with pytest.raises(InputError):
        verify.validate(store, limit=5001)

    store.write(
        "bf.yaml",
        f"version: {FORMAT}\nname: v20\nbrains:\n  offline-sib: {tmp_path / 'not-mounted'}\n".encode(),
    )
    store.delete("concepts/refs.md")
    engine.build(store)
    w_sib = verify.validate(store)
    assert w_sib["ok"] is True
    assert w_sib["summary"]["warnings"] == 1
    assert any("bf.yaml brains.offline-sib:" in p for p in w_sib["problems"])
    assert verify.validate(store, strict=True)["ok"] is False
    store.write(
        "concepts/use-sib.md", b"---\ntype: guide\nstatus: stable\n---\n# Use\n\n[X](../../not-mounted/concepts/a.md)\n"
    )
    engine.build(store)
    err_sib = verify.validate(store)
    assert err_sib["ok"] is False
    assert err_sib["summary"]["errors"] >= 1
    store.delete("concepts/use-sib.md")
    store.write("bf.yaml", f"version: {FORMAT}\nname: v20\n".encode())
    engine.build(store)

    recs = [{"id": f"n{i}", "title": f"N{i}", "updated": "2026-11-19T12:00:00Z"} for i in range(7)]
    records.ingest(store, "ev", json.dumps(recs).encode(), now=now)
    links_md = " ".join(f"[N{i}](ev:n{i})" for i in range(7))
    store.write(
        "concepts/many.md",
        f"---\ntype: guide\nstatus: stable\nupdated: 2026-11-10\n---\n# Many\n\n{links_md}\n".encode(),
    )
    engine.build(store)
    rev_lim = review.review(store, now=now, limit=1)
    assert rev_lim["total_stale"] >= 1
    assert rev_lim["stale"][0]["newer_count"] == 7
    assert rev_lim["stale"][0]["newer_truncated"] is True
    assert len(rev_lim["stale"][0]["newer"]) == 5
    with pytest.raises(InputError):
        review.review(store, limit=0)
    with pytest.raises(InputError):
        review.review(store, limit=5001)


def test_engine_edge_paths_readonly_and_scan_caps(tmp_path: Path) -> None:
    sib = engine.init_brain(tmp_path / "sib")
    sib_store = Store(Path(sib["path"]))
    records.ingest(sib_store, "ev", b'[{"id":"e1","title":"E1","created":"2026-11-18T10:00:00Z"}]')

    main = engine.init_brain(tmp_path / "main")
    store = Store(Path(main["path"]))
    store.write("bf.yaml", f"version: {FORMAT}\nname: main\nbrains:\n  sib: ../sib\n".encode())
    records.ingest(store, "ev", b'[{"id":"r1","title":"R1","created":"2026-11-18T10:00:00Z"}]')
    store.write(
        "concepts/edges.md",
        b"---\ntype: guide\nstatus: stable\nupdated: 2026-11-10\n---\n# Edges\n\n"
        b"[Ok](../../sib/concepts/welcome.md) [BadRec](ev:r1#a)\n",
    )
    engine.build(store)
    store.write("memories/bad.txt", b"bad\n")
    store.write("memories/fg.forgotten", b"\xff\xfe")
    val = verify.validate(store, all_problems=True)
    assert val["ok"] is False
    assert any("bad.txt" in p for p in val["problems"])
    assert any("not valid UTF-8" in p for p in val["problems"])
    assert any("record links do not support #anchor fragments" in p for p in val["problems"])

    store.write("concepts/bad.md", b"\xff\xfe")
    val_unreadable = verify.validate(store, all_problems=True)
    assert any("note is not UTF-8" in p for p in val_unreadable["problems"])
    store.delete("concepts/bad.md")

    inv_root = tmp_path / "cache-inv"
    engine.init_brain(inv_root, name="cache-inv")
    inv_store = Store(inv_root)
    now = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
    inv_store.write(
        "projects/sub/roadmap.md",
        b"---\ntype: project\nstatus: active\nupdated: 2026-10-01\nstale_after: 14d\n---\n\n# Roadmap\n\n- [ ] Nested task\n",
    )
    assert engine.build(inv_store, now=now)["ok"]
    assert verify.validate(inv_store)["ok"]
    rev = review.review(inv_store, now=now)
    assert rev["total_tasks_open"] == 1
    assert any(it["ref"] == "projects/sub/roadmap.md" and "due" in it["reasons"] for it in rev["stale"])

    records.ingest(
        inv_store,
        "src1",
        json.dumps(
            [{"id": "r1", "title": "Rec1", "aliases": ["urn:demo:r1"], "links": ["concepts/welcome.md"]}]
        ).encode(),
        now=now,
    )
    assert verify.validate(inv_store)["ok"] is True

    inv_store.write("schemas/src1.json", json.dumps({"type": "object", "required": ["owner"]}).encode())
    records.ingest(inv_store, "src1", b'[{"id":"r2","title":"Rec2","owner":"bob"}]', now=now)
    assert not verify.validate(inv_store)["ok"]
    inv_store.write("schemas/src1.json", OBJ_SCHEMA)
    assert verify.validate(inv_store)["ok"] is True

    inv_store.write("schemas/record.json", b'{"type":"object"}')
    assert any("reserved schema name 'record'" in p for p in verify.validate(inv_store)["problems"])
    inv_store.delete("schemas/record.json")

    inv_store.write("schemas/concepts.json", b"{broken")
    before_c = inv_store.read(NOTES_FILE)
    bad_b = engine.build(inv_store)
    assert not bad_b["ok"]
    assert bad_b["written"] == 0
    assert inv_store.read(NOTES_FILE) == before_c
    assert any("schemas/concepts.json" in p for p in verify.validate(inv_store)["problems"])
    inv_store.write("schemas/concepts.json", OBJ_SCHEMA)

    (inv_root / "concepts" / "bad-link.md").symlink_to(inv_root / "bf.yaml")
    scan_fail = engine.build(inv_store)
    assert not scan_fail["ok"]
    assert scan_fail["written"] == 0
    assert inv_store.read(NOTES_FILE) == before_c
    (inv_root / "concepts" / "bad-link.md").unlink()

    orig_c = inv_store.read(NOTES_FILE)
    inv_store.write(
        NOTES_FILE,
        orig_c + b'{"ref":"concepts/welcome.md","source":"concepts","kind":"note","title":"Dup"}\n',
    )
    assert any("duplicate compiled note" in p for p in verify.validate(inv_store)["problems"])
    inv_store.write(NOTES_FILE, orig_c)

    (inv_root / ".bf").chmod(0o500)
    try:
        assert verify.validate(inv_store)["ok"] is True
        assert review.review(inv_store, now=now)["ok"] is True
    finally:
        (inv_root / ".bf").chmod(0o700)

    src1_path = memory_file("src1")
    assert reader_io.find_by_alias(inv_store, "urn:demo:r1") is not None
    inv_store.delete(src1_path)
    assert reader_io.find_by_alias(inv_store, "urn:demo:r1") is None

    records.ingest(inv_store, "cap2", b'[{"id":"c1","title":"Cap1"},{"id":"c2","title":"Cap2"}]')
    inv_store.delete(f".bf/cache/{index.INDEX_NAME}")
    with pytest.MonkeyPatch.context() as mp_cap:
        mp_cap.setattr(models, "MAX_TOTAL_FILES", 1)
        mp_cap.setattr(verify, "MAX_TOTAL_FILES", 1)
        with pytest.raises(models.Error, match="total scan limit"):
            verify.validate(inv_store)
        with pytest.raises(models.Error, match="total scan limit"):
            query.query(inv_store, kind="memory")
        with pytest.raises(models.Error, match="total scan limit"):
            status.status_summary(inv_store)

    bad_act = inv_root / "actions" / "2026-11-20_symlink"
    bad_act.mkdir(parents=True, exist_ok=True)
    (bad_act / "index.md").symlink_to(inv_root / "concepts" / "welcome.md")
    act_skips: list[str] = []
    markdown.authored_notes(inv_store, skipped=act_skips)
    assert any("index.md" in s and "symlinks" in s for s in act_skips)
    with pytest.raises(models.Error, match="symlinks"):
        markdown.authored_notes(inv_store)
    (bad_act / "index.md").unlink()
    bad_act.rmdir()

    with pytest.MonkeyPatch.context() as mp_af:
        mp_af.setattr(models, "MAX_FILES", 1)
        with pytest.raises(models.Error, match="entry scan limit"):
            markdown.authored_notes(inv_store)
    deep_note_dir = inv_root / "concepts" / "/".join(f"d{i}" for i in range(65))
    deep_note_dir.mkdir(parents=True)
    with pytest.raises(models.Error, match="64-level depth limit"):
        markdown.authored_notes(inv_store)

    ls_items, ls_inc, _ = records.parse_batch(
        b'{"id":"u1","title":"A\xe2\x80\xa8B"}\n{"id":"u2","title":"C\xe2\x80\xa9D"}\n'
    )
    assert ([it["id"] for it in ls_items], ls_inc) == (["u1", "u2"], False)


def test_validate_checks_loops_explicit_run_scripts_and_explicit_schema(tmp_path: Path) -> None:
    root = tmp_path / "loop-val"
    engine.init_brain(root, name="loop-val")
    store = Store(root)
    store.write(
        "bf.yaml",
        (
            f"version: {FORMAT}\nname: loop-val\n"
            "loops:\n"
            "  no-script:\n    when: 1h\n"
            "  bad-explicit-run:\n    run: [python3, routines/missing.py]\n"
            "  missing-schema:\n    run: [echo, '[]']\n    ingest:\n      schema: gmail\n"
            "  optional-schema:\n    run: [echo, '[]']\n    ingest: upsert\n"
        ).encode(),
    )
    rep = verify.validate(store, all_problems=True)
    assert not rep["ok"]
    joined = "\n".join(rep["problems"])
    for expected in (
        "loops.no-script:",
        "loops.bad-explicit-run: script routines/missing.py must be a regular file inside brain",
        "loops.missing-schema: explicit schema schemas/gmail.json not found",
    ):
        assert expected in joined, f"missing {expected!r} in:\n{joined}"
    assert "optional-schema" not in joined


def test_validate_scoped_only_and_text_formatters(tmp_path: Path) -> None:
    root = tmp_path / "fastcheck"
    engine.init_brain(root, name="fastcheck")
    store = Store(root)
    store.write(
        "bf.yaml",
        (
            f"version: {FORMAT}\nname: fastcheck\nbrains:\n  missing-sib: ../no-such-brain\nloops:\n"
            "  missing-script:\n    run: [routines/nope.py]\n"
            "  missing-schema:\n    run: [echo, ok]\n    ingest:\n      schema: missing-s\n"
        ).encode(),
    )
    store.write("memories/feed.jsonl", b"{corrupt\n")
    store.write("memories/unrelated.forgotten", b"\xff\xfe\n")
    store.write("memories/fg.forgotten", b"gone-1\n")
    store.write(
        "concepts/fg-link.md",
        b"---\ntype: guide\nstatus: stable\n---\n# Forgotten Link\n\nSee [Gone](fg:gone-1).\n",
    )
    engine.build(store)
    full_rep = verify.validate(store)
    assert not full_rep["ok"]
    assert full_rep["scope"] == "all"

    # --only notes skips corrupt memories, unrelated corrupt .forgotten, missing loop scripts, and unreferenced brains,
    # while lazily honoring .forgotten for linked sources.
    notes_rep = verify.validate(store, only="notes")
    assert notes_rep["ok"] is True
    assert notes_rep["scope"] == "notes"
    assert notes_rep["counts"]["notes"] == 2
    assert notes_rep["counts"]["memories"] is None
    assert notes_rep["summary"]["warnings"] == 1

    # --only config checks bf.yaml, .env, schemas/, and sibling brains without failing on loop scripts or memories.
    cfg_rep = verify.validate(store, only="config")
    assert cfg_rep["ok"] is True
    assert cfg_rep["scope"] == "config"
    assert cfg_rep["counts"] == {"notes": None, "memories": None}
    assert cfg_rep["summary"]["warnings"] == 1
    assert not verify.validate(store, only="config", strict=True)["ok"]

    # --only loops catches missing loop scripts and explicit ingest.schema while skipping notes and memories.
    loops_rep = verify.validate(store, only="loops")
    assert loops_rep["ok"] is False
    assert loops_rep["scope"] == "loops"
    assert loops_rep["counts"] == {"notes": None, "memories": None}
    assert any("routines/nope.py" in p for p in loops_rep["problems"])
    assert any("schemas/missing-s.json not found" in p for p in loops_rep["problems"])

    # --only memories catches corrupt memories and lazily validates domain schemas/<source>.json.
    store.write(
        "schemas/typed-feed.json",
        b'{"type":"object","required":["type"],"properties":{"type":{"const":"ticket"}}}\n',
    )
    records.ingest(store, "typed-feed", b'[{"id":"t1","title":"OK","type":"ticket"}]\n')
    store.write(
        "memories/typed-feed.jsonl",
        b'{"id":"t1","ref":"typed-feed:t1","source":"typed-feed","kind":"memory","title":"Bad","type":"wrong"}\n',
    )
    mem_rep = verify.validate(store, only="memories")
    assert mem_rep["ok"] is False
    assert mem_rep["scope"] == "memories"
    assert mem_rep["counts"]["notes"] is None
    assert any("memories/feed.jsonl" in p for p in mem_rep["problems"])
    assert any("memories/typed-feed.jsonl" in p for p in mem_rep["problems"])
    assert any("memories/unrelated.forgotten" in p for p in mem_rep["problems"])

    # Invalid bf.yaml preserves scope and nullable counts cleanly.
    bad_root = tmp_path / "badcfg"
    bad_root.mkdir()
    (bad_root / "bf.yaml").write_text("version: 999\nname: bad\n")
    bad_cfg_rep = verify.validate(Store(bad_root), only="config")
    assert bad_cfg_rep["ok"] is False
    assert bad_cfg_rep["scope"] == "config"
    assert bad_cfg_rep["counts"] == {"notes": None, "memories": None}

    with pytest.raises(InputError, match="only must be"):
        verify.validate(store, only="unknown")

    chk_ok_txt = render_text.format_check_text(notes_rep, color=True)
    assert "Check (notes):" in chk_ok_txt
    assert "OK" in chk_ok_txt
    assert "memories=skipped" in chk_ok_txt
    assert "\033[1;32m" in chk_ok_txt
    chk_cfg_txt = render_text.format_check_text(cfg_rep, color=False)
    assert "Check (config):" in chk_cfg_txt
    assert "notes=skipped  memories=skipped" in chk_cfg_txt
    chk_fail_txt = render_text.format_check_text(
        {
            "ok": False,
            "brain": "b",
            "scope": "all",
            "counts": {"notes": 1, "memories": 0},
            "summary": {"errors": 2, "warnings": 0, "by_kind": {"note": 2}},
            "truncated": True,
            "problems": ["p1"],
        },
        color=False,
    )
    assert "FAILED (2 errors, 0 warnings)" in chk_fail_txt
    assert "truncated" in chk_fail_txt

    rev_fresh = render_text.format_review_text(
        {"ok": True, "brain": "b", "total_stale": 0, "total_tasks_open": 0, "stale": []}
    )
    assert "[FRESH]" in rev_fresh
    rev_fail = render_text.format_review_text(
        {"ok": False, "brain": "b", "total_stale": 0, "total_tasks_open": 0, "stale": [], "problems": ["broken.jsonl"]},
        color=True,
    )
    assert "FAILED (1 problems)" in rev_fail
    assert "FRESH" not in rev_fail
    assert "broken.jsonl" in rev_fail
    rev_stale = render_text.format_review_text(
        {
            "ok": True,
            "brain": "b",
            "total_stale": 2,
            "total_tasks_open": 3,
            "stale": [
                {"ref": "concepts/a.md", "title": "A", "reasons": ["due"]},
                {"ref": "projects/p.md", "title": "P", "reasons": ["newer_evidence"], "newer": ["jira:1"]},
            ],
            "truncated": True,
            "unbuilt_notes": ["concepts"],
        },
        color=True,
    )
    assert "STALE (2)" in rev_stale
    assert "newer: jira:1" in rev_stale
    assert "truncated" in rev_stale
    assert "unbuilt notes: concepts" in rev_stale

    q_txt = render_text.format_query_text(
        {
            "engine": "fts5",
            "query": "alpha",
            "items": [{"ref": "concepts/a.md", "title": "Alpha", "anchor": "top", "snippet": "Match alpha here"}],
            "truncated": True,
            "index_stale": True,
            "unbuilt_notes": ["concepts"],
            "excluded_count": 2,
        },
        color=True,
    )
    assert "Query (fts5): 1 result(s) for 'alpha'" in q_txt
    assert "concepts/a.md#top" in q_txt
    assert "Match alpha here" in q_txt
    assert "truncated" in q_txt
    assert "index stale" in q_txt
    assert "unbuilt notes: concepts" in q_txt
    assert "2 excluded source(s)" in q_txt

    all_off = render.format_status_text(
        {
            "brain": "b",
            "ok": False,
            "counts": {"notes": 1, "memories": 0, "sources": 0, "loops": 1},
            "events_seq": 0,
            "index_stale": True,
            "problems": ["bf.yaml: broken"],
            "orphans": {"states": ["bad\nname"], "dirs": [], "logs": []},
            "loops": {"off": {"enabled": False, "status": "idle", "description": "line1\nline2"}},
        }
    )
    assert "LOOP" not in all_off
    assert "(1 disabled loop(s))" in all_off
    assert "bad\\u000aname" in all_off
    assert "bf state prune" in all_off
    assert "index: stale" in all_off
    assert "bf.yaml: broken" in all_off

    crashed_txt = render.format_status_text(
        {
            "brain": "b",
            "ok": False,
            "counts": {"notes": 1, "memories": 0, "sources": 0, "loops": 1},
            "events_seq": 0,
            "attention": [{"name": "d1", "reason": "crashed", "status": "stopped"}],
            "loops": {"d1": {"enabled": True, "status": "stopped", "reasons": ["crashed"], "mode": "daemon"}},
        }
    )
    assert "crashed" in crashed_txt

    bad_build_ln = render.format_watch_line(
        "watch.build", {"ok": False, "notes": 1, "written": 0, "problems": ["bad note", "second"]}, color=False
    )
    assert "bad note" in bad_build_ln
    assert "+1 more" in bad_build_ln
    rem_build_ln = render.format_watch_line(
        "watch.build", {"ok": True, "notes": 1, "written": 0, "removed": 2}, color=False
    )
    assert "2 removed" in rem_build_ln


def test_validation_scale_warning_bool_drift_review_tz_and_anchor_oserror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "hard"
    engine.init_brain(root, name="hard")
    store = Store(root)

    (root / "schemas" / "nested").mkdir()
    rep_dir = verify.validate(store)
    assert not rep_dir["ok"]
    assert any("schemas/nested" in p for p in rep_dir["problems"])
    (root / "schemas" / "nested").rmdir()

    records.ingest(store, "src", b'[{"id":"a","title":"A"},{"id":"b","title":"B"}]')
    monkeypatch.setattr(models, "SCALE_WARN_RECORDS", 1)
    rep_scale = verify.validate(store)
    assert rep_scale["ok"] is True
    assert rep_scale["summary"]["warnings"] == 1
    assert any("consider partitioning" in p for p in rep_scale["problems"])
    assert verify.validate(store, strict=True)["ok"] is False
    st_scale = status.status_summary(store, include_loops=True)
    assert st_scale["scale_warnings"]
    assert "scale warnings:" in render.format_status_text(st_scale)
    monkeypatch.setattr(models, "SCALE_WARN_RECORDS", 20_000)

    store.write(
        "concepts/bools.md",
        b"---\ntype: guide\nstatus: stable\nflag: 1\n---\n# Bools\n",
    )
    engine.build(store)
    raw_mem = store.read(NOTES_FILE).replace(b'"flag":1', b'"flag":true')
    store.write(NOTES_FILE, raw_mem)
    rep_bool = verify.validate(store)
    assert not rep_bool["ok"]
    assert any("out of sync" in p for p in rep_bool["problems"])
    store.delete(f".bf/cache/{index.INDEX_NAME}")
    engine.build(store)

    store.write(
        "concepts/tz.md",
        b'---\ntype: guide\nstatus: stable\nupdated: "2026-11-10T23:30:00-02:00"\nstale_after: 1d\n---\n# TZ\n',
    )
    engine.build(store)
    # 2026-11-10T23:30:00-02:00 == 2026-11-11T01:30:00Z -> +1d == 2026-11-12T01:30:00Z.
    rev_before = review.review(store, now=datetime(2026, 11, 12, 1, 0, tzinfo=UTC))
    assert all(it["ref"] != "concepts/tz.md" for it in rev_before["stale"])
    rev_after = review.review(store, now=datetime(2026, 11, 12, 2, 0, tzinfo=UTC))
    assert any(it["ref"] == "concepts/tz.md" and "due" in it["reasons"] for it in rev_after["stale"])

    store.write("actions/demo/index.md", b"---\ntype: action\nstatus: open\ncreated: 2026-11-12\n---\n# Demo\n")
    store.write("actions/demo/outputs/extra.md", b"# Extra\n")
    store.write(
        "concepts/link-extra.md",
        b"---\ntype: guide\nstatus: stable\n---\n# Link\n\nSee [Extra](../actions/demo/outputs/extra.md#extra).\n",
    )
    engine.build(store)
    real_read = Store.read

    def _boom_read(self: Store, name: str, limit: int = models.MAX_FILE, *, private: bool = False) -> bytes:
        if name == "actions/demo/outputs/extra.md":
            raise PermissionError("denied")
        return real_read(self, name, limit, private=private)

    monkeypatch.setattr(Store, "read", _boom_read)
    rep_perm = verify.validate(store)
    assert not rep_perm["ok"]
    assert any("unreadable file" in p for p in rep_perm["problems"])


def test_authored_note_links_to_tracked_repo_files_validate_while_bf_read_stays_confined(tmp_path: Path) -> None:
    """Notes may link to non-private repo files (README.md, bf.yaml) while bf read and ingest stay note-dir confined."""
    store = make_brain(tmp_path, "repo-brain")
    store.write("README.md", b"# Repo\n\n## Operations {#operations}\n\nDocs.\n")
    store.write("skills/demo/SKILL.md", b"---\nname: demo\n---\n# Demo\n")
    store.write(
        "projects/main.md",
        (
            b"---\ntype: project\nstatus: active\nlinks:\n  - /bf.yaml\n---\n\n# Main\n\n"
            b"See [ops](../README.md#operations) and [skill](../skills/demo/SKILL.md).\n"
        ),
    )
    built = engine.build(store)
    assert built["ok"]
    rep = verify.validate(store)
    assert rep["ok"], rep["problems"]

    store.write("concepts.md", b"# Root Decoy\n")
    for denied in ("README.md", "/bf.yaml", "skills/demo/SKILL.md", "/concepts"):
        with pytest.raises(InputError, match="only note directories"):
            reader.read_target(store, denied)
    with pytest.raises(InputError, match="query parameters"):
        reader.read_target(store, "concepts?rel=x")

    (store.root / "LINK.md").symlink_to(store.root / "README.md")
    store.write(
        "concepts/bad-repo-links.md",
        (
            b"---\ntype: concept\nstatus: draft\n---\n\n# Bad\n\n"
            b"[miss](../MISSING.md) [anc](../README.md#nope) [sym](../LINK.md)\n"
        ),
    )
    engine.build(store)
    bad_rep = verify.validate(store)
    joined = "\n".join(bad_rep["problems"])
    assert not bad_rep["ok"]
    assert "broken link to MISSING.md" in joined
    assert "missing anchor #nope in README.md" in joined
    assert "broken link to LINK.md" in joined


def test_live_screen_sorting_clipping_and_painting() -> None:
    """Default status sort pins failures/attention first; live screen clips ANSI/rows and paints TTY frames."""
    now_dt = datetime(2026, 11, 27, 12, 0, 0, tzinfo=UTC)
    summary = {
        "brain": "ops-brain",
        "ok": False,
        "counts": {"notes": 12, "memories": 340, "sources": 4, "loops": 16},
        "events_seq": 99,
        "attention": [{"name": "fail-high", "reason": "failed"}],
        "loops": {
            "idle-b": {"enabled": True, "status": "idle", "trigger": "manual"},
            "idle-a": {"enabled": True, "status": "idle", "trigger": "manual"},
            "stop-1": {"enabled": True, "status": "stopped", "trigger": "daemon"},
            "pause-1": {
                "enabled": True,
                "status": "paused",
                "paused": True,
                "paused_until": "2026-11-27T13:00:00Z",
                "trigger": "every 1h",
            },
            "ok-old": {
                "enabled": True,
                "status": "ok",
                "last_end": "2026-11-27T09:00:00Z",
                "trigger": "every 1h",
            },
            "ok-new": {
                "enabled": True,
                "status": "ok",
                "last_end": "2026-11-27T11:55:00Z",
                "trigger": "every 15m",
            },
            "run-old": {
                "enabled": True,
                "status": "running",
                "last_start": "2026-11-27T11:30:00Z",
                "trigger": "daemon",
            },
            "run-new": {
                "enabled": True,
                "status": "running",
                "last_start": "2026-11-27T11:59:00Z",
                "trigger": "every 5m",
            },
            "over-1": {"enabled": True, "status": "ok", "reasons": ["overdue"], "trigger": "every 1h"},
            "deg-1": {"enabled": True, "status": "ok", "reasons": ["degraded"], "trigger": "every 1h"},
            "lag-low": {
                "enabled": True,
                "status": "ok",
                "events_missed": 2,
                "reasons": ["events_missed"],
                "trigger": "on a",
            },
            "lag-high": {
                "enabled": True,
                "status": "ok",
                "events_missed": 10,
                "reasons": ["events_missed"],
                "trigger": "on b",
            },
            "crash-1": {"enabled": True, "status": "stopped", "reasons": ["crashed"], "trigger": "daemon"},
            "fail-old": {
                "enabled": True,
                "status": "failed",
                "consecutive_failures": 2,
                "last_end": "2026-11-27T10:00:00Z",
                "error": "old timeout",
                "trigger": "every 5m",
            },
            "fail-new": {
                "enabled": True,
                "status": "failed",
                "consecutive_failures": 2,
                "last_end": "2026-11-27T11:05:00Z",
                "error": "new auth error",
                "trigger": "every 5m",
            },
            "fail-high": {
                "enabled": True,
                "status": "failed",
                "consecutive_failures": 5,
                "last_end": "2026-11-27T11:00:00Z",
                "error": "repeated failure",
                "trigger": "every 5m",
            },
        },
    }
    rendered = render.format_status_text(summary, color=False, now=now_dt)
    expected_order = [
        "fail-high",
        "fail-new",
        "fail-old",
        "crash-1",
        "lag-high",
        "lag-low",
        "deg-1",
        "over-1",
        "run-new",
        "run-old",
        "ok-new",
        "ok-old",
        "pause-1",
        "stop-1",
        "idle-a",
        "idle-b",
    ]
    positions = [rendered.index(f"  {name} ") for name in expected_order]
    assert positions == sorted(positions), rendered
    assert render._neg_epoch("") == 0.0  # noqa: SLF001
    assert render._neg_epoch("not-a-date") == 0.0  # noqa: SLF001

    assert render._clip_ansi("abcdef", 3) == "abcdef"  # noqa: SLF001
    assert render._clip_ansi("short", 10) == "short"  # noqa: SLF001
    assert render._clip_ansi("abcdefghij", 6) == "abcde…"  # noqa: SLF001
    clipped_mid = render._clip_ansi("  \033[31;1mfailed\033[0m  detail", 7)  # noqa: SLF001
    assert clipped_mid.endswith("…\033[0m")
    assert len(render_text.ANSI_SGR_RE.sub("", clipped_mid)) == 7
    clipped_post = render._clip_ansi("  \033[31;1mfailed\033[0m  long detail here", 15)  # noqa: SLF001
    assert clipped_post.endswith("…\033[0m")
    assert len(render_text.ANSI_SGR_RE.sub("", clipped_post)) == 15

    recent_6 = [f"12:00:0{i}  ok  loop-{i}" for i in range(6)]
    full_screen = render.format_live_screen(
        summary,
        recent=recent_6,
        footer="Watching ops-brain (4w) · Ctrl+C to stop",
        color=True,
        now=now_dt,
    )
    assert "RECENT" in full_screen
    assert "loop-0" not in full_screen
    assert "loop-5" in full_screen
    assert "\033[90m" in full_screen
    assert "Watching ops-brain" in full_screen

    small_summary = {
        "brain": "mini",
        "ok": True,
        "counts": {"notes": 1, "memories": 0, "sources": 0, "loops": 1},
        "events_seq": 0,
        "loops": {"a": {"enabled": True, "status": "ok", "trigger": "manual"}},
    }
    # Body (5) + footer (2) + RECENT header (2) = 9 -> rows=10 leaves 1 recent line, rows=8 drops RECENT.
    trimmed_recent = render.format_live_screen(
        small_summary, recent=recent_6, footer="foot", color=False, now=now_dt, rows=10
    )
    assert "RECENT" in trimmed_recent
    assert "loop-5" in trimmed_recent
    assert "loop-4" not in trimmed_recent
    no_recent = render.format_live_screen(
        small_summary, recent=recent_6, footer="foot", color=False, now=now_dt, rows=8
    )
    assert "RECENT" not in no_recent
    assert "… (+" not in no_recent

    tight_screen = render.format_live_screen(
        summary,
        recent=recent_6,
        footer="Watching ops-brain · Ctrl+C to stop",
        color=True,
        now=now_dt,
        cols=36,
        rows=10,
    )
    tight_lines = tight_screen.rstrip("\n").splitlines()
    assert len(tight_lines) == 10
    assert "RECENT" not in tight_screen
    assert "more; run bf status" in tight_screen
    assert all(len(render_text.ANSI_SGR_RE.sub("", ln)) <= 36 for ln in tight_lines)

    # 24-row terminal with overflowing loops reserves up to 3 RECENT lines.
    many_summary = {
        **summary,
        "loops": {
            f"loop-{i:02d}": {
                "enabled": True,
                "status": "ok",
                "trigger": "every 5m",
                "last_end": "2026-11-15T11:59:00Z",
            }
            for i in range(30)
        },
    }
    std_screen = render.format_live_screen(
        many_summary,
        recent=recent_6,
        footer="Watching ops-brain · Ctrl+C to stop",
        color=True,
        now=now_dt,
        cols=60,
        rows=24,
    )
    std_lines = std_screen.rstrip("\n").splitlines()
    assert len(std_lines) == 24
    assert "RECENT" in std_screen
    assert "loop-5" in std_screen
    assert "loop-3" in std_screen
    assert "loop-2" not in std_screen.split("RECENT", 1)[1]
    assert "more; run bf status" in std_screen
    assert all(len(render_text.ANSI_SGR_RE.sub("", ln)) <= 60 for ln in std_lines)

    plain_b = render.paint_frame("line1\nline2\n", tty=False)
    assert plain_b == b"line1\nline2\n"
    tty_b = render.paint_frame("line1\nline2\n", tty=True)
    assert tty_b == b"\033[Hline1\033[K\nline2\033[K\033[J"


def test_forgotten_files_default_to_0600_and_loose_mode_warns_strict(tmp_path: Path) -> None:
    root = tmp_path / "perm-brain"
    engine.init_brain(root, name="perm-brain")
    store = Store(root)
    store.write("memories/feed.forgotten", b"item-1\n")
    fg_path = root / "memories" / "feed.forgotten"
    assert (root / "memories").stat().st_mode & 0o777 == 0o700
    assert fg_path.stat().st_mode & 0o777 == 0o600
    engine.build(store)
    assert verify.validate(store, strict=True)["ok"] is True

    fg_path.chmod(0o644)
    loose = verify.validate(store)
    assert loose["ok"] is True
    assert loose["summary"]["warnings"] == 1
    assert any("memories/feed.forgotten" in p and "0600" in p for p in loose["problems"])
    assert verify.validate(store, strict=True)["ok"] is False

    fg_path.chmod(0o600)
    assert verify.validate(store, strict=True)["ok"] is True


def test_review_skips_identity_aliases_opt_out_and_search_excluded_incoming(tmp_path: Path) -> None:
    """`bf review` skips incoming alias matching unless `review_aliases: true`, and skips excluded sources."""
    root = tmp_path / "rev-noise"
    engine.init_brain(root, name="rev-noise")
    store = Store(root)
    store.write(
        "bf.yaml",
        (f"version: {FORMAT}\nname: rev-noise\nsources:\n  telemetry:\n    search: exclude\nloops: {{}}\n").encode(),
    )
    (root / "concepts" / "person-hub.md").write_text(
        "---\n"
        "type: concept\n"
        "status: stable\n"
        "updated: 2026-11-01\n"
        "entity: person:alice\n"
        "aliases: [actor:alice, urn:person:alice]\n"
        "---\n# Alice\n",
        encoding="utf-8",
    )
    (root / "concepts" / "opt-out-hub.md").write_text(
        "---\n"
        "type: concept\n"
        "status: stable\n"
        "updated: 2026-11-01\n"
        "aliases: [repo:acme/app]\n"
        "---\n# Default No-Alias Hub\n",
        encoding="utf-8",
    )
    (root / "projects" / "tracked-repo.md").write_text(
        "---\ntype: project\nstatus: active\nupdated: 2026-11-01\nreview_aliases: true\naliases: [repo:acme/app]\n---\n# Tracked Repo\n",
        encoding="utf-8",
    )
    (root / "projects" / "only-excluded.md").write_text(
        "---\ntype: project\nstatus: active\nupdated: 2026-11-01\nreview_aliases: true\naliases: [repo:acme/noisy]\n---\n# Only Excluded\n",
        encoding="utf-8",
    )
    (root / "projects" / "direct-cite.md").write_text(
        "---\ntype: project\nstatus: active\nupdated: 2026-11-01\nlinks:\n  - telemetry:t1\n---\n# Direct Cite\n",
        encoding="utf-8",
    )
    t_ing = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)
    assert records.ingest(
        store,
        "issues",
        encode(
            [
                {
                    "id": "i1",
                    "title": "Issue 1",
                    "text": "updated",
                    "updated": "2026-11-10T12:00:00Z",
                    "links": ["person:alice", "actor:alice", "urn:person:alice", "repo:acme/app"],
                }
            ]
        ),
        now=t_ing,
    )["ok"]
    assert records.ingest(
        store,
        "telemetry",
        encode(
            [
                {
                    "id": "t1",
                    "title": "Telemetry 1",
                    "text": "noise",
                    "updated": "2026-11-10T12:00:00Z",
                    "links": ["repo:acme/noisy"],
                }
            ]
        ),
        now=t_ing,
    )["ok"]
    assert engine.build(store)["ok"]

    now_rev = datetime(2026, 11, 12, 12, 0, tzinfo=UTC)
    for use_fallback in (False, True):
        if use_fallback:
            (root / ".bf" / "cache" / index.INDEX_NAME).unlink()
        rev = review.review(store, now=now_rev)
        stale_refs = {item["ref"] for item in rev["stale"]}
        assert "concepts/person-hub.md" not in stale_refs
        assert "concepts/opt-out-hub.md" not in stale_refs
        assert "projects/only-excluded.md" not in stale_refs
        assert "projects/tracked-repo.md" in stale_refs
        assert "projects/direct-cite.md" in stale_refs


def test_check_warns_on_unused_schema_and_retired_summary_frontmatter(tmp_path: Path) -> None:
    """`bf check` warns on unused `schemas/*.json` (scope=all) and retired `summary:` without `description:`."""
    root = tmp_path / "check-warns"
    engine.init_brain(root, name="check-warns")
    store = Store(root)
    store.write("schemas/orphan.json", OBJ_SCHEMA)
    store.write("schemas/mapped.json", OBJ_SCHEMA)
    store.write(
        "bf.yaml",
        (
            f"version: {FORMAT}\n"
            "name: check-warns\n"
            "loops:\n"
            "  feed-2026:\n"
            "    run: [echo, '[]']\n"
            "    ingest:\n"
            "      schema: mapped\n"
        ).encode(),
    )
    (root / "concepts" / "legacy.md").write_text(
        "---\ntype: concept\nstatus: stable\nsummary: Legacy summary\n---\n# Legacy\n",
        encoding="utf-8",
    )
    assert engine.build(store)["ok"]

    res_all = verify.validate(store)
    assert res_all["ok"] is True
    assert any("schemas/orphan.json" in p and "unused schema" in p for p in res_all["problems"])
    assert not any("schemas/mapped.json" in p for p in res_all["problems"])
    assert any("concepts/legacy.md" in p and "retired 'summary'" in p for p in res_all["problems"])
    assert verify.validate(store, strict=True)["ok"] is False

    # `--only notes` skips the unused-schema warning while still catching retired `summary:`.
    res_notes = verify.validate(store, only="notes")
    assert not any("schemas/orphan.json" in p for p in res_notes["problems"])
    assert any("concepts/legacy.md" in p and "retired 'summary'" in p for p in res_notes["problems"])

    # Fixing both makes `bf check --strict` clean.
    (root / "schemas" / "orphan.json").unlink()
    (root / "concepts" / "legacy.md").write_text(
        "---\ntype: concept\nstatus: stable\ndescription: Current description\n---\n# Legacy\n",
        encoding="utf-8",
    )
    assert engine.build(store)["ok"]
    assert verify.validate(store, strict=True)["ok"] is True


def test_review_targeted_ref_filtering_o1_index_and_fallback_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`bf review --ref` filters evaluation to named notes, uses O(1) index lookups when fresh, and fails closed."""
    root = tmp_path / "rev-ref"
    engine.init_brain(root, name="rev-ref")
    store = Store(root)
    store.write(
        "bf.yaml",
        f"version: {FORMAT}\nname: rev-ref\nsources:\n  noisy:\n    search: exclude\n".encode(),
    )
    now = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)

    store.write(
        "projects/target-a.md",
        (
            b"---\ntype: project\nstatus: active\nupdated: 2026-11-10\n"
            b"review_aliases: true\n"
            b"aliases: [repo:acme/a]\n"
            b"links:\n  - { to: /concepts/newer.md, rel: depends-on }\n---\n\n# Target A\n\n"
            b"See [ticket](jira:T-1) and [newer](../concepts/newer.md).\n\n"
            b"- [ ] Open task 1\n- [ ] Open task 2\n"
        ),
    )
    store.write(
        "projects/target-b/index.md",
        (
            b"---\ntype: project\nstatus: active\nupdated: 2026-11-10\nstale_after: 5d\n---\n\n"
            b"# Target B\n\n- [ ] Bundle task\n"
        ),
    )
    store.write(
        "projects/untouched-stale.md",
        (
            b"---\ntype: project\nstatus: active\nupdated: 2020-01-01\nstale_after: 1d\n---\n\n"
            b"# Untouched\n\nSee [noisy](noisy:n1).\n\n- [ ] T1\n- [ ] T2\n- [ ] T3\n"
        ),
    )
    store.write(
        "concepts/newer.md",
        b"---\ntype: guide\nstatus: stable\nupdated: 2026-11-14\n---\n\n# Newer\n",
    )
    store.write(
        "concepts/done-note.md",
        b"---\ntype: guide\nstatus: deprecated\nupdated: 2020-01-01\nstale_after: 1d\n---\n\n# Done\n",
    )
    records.ingest(
        store,
        "jira",
        encode([{"id": "T-1", "title": "Ticket", "updated": "2026-11-12T10:00:00Z"}]),
        now=now,
    )
    records.ingest(
        store,
        "github",
        encode([{"id": "pr-1", "title": "PR 1", "updated": "2026-11-13T10:00:00Z", "links": ["urn:repo:acme/a"]}]),
        now=now,
    )
    records.ingest(
        store,
        "noisy",
        encode([{"id": "n1", "title": "Noisy", "updated": "2026-11-15T10:00:00Z"}]),
        now=now,
    )
    assert engine.build(store)["ok"] is True

    # Baseline unfiltered review stays unchanged (no `refs` key, counts all open tasks).
    full_rep = review.review(store, now=now)
    assert "refs" not in full_rep
    assert full_rep["total_tasks_open"] == 6
    assert any(it["ref"] == "projects/untouched-stale.md" for it in full_rep["stale"])

    # Targeted review with fresh SQLite cache skips `_load_note_review_data`, skips JSONL memory scans,
    # and evaluates ONLY the requested notes (normalizing `bf:///...`, extensionless bundles, and deduping).
    note_scans = [0]
    mem_scans = [0]
    evaluated_refs: list[str] = []
    real_load_notes = review._load_note_review_data  # noqa: SLF001
    real_eval_note = review._evaluate_note  # noqa: SLF001
    real_scan_mem = review._scan_one_memory_source  # noqa: SLF001

    def _spy_load_notes(*a: object, **kw: object) -> list[dict[str, Any]]:
        note_scans[0] += 1
        return real_load_notes(*a, **kw)  # ty: ignore[invalid-argument-type]

    def _spy_eval_note(*a: object, **kw: object) -> tuple[int, dict[str, object] | None]:
        entry = a[0]
        assert isinstance(entry, dict)
        evaluated_refs.append(str(entry["ref"]))
        return real_eval_note(*a, **kw)  # ty: ignore[invalid-argument-type]

    def _spy_scan_mem(*a: object, **kw: object) -> int:
        mem_scans[0] += 1
        return real_scan_mem(*a, **kw)  # ty: ignore[invalid-argument-type]

    req_refs = ("/projects/target-a.md", "projects/target-b", "projects/target-a.md")
    with monkeypatch.context() as mp:
        mp.setattr(review, "_load_note_review_data", _spy_load_notes)
        mp.setattr(review, "_evaluate_note", _spy_eval_note)
        mp.setattr(review, "_scan_one_memory_source", _spy_scan_mem)
        idx_rep = review.review(store, now=now, refs=req_refs)

    assert note_scans[0] == 0
    assert mem_scans[0] == 0
    assert evaluated_refs == ["projects/target-a.md", "projects/target-b/index.md"]
    assert idx_rep["ok"] is True
    assert idx_rep["refs"] == ["projects/target-a.md", "projects/target-b/index.md"]
    assert idx_rep["total_stale"] == 2
    assert idx_rep["total_tasks_open"] == 3
    assert "index_stale" not in idx_rep
    idx_by_ref = {it["ref"]: it for it in idx_rep["stale"]}
    assert idx_by_ref["projects/target-a.md"] == {
        "ref": "projects/target-a.md",
        "title": "Target A",
        "reasons": ["newer_evidence"],
        "newer": ["concepts/newer.md", "github:pr-1", "jira:T-1"],
    }
    assert idx_by_ref["projects/target-b/index.md"] == {
        "ref": "projects/target-b/index.md",
        "title": "Target B",
        "reasons": ["due"],
    }
    assert "Review (2 refs): rev-ref" in render_text.format_review_text(idx_rep, color=False)

    # Terminal status note returns clean empty review.
    term_rep = review.review(store, now=now, refs=("concepts/done-note.md",))
    assert (term_rep["ok"], term_rep["total_stale"], term_rep["total_tasks_open"], term_rep["stale"]) == (
        True,
        0,
        0,
        [],
    )

    # Missing compiled note fails closed under fresh index AND under JSONL fallback.
    with pytest.raises(Error, match="not found in compiled notes"):
        review.review(store, now=now, refs=("projects/missing.md",))

    store.delete(f".bf/cache/{index.INDEX_NAME}")
    evaluated_fallback: list[str] = []

    def _spy_eval_fb(*a: object, **kw: object) -> tuple[int, dict[str, object] | None]:
        entry = a[0]
        assert isinstance(entry, dict)
        evaluated_fallback.append(str(entry["ref"]))
        return real_eval_note(*a, **kw)  # ty: ignore[invalid-argument-type]

    with monkeypatch.context() as mp:
        mp.setattr(review, "_evaluate_note", _spy_eval_fb)
        fb_rep = review.review(store, now=now, refs=req_refs)
    assert evaluated_fallback == ["projects/target-a.md", "projects/target-b/index.md"]
    assert fb_rep["index_stale"] is True
    assert fb_rep["refs"] == idx_rep["refs"]
    assert fb_rep["stale"] == idx_rep["stale"]
    assert fb_rep["total_tasks_open"] == idx_rep["total_tasks_open"]

    with pytest.raises(Error, match="not found in compiled notes"):
        review.review(store, now=now, refs=("projects/missing.md",))

    # Invalid / non-note / fragment refs fail closed with InputError.
    for bad_ref in (
        "",
        "   ",
        "#frag",
        "projects/target-a.md#top",
        "README.md",
        "jira:T-1",
        "other/projects/a.md",
        "https://example.test/page",
    ):
        with pytest.raises(InputError):
            review.review(store, now=now, refs=(bad_ref,))


def test_check_warns_when_hub_note_with_entity_and_non_identity_aliases_omits_review_aliases(tmp_path: Path) -> None:
    """With `review_aliases` opt-in by default, hub notes with `entity:` + `aliases:` pass `bf check --strict` cleanly."""
    root = tmp_path / "hub-warn"
    engine.init_brain(root, name="hub-warn")
    store = Store(root)

    (root / "concepts" / "family.md").write_text(
        "---\ntype: concept\nstatus: stable\nupdated: 2026-12-05\n"
        "entity: person:alice\naliases:\n  - email:alice@example.test\n---\n# Alice\n",
        encoding="utf-8",
    )
    engine.build(store)
    rep = verify.validate(store, only="notes", strict=True)
    assert rep["ok"] is True
    assert rep["summary"]["warnings"] == 0


def test_check_audits_action_inputs_outputs_0700_and_symlinks(tmp_path: Path) -> None:
    """`bf check` audits existing `actions/*/{inputs,outputs}` for non-symlink regular dirs and `0700` perms."""
    root = tmp_path / "action-perms"
    engine.init_brain(root, name="action-perms")
    store = Store(root)

    # 1. Missing `actions/` directory and action bundle without inputs/outputs stay clean under `--strict`.
    (root / "actions").rmdir()
    assert verify.validate(store, only="config", strict=True)["ok"] is True
    (root / "actions").mkdir()
    store.write(
        "actions/audit/index.md",
        b"---\ntype: action\nstatus: open\ncreated: 2026-12-05\n---\n# Audit\n",
    )
    engine.build(store)
    assert verify.validate(store, strict=True)["ok"] is True

    # 2. Valid owner-only 0700 inputs/ and outputs/ directories stay clean under `--strict`.
    in_dir = root / "actions" / "audit" / "inputs"
    out_dir = root / "actions" / "audit" / "outputs"
    in_dir.mkdir(mode=0o700)
    out_dir.mkdir(mode=0o700)
    in_dir.chmod(0o700)
    out_dir.chmod(0o700)
    assert verify.validate(store, strict=True)["ok"] is True
    assert verify.validate(store, only="config", strict=True)["ok"] is True

    # 3. Loose mode warns (keeps non-strict `ok=True`, fails `--strict`).
    in_dir.chmod(0o755)
    out_dir.chmod(0o750)
    rep_loose = verify.validate(store, only="config")
    assert rep_loose["ok"] is True
    probs_loose = "\n".join(rep_loose["problems"])
    assert (
        "actions/audit/inputs: warning: permissions should be 0700 (run chmod 700 actions/audit/inputs)" in probs_loose
    )
    assert (
        "actions/audit/outputs: warning: permissions should be 0700 (run chmod 700 actions/audit/outputs)"
        in probs_loose
    )
    assert verify.validate(store, only="config", strict=True)["ok"] is False
    assert verify.validate(store, strict=True)["ok"] is False
    in_dir.chmod(0o700)
    out_dir.chmod(0o700)
    assert verify.validate(store, strict=True)["ok"] is True

    # 4. Symlinked inputs/ or regular-file outputs/ fails closed with errors even without `--strict`.
    ext_dir = tmp_path / "outside-io"
    ext_dir.mkdir(mode=0o700)
    in_dir.rmdir()
    in_dir.symlink_to(ext_dir)
    out_dir.rmdir()
    out_dir.write_text("not a directory\n")
    rep_bad = verify.validate(store, only="config")
    assert rep_bad["ok"] is False
    probs_bad = "\n".join(rep_bad["problems"])
    assert "actions/audit/inputs: symlinks are not allowed" in probs_bad
    assert "actions/audit/outputs: state directory must be a real directory without symlinks" in probs_bad
    in_dir.unlink()
    out_dir.unlink()

    # 5. Symlinked `actions/<slug>` dir fails closed under `--only config` without following into external directories.
    ext_slug = tmp_path / "ext-slug"
    (ext_slug / "inputs").mkdir(parents=True)
    (ext_slug / "inputs").chmod(0o755)
    (root / "actions" / "linked-act").symlink_to(ext_slug)
    rep_cfg = verify.validate(store, only="config", strict=True)
    assert rep_cfg["ok"] is False
    assert any("actions/linked-act: symlinks are not followed" in p for p in rep_cfg["problems"])
    assert not any("inputs" in p for p in rep_cfg["problems"])


def test_review_skips_local_uri_identity_alias_and_unreferenced_excluded_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    st = make_brain(tmp_path, "rev-opt", yaml_extra="sources:\n  noisy:\n    search: exclude\n")
    st.write(
        "concepts/alice.md",
        b"---\ntype: concept\nstatus: stable\ncreated: 2026-11-01\nupdated: 2026-11-01\nentity: person:alice\ndescription: Alice profile.\n---\n# Alice\n",
    )
    engine.build(st)
    records.ingest(
        st, "mail", b'[{"id":"m1","title":"Mail","updated":"2026-11-10T00:00:00Z","links":["person:alice"]}]'
    )
    records.ingest(
        st, "noisy", b'[{"id":"n1","title":"Noisy","updated":"2026-11-10T00:00:00Z","links":["concepts/alice.md"]}]'
    )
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


def test_check_optional_inline_citations_via_config_and_cli(tmp_path: Path, run_cli: CliRunner) -> None:
    """Optional `check.citations` / `--citations` flags unresolved inline refs (including deleted & cross-brain) without false positives."""
    store = make_brain(tmp_path, "cite-check")
    sib_store = make_brain(tmp_path, "other")
    for src, payload in (
        (
            "google-drive",
            [
                {"id": "1abc_", "title": "Invoice PDF", "aliases": ["drive:1abc_"]},
                {"id": "2def", "title": "Urn PDF", "aliases": ["urn:drive:2def"]},
            ],
        ),
        ("google-mail", [{"id": "m1", "title": "Receipt", "aliases": ["mail:m1"]}]),
        ("google-tasks", [{"id": "t1~sub", "title": "Task", "aliases": ["task:t1~sub"]}]),
        ("jira", [{"id": "WEB-1", "title": "Ticket"}]),
        ("wiki", [{"id": "Python_(language)", "title": "Python"}]),
        ("web", [{"id": "https://example.com/a?x=1", "title": "Bookmark"}]),
    ):
        records.ingest(store, src, json.dumps(payload).encode())
    store.write(
        "concepts/hub.md",
        b"---\ntype: concept\nstatus: stable\nentity: proj:alpha\nreview_aliases: false\naliases:\n  - person:alice\n---\n# Hub\n",
    )
    store.write(
        "concepts/notes.md",
        (
            "---\ntype: concept\nstatus: stable\n---\n\n# Notes\n\n## Valid {#valid}\n\n"
            "Resolved inline: `drive:1abc_`, «drive:1abc_», drive:2def…, `urn:drive:2def`, "
            "(mail:m1, task:t1~sub), `jira:WEB-1`, `urn:jira:WEB-1`, `proj:alpha`, "
            "`wiki:Python_(language)`, (wiki:Python_(language)), `web:https://example.com/a?x=1`.\n"
            "Canonical link: [mail:m1](google-mail:m1).\n"
            "Ignored: `drive:<id>`, `mise run drive:index`, `bf read mail:example`, `other:nope`, `person:ghost`, "
            "https://example.com/mail:999, https://example.com/?q=drive:999, https://example.com/a,drive:999, "
            "https://example.com/a(drive:777), HTTPS://example.com/a+drive:888, "
            'mailto:drive:999@example.com. {: tag="mail:tail-ignored"}\n\n'
            "```text\ndrive:in-fence-ignored\nmail:in-fence-ignored\n```\n\n    drive:indented-code-ignored\n\n"
            "## Broken {#broken}\n\n"
            "Missing refs: «drive:ghost», `urn:drive:ghost`, `mail:missing`, `task:gone`, [mail:wrong](google-mail:m1)[^fn1].\n\n"
            "[^fn1]: Footnote cites `jira:WEB-999`.\n"
        ).encode(),
    )
    assert engine.build(store)["ok"] is True
    base = verify.validate(store, strict=True)
    assert base["ok"] is True
    assert "citation" not in base["summary"]["by_kind"]

    store.write("bf.yaml", f"version: {FORMAT}\nname: cite-check\ncheck:\n  citations: [drive, mail, task]\n".encode())
    for only_scope in ("", "notes"):
        rep = verify.validate(store, only=only_scope)
        assert rep["ok"] is True
        assert rep["summary"]["by_kind"].get("citation") == 5
        joined = "\n".join(rep["problems"])
        for exp in ("drive:ghost", "urn:drive:ghost", "mail:missing", "task:gone", "mail:wrong"):
            assert f"concepts/notes.md (#broken): warning: unresolved citation {exp}" in joined
        for ign in (
            "jira:WEB-999",
            "in-fence-ignored",
            "indented-code-ignored",
            "drive:1abc_",
            "drive:2def",
            "drive:index",
            "mail:example",
            "attr-ignored",
            "tail-ignored",
            "drive:999",
            "drive:777",
            "drive:888",
        ):
            assert ign not in joined
        assert verify.validate(store, only=only_scope, strict=True)["ok"] is False

    # Missing/stale SQLite, symlink in memories/, and deleted memory source.
    store.delete(f".bf/cache/{index.INDEX_NAME}")
    assert verify.validate(store, only="notes", strict=True)["summary"]["by_kind"].get("citation") == 5
    ext_mem = tmp_path / "ext.jsonl"
    ext_mem.write_text("{}\n")
    (store.root / "memories" / "bad-link.jsonl").symlink_to(ext_mem)
    try:
        sym_rep = verify.validate(store, only="notes")
        assert sym_rep["ok"] is True
        assert sym_rep["summary"]["by_kind"].get("citation") == 5
    finally:
        (store.root / "memories" / "bad-link.jsonl").unlink()
    assert engine.build(store)["ok"] is True
    orig_tasks = store.read("memories/google-tasks.jsonl")
    (store.root / "memories" / "google-tasks.jsonl").unlink()
    del_rep = verify.validate(store, only="notes")
    assert del_rep["ok"] is True
    assert any("unresolved citation task:t1~sub" in p for p in del_rep["problems"])
    assert verify.validate(store, only="notes", strict=True)["ok"] is False
    store.write("memories/google-tasks.jsonl", orig_tasks, mode=0o600)
    assert engine.build(store)["ok"] is True

    # `citations: true` / CLI `--citations` parity across SQLite and JSONL.
    records.ingest(
        store,
        "noise",
        json.dumps(
            [{"id": "n1", "title": "Noise", "aliases": ["ftp://example.com/a", "foo:bar baz", "bar:"]}]
        ).encode(),
    )
    store.write("bf.yaml", f"version: {FORMAT}\nname: cite-check\n".encode())
    assert engine.build(store)["ok"] is True
    cli_out = run_cli.json(["check", "--citations", "--strict", "--brain", str(store.root)], code=1)
    assert cli_out["summary"]["by_kind"].get("citation") == 6
    assert any(
        "concepts/notes.md (#broken): warning: unresolved citation jira:WEB-999" in p for p in cli_out["problems"]
    )
    assert not any("person:ghost" in p or "other:nope" in p for p in cli_out["problems"])
    notes_sqlite = verify.validate(store, only="notes", check_citations=True)
    store.delete(f".bf/cache/{index.INDEX_NAME}")
    assert verify.validate(store, only="notes", check_citations=True)["problems"] == notes_sqlite["problems"]
    assert engine.build(store)["ok"] is True

    # Removed note entity is not falsely resolved from stale SQLite note aliases.
    store.write("concepts/hub.md", b"---\ntype: concept\nstatus: stable\n---\n# Hub\n")
    assert not any("proj:alpha" in p for p in verify.validate(store, only="notes", check_citations=True)["problems"])
    store.write("bf.yaml", f"version: {FORMAT}\nname: cite-check\ncheck:\n  citations: [proj]\n".encode())
    assert any(
        "unresolved citation proj:alpha" in p for p in verify.validate(store, only="notes", strict=True)["problems"]
    )

    # Broken record links are not double-reported; cross-brain links target sibling notes only.
    store.write(
        "bf.yaml",
        f"version: {FORMAT}\nname: cite-check\nbrains:\n  other: {sib_store.root}\ncheck:\n  citations: [jira]\n".encode(),
    )
    store.write(
        "concepts/notes.md",
        b"---\ntype: concept\nstatus: stable\n---\n# Notes\n\n## L {#l}\n\nSee [jira:WEB-404](jira:WEB-404), [urn:jira:WEB-404](jira:WEB-404), and [Other](../../other/concepts/welcome.md).\n",
    )
    assert engine.build(store)["ok"] is True
    dedup_rep = verify.validate(store)
    assert dedup_rep["summary"]["by_kind"].get("link") == 1
    assert "citation" not in dedup_rep["summary"]["by_kind"]
    store.write(
        "concepts/notes.md",
        b"---\ntype: concept\nstatus: stable\n---\n# Notes\n\nSee [jira:WRONG](jira:WEB-1).\n",
    )
    assert engine.build(store)["ok"] is True
    bad_lbl = verify.validate(store, strict=True)
    assert bad_lbl["ok"] is False
    assert any("unresolved citation jira:WRONG" in p for p in bad_lbl["problems"])

    # Linear-time adversarial citation scan & invalid `check.citations` config.
    t_cite = time.monotonic()
    markdown_syntax.parse_body(
        "concepts/redos.md",
        "drive:" + "a" * 30_000 + "(" + "b" * 5000 + " drive:" + "(a" * 5000,
        collect_citations=True,
    )
    assert time.monotonic() - t_cite < 0.5
    for bad_cfg in (
        "check: {}\n",
        "check:\n  citations: []\n",
        "check:\n  citations: [http]\n",
        "check:\n  citations: [BAD]\n",
    ):
        store.write("bf.yaml", f"version: {FORMAT}\nname: cite-check\n{bad_cfg}".encode())
        assert verify.validate(store, only="config")["ok"] is False


def test_check_optional_leaf_section_size_warnings(
    tmp_path: Path, run_cli: CliRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Optional `check.max_section_{lines,bytes}` / CLI flags warn on oversized leaf sections and exit 2 outside brain."""
    store = make_brain(tmp_path, "sec-size")
    store.delete("concepts/welcome.md")
    small_lines = "\n".join(f"- item {i}" for i in range(4))
    big_lines = "\n".join(f"- line {i} payload" for i in range(14))
    store.write(
        "concepts/sized.md",
        (
            f"---\ntype: concept\nstatus: stable\n---\n\n# Sized\n\n## Parent {{#parent}}\n\n"
            f"### Small A {{#small-a}}\n\n{small_lines}\n\n### Small B {{#small-b}}\n\n{small_lines}\n\n"
            f"### Tall Leaf {{#tall-leaf}}\n\n{big_lines}\n\n### Wide Leaf {{#wide-leaf}}\n\n{'x' * 600}\n"
        ).encode(),
    )
    store.write(
        "concepts/headingless.md", f"---\ntype: concept\nstatus: stable\ntitle: Flat\n---\n\n{big_lines}\n".encode()
    )
    store.write(
        "concepts/unsplit-intro.md",
        f"---\ntype: concept\nstatus: stable\ntitle: Unsplit\n---\n\n{big_lines}\n\n## Big Parent Intro {{#big-parent}}\n\n{big_lines}\n\n### Tiny Child {{#tiny-child}}\n\nOne line.\n".encode(),
    )
    assert engine.build(store)["ok"] is True

    root = str(store.root)
    assert verify.validate(store, strict=True)["ok"] is True
    assert (
        run_cli.json(["check", "--max-section-lines", "10", "--strict", "--brain", root], code=1)["summary"][
            "by_kind"
        ].get("section")
        == 4
    )

    store.write(
        "bf.yaml",
        f"version: {FORMAT}\nname: sec-size\ncheck:\n  max_section_lines: 10\n  max_section_bytes: 512\n".encode(),
    )
    for only_scope in ("", "notes"):
        rep = verify.validate(store, only=only_scope)
        assert rep["ok"] is True
        assert rep["summary"]["by_kind"].get("section") == 5
        probs = "\n".join(rep["problems"])
        for exp in (
            "concepts/sized.md (#tall-leaf)",
            "concepts/sized.md (#wide-leaf)",
            "concepts/headingless.md",
            "concepts/unsplit-intro.md:",
            "concepts/unsplit-intro.md (#big-parent)",
        ):
            assert exp in probs
        assert all(ign not in probs for ign in ("#parent", "#small-a", "#small-b", "#tiny-child"))
        assert verify.validate(store, only=only_scope, strict=True)["ok"] is False
    for skip_scope in ("config", "loops", "memories"):
        assert verify.validate(store, only=skip_scope, strict=True)["ok"] is True

    assert (
        run_cli.json(
            ["check", "--max-section-lines", "50", "--max-section-bytes", "2000", "--strict", "--brain", root]
        )["ok"]
        is True
    )
    for bad_cli in (
        ["check", "--max-section-lines", "0", "--brain", root],
        ["check", "--max-section-bytes", "0", "--brain", root],
        ["check", "--max-section-lines", "100001", "--brain", root],
        ["check", "--max-section-bytes", str(models.MAX_NOTE + 1), "--brain", root],
    ):
        run_cli.fail(bad_cli, code=2)
    with pytest.raises(InputError, match="--max-section-lines"):
        verify.validate(store, max_section_lines=0)

    non_brain = tmp_path / "empty-dir"
    non_brain.mkdir()
    monkeypatch.chdir(non_brain)
    monkeypatch.delenv("BF_BRAIN", raising=False)
    run_cli.fail(["check", "--max-section-lines", "0"], code=2)
    run_cli.fail(["check", "--max-section-bytes", "0"], code=2)


def test_verify_fs_special_files_wal_uid_unreadable_and_nested_action_io(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify audits FIFOs, SQLite WAL sidecars, foreign UIDs, unreadable dirs, top-level .bf/*.lock, and nested actions I/O."""
    store = make_brain(tmp_path, "fs-audit")
    root = store.root
    fifo_p = root / "logs" / "pipe.jsonl"
    os.mkfifo(fifo_p, 0o600)
    wal_p = root / ".bf" / "cache" / "index.sqlite3-wal"
    wal_p.write_bytes(b"")
    wal_p.chmod(0o644)
    top_lock = root / ".bf" / "write.lock"
    top_lock.write_text("")
    top_lock.chmod(0o644)
    locks_d = root / ".bf" / "locks"
    locks_d.mkdir(mode=0o700, exist_ok=True)
    locks_d.chmod(0o000)
    try:
        rep = verify.validate(store, only="config")
        probs = "\n".join(rep["problems"])
        assert rep["ok"] is False
        assert "logs/pipe.jsonl: special files are not allowed in private state" in probs
        assert ".bf/cache/index.sqlite3-wal: warning: permissions should be 0600" in probs
        assert ".bf/write.lock: warning: permissions should be 0600" in probs
        if os.geteuid() != 0:
            assert ".bf/locks: unreadable directory" in probs
    finally:
        locks_d.chmod(0o700)
        top_lock.chmod(0o600)
        fifo_p.unlink()
        wal_p.unlink()

    real_euid = os.geteuid
    with monkeypatch.context() as mp:
        mp.setattr(os, "geteuid", lambda: real_euid() + 1)
        rep_uid = verify.validate(store, only="config")
    assert rep_uid["ok"] is False
    assert any("must be owned by you" in p and "warning:" not in p for p in rep_uid["problems"])

    # Nested actions/<group>/<slug>/inputs, symlinks inside inputs, .bf/state/<loop>/, non-jsonl logs, and unreadable actions.
    nested_io = root / "actions" / "2026" / "audit" / "inputs"
    nested_io.mkdir(parents=True)
    nested_io.chmod(0o700)
    (nested_io / "doc.pdf").write_bytes(b"ok")
    (nested_io / "doc.pdf").chmod(0o644)
    assert verify.validate(store, only="config", strict=True)["ok"] is True

    ext_file = tmp_path / "escape.txt"
    ext_file.write_text("x")
    (nested_io / "bad-link").symlink_to(ext_file)
    loop_sub = root / ".bf" / "state" / "quiet-d"
    loop_sub.mkdir(mode=0o700)
    (loop_sub / "cache.txt").write_text("loose")
    (loop_sub / "cache.txt").chmod(0o644)
    (root / "logs" / "debug.log").write_text("loose")
    (root / "logs" / "debug.log").chmod(0o644)
    try:
        rep_bad = verify.validate(store, only="config", strict=True)
        joined = "\n".join(rep_bad["problems"])
        assert rep_bad["ok"] is False
        assert "actions/2026/audit/inputs/bad-link: symlinks are not allowed in private state" in joined
        assert ".bf/state/quiet-d/cache.txt: warning: permissions should be 0600" in joined
        assert "logs/debug.log: warning: permissions should be 0600" in joined
    finally:
        (nested_io / "bad-link").unlink()
        (loop_sub / "cache.txt").unlink()
        (root / "logs" / "debug.log").unlink()

    audit_dir = root / "actions" / "audit"
    (audit_dir / "inputs").mkdir(parents=True)
    audit_dir.chmod(0o000)
    try:
        assert any(
            "actions/audit: unreadable directory" in p for p in verify.validate(store, only="config")["problems"]
        )
    finally:
        audit_dir.chmod(0o700)
    (root / "actions").chmod(0o000)
    try:
        assert any("actions: unreadable directory" in p for p in verify.validate(store, only="config")["problems"])
    finally:
        (root / "actions").chmod(0o700)

    sym_st = make_brain(tmp_path, "sym-actions")
    (sym_st.root / "actions").rmdir()
    (ext_dir := tmp_path / "ext-actions").mkdir()
    (sym_st.root / "actions").symlink_to(ext_dir)
    rep_sym = verify.validate(sym_st, only="config")
    assert rep_sym["ok"] is False
    assert any("actions: symlinks are not allowed" in p for p in rep_sym["problems"])

    # Nested actions/<bundle>/sub/{inputs,outputs} are audited even inside bundles with index.md,
    # while non-I/O bundle sibling symlinks stay untouched.
    bnd = root / "actions" / "bundled-act"
    (bnd / "sub" / "inputs").mkdir(parents=True)
    (bnd / "sub" / "inputs").chmod(0o755)
    (bnd / "index.md").write_text("---\ntype: action\nstatus: open\ncreated: 2026-12-05\n---\n# Bundled\n")
    (bnd / "sibling-link").symlink_to(ext_file)
    (bnd / "sub" / "inputs" / "io-link").symlink_to(ext_file)
    (bnd / "sub" / "outputs").symlink_to(ext_dir)
    try:
        rep_bnd = verify.validate(store, only="config", strict=True)
        joined_bnd = "\n".join(rep_bnd["problems"])
        assert "actions/bundled-act/sub/inputs: warning: permissions should be 0700" in joined_bnd
        assert "actions/bundled-act/sub/inputs/io-link: symlinks are not allowed in private state" in joined_bnd
        assert "actions/bundled-act/sub/outputs: symlinks are not allowed in private state" in joined_bnd
        assert "actions/bundled-act/sibling-link" not in joined_bnd
    finally:
        (bnd / "sibling-link").unlink()
        (bnd / "sub" / "inputs" / "io-link").unlink()
        (bnd / "sub" / "outputs").unlink()
        (bnd / "sub" / "inputs").chmod(0o700)

    # Depth / entry caps fail closed and use independent counters per audited root (.bf, logs, actions).
    (root / "logs" / "loose.log").write_text("x")
    (root / "logs" / "loose.log").chmod(0o644)
    try:
        with monkeypatch.context() as mp:
            mp.setattr(models, "MAX_FILES", 1)
            rep_cap = verify.validate(store, only="config", strict=True)
        joined_cap = "\n".join(rep_cap["problems"])
        assert rep_cap["ok"] is False
        assert "exceeds the 1-entry scan limit" in joined_cap
        assert "logs/loose.log: warning: permissions should be 0600" in joined_cap
        with monkeypatch.context() as mp:
            mp.setattr(verify_fs, "_MAX_AUDIT_DEPTH", 1)
            rep_dep = verify.validate(store, only="config")
        assert any("exceeds the 1-level depth limit" in p for p in rep_dep["problems"])
    finally:
        (root / "logs" / "loose.log").unlink()

    # Transient DirEntry FileNotFoundError during concurrent renames does not crash bf check.
    class _VanishedEntry:
        name = "vanished"

        def is_symlink(self) -> bool:
            raise FileNotFoundError("gone")

    issues_probe = verify.IssueCollector()
    assert verify_fs._classify_entry(_VanishedEntry(), ".bf/state/vanished", issues_probe) is None  # ty: ignore[invalid-argument-type]  # noqa: SLF001
    assert not issues_probe.errors

    # `bf check --only loops` expands `{{loop}}` in non-standard script paths to catch symlinks.
    lp_st = make_brain(
        tmp_path,
        "loop-sym-tpl",
        yaml_extra="loops:\n  alpha:\n    run: [python3, 'scripts/{{loop}}.py']\n",
    )
    (lp_st.root / "scripts").mkdir()
    (lp_st.root / "scripts" / "alpha.py").symlink_to(ext_file)
    rep_lp = verify.validate(lp_st, only="loops")
    assert rep_lp["ok"] is False
    assert any("symlink" in p for p in rep_lp["problems"])
