"""Tests for native+optional JSON Schemas, JSONL ingestion, disposable FTS5 index, .forgotten, snapshots, and `.bf/state/events.jsonl`."""

from __future__ import annotations

import io
import json
import os
import sqlite3
import stat
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Self, override

import pytest
from tests.conftest import load_jsonl, make_brain, open_ro

from bf import (
    config,
    engine,
    events,
    index,
    index_sync,
    logs,
    loop_exec,
    models,
    proc,
    query,
    reader,
    records,
    schemas,
    state,
    status,
    storage,
    verify,
)
from bf.models import FORMAT, MAX_BATCH, NOTES_FILE, Error, InputError, decode
from bf.storage import Store, private_dir


def test_schemas_native_validator_external_ref_and_optional_domain_schemas(brain: Store) -> None:
    for kind in ("bf", "record"):
        doc = schemas.document(kind)
        assert doc["$schema"].endswith("2020-12/schema")

    assert schemas.BF_SCHEMA["properties"]["version"]["const"] == FORMAT
    assert schemas.get_schema("bf") == schemas.document("bf")
    assert schemas.get_schema("record.schema.json") == schemas.document("record")
    assert set(schemas.export_schemas()) == {"bf", "record"}
    for bad in ("unknown", "evals", "concepts", "usages"):
        with pytest.raises(InputError, match="unknown schema"):
            schemas.get_schema(bad)

    rec_val = schemas.compile_schema(schemas.RECORD_SCHEMA, "record.json")
    compact_note = {
        "kind": "note",
        "ref": "projects/alpha.md",
        "source": "projects",
        "title": "Alpha",
        "entity": "proj:alpha",
        "sources": [{"resource": "jira:PROJ-1"}],
        "headings": [{"id": "top", "title": "Top", "level": 1}],
        "links": [{"to": "jira:PROJ-1", "kind": "record"}],
        "tasks": [{"text": "Do thing", "done": False}],
    }
    assert schemas.validate_core_record(compact_note, "note") == []
    assert schemas.validate_instance(rec_val, compact_note, "note") == []
    assert any(
        "missing required 'id'" in e for e in schemas.validate_core_record({**compact_note, "kind": "memory"}, "mem")
    )
    assert any("must be one of" in e for e in schemas.validate_core_record({**compact_note, "kind": "usage"}, "mem"))

    for bad_dt in ("2026-02-29", "2026-02-31", "2026-04-31", "2026-13-01", "2026-00-10"):
        assert schemas.validate_core_record({**compact_note, "created": bad_dt}, "note")
        assert schemas.validate_core_record({**compact_note, "updated": bad_dt}, "note")
        assert schemas.validate_core_record({**compact_note, "stale_after": bad_dt}, "note")
    for bad_tm in ("2026-02-31T10:00:00Z", "2026-04-31T00:00:00Z", "2026-02-29T10:00:00Z"):
        assert schemas.validate_core_record({**compact_note, "created": bad_tm}, "note")
    for good_dt in ("2026-04-30", "2024-02-29", "2026-04-30T12:00:00Z"):
        assert schemas.validate_core_record({**compact_note, "created": good_dt}, "note") == []
        assert schemas.validate_core_record({**compact_note, "updated": good_dt}, "note") == []
    assert schemas.validate_core_record({**compact_note, "url": "file:///etc/passwd"}, "note")
    assert schemas.validate_core_record({**compact_note, "source": "bad\n"}, "note")

    with pytest.raises(Error, match="must be a JSON object"):
        schemas.compile_schema(["not", "an", "object"], "bad.json")
    with pytest.raises(Error, match="invalid JSON Schema"):
        schemas.compile_schema({"type": "not-a-json-schema-type"}, "bad.json")

    with pytest.raises(Error, match=r"unresolvable external \$ref"):
        schemas.compile_schema({"$ref": "https://example.invalid/missing.json"}, "ext.json")

    assert schemas.load_validator(brain, "schemas/nonexistent.json") is None

    with pytest.raises(Error, match="non-URL"):
        records.ingest(brain, "web", b'[{"id":"WEB-1?v=2","title":"Bad"}]')
    with pytest.raises(Error, match="'//' prefix"):
        records.ingest(brain, "web", b'[{"id":"//foo","title":"Bad"}]')
    assert records.ingest(brain, "web", b'[{"id":"https://example.com/p?a=1","title":"OK"}]')["added"] == 1

    strict = schemas.compile_schema(
        {
            "type": "object",
            "required": ["a", "b"],
            "additionalProperties": False,
            "propertyNames": {"pattern": "^[a-z]+$"},
            "properties": {
                "a": {"const": 1},
                "b": {"enum": ["x", "y"]},
                "c": {"type": "integer", "minimum": 5},
                "d": {"type": "string", "pattern": "^ok$"},
                "e": {"type": "array", "uniqueItems": True},
                "f": {"multipleOf": 3},
            },
        },
        "strict.json",
    )
    errs = schemas.validate_instance(
        strict,
        {"a": 2, "c": 1, "d": "no", "e": [1, 1], "f": 4, "BAD": 1},
        "rec",
    )
    assert len(errs) == 6
    assert errs[-1].endswith("more schema errors")
    assert any("expected type" in e for e in schemas.validate_instance(strict, "not-obj", "rec"))
    assert any("must be one of" in e for e in schemas.validate_instance(strict, {"a": 1, "b": "z"}, "rec"))


def test_parse_batch_supports_array_envelope_single_object_and_jsonl() -> None:
    assert records.parse_batch(b"\xef\xbb\xbf  \n ") == ([], False, 0)
    arr, _, _ = records.parse_batch(b'[{"id": "1", "title": "One"}]')
    single, _, _ = records.parse_batch(b'{"id": "solo", "title": "Solo"}')
    pretty_single, pretty_inc, _ = records.parse_batch(b'{\n  "id": "multi",\n  "title": "Pretty"\n}')
    env_items, incomplete, env_missed = records.parse_batch(
        b'{"records": [{"id": "e1", "title": "Env"}], "incomplete": {"missed": 2}}'
    )
    bool_items, bool_inc, _ = records.parse_batch(b'{"records": [{"id": "e2", "title": "Bool"}], "incomplete": true}')
    _, zero_inc, zero_missed = records.parse_batch(b'{"records": [], "incomplete": {"missed": 0}}')
    jsonl, _, _ = records.parse_batch(b'\n{"id": "1", "title": "One"}\n\n{"id": "2", "title": "Two"}\n')
    assert len(arr) == 1
    assert single[0]["id"] == "solo"
    assert (pretty_single[0]["id"], pretty_inc) == ("multi", False)
    assert (len(env_items), incomplete, env_missed) == (1, True, 2)
    assert (len(bool_items), bool_inc, zero_inc, zero_missed) == (1, True, False, 0)
    assert [r["id"] for r in jsonl] == ["1", "2"]

    for payload, match in (
        (b"x" * (MAX_BATCH + 1), "exceeds"),
        (b"\xff", "not valid UTF-8"),
        (b"[1, 2]", "JSON array of record objects"),
        (b'{"records": "bad"}', "expected a JSON array of record objects"),
        (b'"scalar"\n', "line 1: expected a JSON object"),
        (b'{\n  "id": "1",\n  "id": "2"\n}', "duplicate key"),
        (b'{\n  "id": "1",\n  "score": NaN\n}', "must be finite"),
        (b'{"records": [], "incomplete": null}', "expected a boolean"),
        (b'{"incomplete": null}', "expected a boolean"),
        (b'{"id": "1", "title": "One"}\n{"incomplete": null}\n', "expected a boolean"),
        (b'{"records": [], "incomplete": "yes"}', "expected a boolean"),
        (b'{"records": [], "incomplete": {}}', "expected a boolean"),
        (b'{"records": [], "incomplete": {"reason": "rate"}}', "expected a boolean"),
        (b'{"records": [], "incomplete": {"missed": -1}}', "expected a boolean"),
        (b'{"records": [], "incomplete": {"missed": true}}', "expected a boolean"),
    ):
        with pytest.raises(Error, match=match):
            records.parse_batch(payload)


def test_ingest_optional_schema_explicit_schema_ingested_at_forgotten_snapshot_and_events(brain: Store) -> None:
    brain.write("bf.yaml", f"version: {models.FORMAT}\nname: fixture\nbrains:\n  other: ../other\n".encode())
    t1 = datetime(2026, 11, 15, 9, 0, tzinfo=UTC)
    t2 = datetime(2026, 11, 15, 10, 0, tzinfo=UTC)

    free = records.ingest(brain, "freeform", b'[{"id":"f1","title":"Freeform"}]', now=t1)
    assert (free["ok"], free["added"]) == (True, 1)
    free_rows = load_jsonl(brain, "memories/freeform.jsonl")
    assert free_rows[0]["ingested_at"] == "2026-11-15T09:00:00Z"
    assert "updated" not in free_rows[0]

    with pytest.raises(Error, match="explicitly requested schema not found"):
        records.ingest(brain, "jira-2026", b'[{"id":"J-1","title":"Bug"}]', schema_name="jira", now=t1)

    brain.write(
        "schemas/jira.json",
        json.dumps(
            {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "type": "object",
                "required": ["priority"],
                "properties": {"priority": {"enum": ["P0", "P1", "P2"]}},
            }
        ).encode(),
    )
    with pytest.raises(Error, match="missing required 'priority'"):
        records.ingest(brain, "jira", b'[{"id":"J-1","title":"Bug"}]', now=t1)
    with pytest.raises(Error, match="must be one of"):
        records.ingest(brain, "jira", b'[{"id":"J-1","title":"Bug","priority":"P9"}]', now=t1)
    assert (
        records.ingest(
            brain, "jira-2026", b'[{"id":"J-9","title":"Bug 2026","priority":"P1"}]', schema_name="jira", now=t1
        )["added"]
        == 1
    )

    batch1 = json.dumps(
        [
            {
                "id": "J-1",
                "title": "Fix login",
                "text": "Details",
                "priority": "P1",
                "url": "",
                "updated": "",
                "tags": ["auth"],
                "links": [
                    "/projects/offline.md",
                    "projects/offline.md",
                    "meetings:decision-1",
                    "other/concepts/guide.md",
                    {"to": "/projects/offline.md", "anchor": "decision", "meta": {"rel": "blocks"}},
                    {"to": "meetings:decision-1", "rel": "follows"},
                ],
            }
        ]
    ).encode()

    mem_path = storage.memory_file("jira")
    preview = records.ingest(brain, "jira", batch1, dry_run=True, now=t1)
    assert (preview["ok"], preview["added"], preview["dry_run"], brain.exists(mem_path)) == (True, 1, True, False)

    res1 = records.ingest(brain, "jira", batch1, now=t1)
    assert (res1["ok"], res1["added"], res1["updated"], res1["unchanged"], brain.exists(mem_path)) == (
        True,
        1,
        0,
        0,
        True,
    )
    saved1 = load_jsonl(brain, mem_path)
    assert saved1[0]["ingested_at"] == "2026-11-15T09:00:00Z"
    assert "updated" not in saved1[0]
    assert "url" not in saved1[0]
    assert any(lnk["to"] == "meetings:decision-1" and lnk["meta"] == {"rel": "follows"} for lnk in saved1[0]["links"])
    assert any(lnk["to"] == "other/concepts/guide.md" and lnk["kind"] == "brain" for lnk in saved1[0]["links"])
    assert not index.index_freshness(brain, storage.valid_memory_sources(brain))[1]

    ev1, dup1 = events.append_event(brain, "loop.message", "chat", {"id": "msg-42", "text": "hi"}, dedupe=True, now=t1)
    ev2, dup2 = events.append_event(brain, "loop.message", "chat", {"id": "msg-42", "text": "hi"}, dedupe=True, now=t2)
    assert (dup1, dup2) == (False, True)
    assert ev1 == ev2
    ev_items, latest_seq = events.read_events(brain)
    assert latest_seq == events.latest_event_seq(brain)
    assert sum(1 for e in ev_items if e["data"].get("id") == "msg-42") == 1
    bf_dir = private_dir(brain, ".bf", "state")
    ev_lines = [decode(ln, ".bf/state/events.jsonl") for ln in bf_dir.read("events.jsonl").splitlines() if ln.strip()]
    assert any(isinstance(ln, dict) and ln.get("kind") == "loop.message" for ln in ev_lines)

    res2 = records.ingest(brain, "jira", batch1, now=t2)
    assert (res2["added"], res2["updated"], res2["unchanged"]) == (0, 0, 1)
    assert load_jsonl(brain, mem_path)[0]["ingested_at"] == "2026-11-15T09:00:00Z"

    batch2 = json.dumps([{"id": "J-1", "title": "Fix SSO login", "priority": "P0"}]).encode()
    res3 = records.ingest(brain, "jira", batch2, now=t2)
    assert (res3["added"], res3["updated"], res3["unchanged"]) == (0, 1, 0)
    assert load_jsonl(brain, mem_path)[0]["ingested_at"] == "2026-11-15T10:00:00Z"

    brain.write("memories/jira.forgotten", b"# comment\nJ-1\nJ-2\n")
    res_forg = records.ingest(
        brain,
        "jira",
        json.dumps([{"id": "J-2", "title": "Forgotten item", "priority": "P2"}]).encode(),
        now=t2,
    )
    assert (res_forg["forgotten"], res_forg["removed"], brain.exists(mem_path)) == (1, 1, False)

    ten = json.dumps([{"id": f"item-{i:02d}", "title": f"Item {i}"} for i in range(10)]).encode()
    records.ingest(brain, "catalog", ten, mode="snapshot", now=t1)
    inc_env = json.dumps({"records": [{"id": "item-00", "title": "Item 0"}], "incomplete": {"missed": 1}}).encode()
    inc_res = records.ingest(brain, "catalog", inc_env, mode="snapshot", now=t2)
    assert (inc_res["incomplete"], inc_res["removed"], inc_res["records"]) == (True, 0, 10)

    four = json.dumps([{"id": f"item-{i:02d}", "title": f"Item {i}"} for i in range(4)]).encode()
    with pytest.raises(Error, match="snapshot would remove 6 of 10 records"):
        records.ingest(brain, "catalog", four, mode="snapshot", now=t2)

    allowed = records.ingest(brain, "catalog", four, mode="snapshot", allow_removal=True, now=t2)
    assert (allowed["records"], allowed["removed"]) == (4, 6)

    with pytest.raises(Error, match="snapshot would remove 4 of 4 records"):
        records.ingest(brain, "catalog", b"[]", mode="snapshot", now=t2)
    emptied = records.ingest(brain, "catalog", b"[]", mode="snapshot", allow_removal=True, now=t2)
    assert (emptied["records"], emptied["removed"], brain.exists("memories/catalog.jsonl")) == (0, 4, False)


@pytest.mark.parametrize(
    ("source", "mode", "match"),
    [
        ("BadUpper", "upsert", "lowercase"),
        ("notes", "upsert", "reserved"),
        ("concepts", "upsert", "reserved"),
        ("memories", "upsert", "reserved"),
        ("valid", "badmode", "upsert or snapshot"),
    ],
)
def test_ingest_rejects_invalid_arguments(brain: Store, source: str, mode: str, match: str) -> None:
    with pytest.raises(InputError, match=match):
        records.ingest(brain, source, b"[]", mode=mode)  # ty: ignore[invalid-argument-type]


@pytest.mark.parametrize(
    ("payload", "match"),
    [
        (b'[{"id":"1","title":"t","stale_after":"0s"}]', "stale_after"),
        (b'[{"id":"1","title":"t","stale_after":"999y"}]', "stale_after"),
        (b'[{"title":"no id"}]', "missing required string 'id'"),
        (b'[{"id":"1"}]', "missing required string 'title'"),
        (b'[{"id":"bad id","title":"t"}]', "no whitespace"),
        (b'[{"id":"bad#id","title":"t"}]', "#"),
        (b'[{"id":"1","title":"t","source":"other"}]', "source must match"),
        (b'[{"id":"1","title":"t","ref":"valid:2"}]', "ref must match"),
        (b'[{"id":"1","title":"t","kind":"concept"}]', "kind must equal 'memory'"),
        (b'[{"id":"1","title":"t","text":123}]', "text must be a string"),
        (b'[{"id":"1","title":"t","url":123}]', "url must be a string"),
        (b'[{"id":"1","title":"t","url":"file:///etc/passwd"}]', "https://"),
        (b'[{"id":"1","title":"t","created":123}]', "created must be an ISO"),
        (b'[{"id":"1","title":"t","updated":123}]', "updated must be an ISO"),
        (b'[{"id":"1","title":"t","links":"bad"}]', "links must be a list"),
        (b'[{"id":"1","title":"t","links":[""]}]', "nonempty link targets"),
        (b'[{"id":"1","title":"t","links":[123]}]', "target strings or link objects"),
        (b'[{"id":"1","title":"t","links":[{"to":"concepts/a.md","meta":[]}]}]', "meta must map"),
        (b'[{"id":"1","title":"t","links":[{"to":"concepts/a.md#one","anchor":"two"}]}]', "conflicting #anchor"),
        (b'[{"id":"1","title":"t","links":[{"to":"concepts/a.md","section":123}]}]', "section must be"),
        (b'[{"id":"1","title":"t","links":["not-a-link"]}]', "links must use"),
        (b'[{"id":"1","title":"t","links":["concepts:welcome"]}]', "invalid record reference"),
        (b'[{"id":"1","title":"t","links":["meetings:decision-1#frag"]}]', "do not support #anchor fragments"),
        (b'[{"id":"1","title":"t","links":["bf:///meetings:decision-1#frag"]}]', "bf:// URIs are not supported"),
        (
            b'[{"id":"1","title":"t","links":["other/meetings:decision-1#frag"]}]',
            "links must use",
        ),
        (
            b'[{"id":"1","title":"t","links":["jira:https://example.com/issue/1#frag"]}]',
            "do not support #anchor fragments",
        ),
        (
            b'[{"id":"1","title":"t","links":[{"to":"jira:PROJ-1","anchor":"frag"}]}]',
            "do not support #anchor fragments",
        ),
        (b'[{"id":"1","title":"t","links":["bad_src:1"]}]', "links must use"),
        (b'[{"id":"1","title":"t","links":["bad+src:1"]}]', "invalid record reference"),
        (b'[{"id":"1","title":"t","links":["meetings:"]}]', "invalid record reference"),
        (b'[{"id":"1","title":"t","links":["javascript:alert(1)"]}]', "unsupported link scheme"),
        (b'[{"id":"1","title":"t","links":[{"to":"concepts/a.md","anchor":123}]}]', "anchor must be a string"),
        (
            b'[{"id":"1","title":"t","links":[{"to":"projects/offline.md","meta":{"k":1}}]}]',
            "meta must map strings to strings",
        ),
        (b'[{"id":"1","title":"a"},{"id":"1","title":"b"}]', "duplicate record id"),
        (
            b'[{"id":"1","title":"a","links":["/docs/index.md"]}]',
            r"note directory \(concepts, projects, actions\) without dotfiles",
        ),
        (
            b'[{"id":"1","title":"a","links":["/concepts"]}]',
            r"note directory \(concepts, projects, actions\) without dotfiles",
        ),
        (b'[{"id":"1","title":"a","links":["bf://sib/Logs/events.jsonl"]}]', "bf:// URIs are not supported"),
        (b'[{"id":"1","title":"a","links":["bf://sib/Memories/mail.jsonl"]}]', "bf:// URIs are not supported"),
        (
            b'[{"id":"1","title":"a","links":[{"to":"/projects/offline.md","rel":"cites","meta":{"rel":"owner"}}]}]',
            "conflicting",
        ),
        (
            b'[{"id":"1","title":"a","links":[{"to":"/projects/offline.md","kind":"url"}]}]',
            "does not match target",
        ),
    ],
)
def test_ingest_rejects_invalid_records(brain: Store, payload: bytes, match: str) -> None:
    with pytest.raises(Error, match=match):
        records.ingest(brain, "valid", payload)


def test_record_links_dedupe_events_jsonl_compaction_and_cursor_healing(
    brain: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    ing = records.ingest(
        brain,
        "mail",
        b'[{"id":"m1","title":"Msg","entity":"msg:1",'
        b'"links":["https://example.com/u/a",{"to":"https://example.com/u/a","meta":{"rel":"sender"}},'
        b'{"to":"concepts/welcome.md","anchor":"top"}]}]',
    )
    assert ing["records"] == 1
    stored_mail = load_jsonl(brain, "memories/mail.jsonl")[0]
    links = stored_mail["links"]
    assert isinstance(links, list)
    assert len(links) == 2
    assert links[0] == {
        "to": "https://example.com/u/a",
        "kind": "url",
        "anchor": "",
        "meta": {"rel": "sender"},
        "section": "",
    }
    assert links[1]["anchor"] == "top"
    reing = records.ingest(brain, "mail", json.dumps([stored_mail]).encode())
    assert reing["unchanged"] == 1

    events.append_event(brain, "test.ok", "t", {"id": "e0"})
    before_seq = events.latest_event_seq(brain)
    bf_dir = private_dir(brain, ".bf", "state")
    before_bytes = bf_dir.read("events.jsonl")
    with pytest.raises(Error, match="exceeds"):
        events.append_event(brain, "test.huge", "t", {"id": "e1", "blob": "x" * ((1 << 20) + 64)})
    assert events.latest_event_seq(brain) == before_seq
    assert bf_dir.read("events.jsonl") == before_bytes

    healed, latest = events.read_events(brain, after_seq=999_999)
    assert len(healed) >= 1
    assert latest == before_seq

    events.append_event(brain, "test.pad", "t", {"id": "pad", "blob": "y" * 70_000})
    assert events.latest_event_seq(brain) == before_seq + 1
    events.append_event(brain, "test.tail", "t", {"id": "tail"})
    assert events.latest_event_seq(brain) == before_seq + 2

    monkeypatch.setattr(events, "MAX_EVENTS", 5)
    seed_lines = b"".join(
        (
            json.dumps(
                {"seq": s, "id": f"e-{s}", "time": "2026-11-15T00:00:00Z", "kind": "k", "source": "s", "data": {}}
            )
            + "\n"
        ).encode()
        for s in range(190, 200)
    )
    bf_dir.write("events.jsonl", seed_lines, mode=0o600, durable=False)
    ev200, _ = events.append_event(brain, "test.compact", "t", {"id": "c200"})
    assert ev200["seq"] == 200
    compacted, comp_latest = events.read_events(brain)
    assert (comp_latest, len(compacted)) == (200, 5)

    monkeypatch.setattr(events, "MAX_EVENTS", 1000)
    monkeypatch.setattr(events, "COMPACT_BYTES", 600)
    for idx in range(5):
        events.append_event(brain, "test.bytes", "t", {"id": f"b{idx}", "pad": "z" * 90})
    assert len(bf_dir.read("events.jsonl")) <= 300
    events.append_event(brain, "test.bytes", "t", {"id": "b5", "pad": "z" * 90})
    assert 300 < len(bf_dir.read("events.jsonl")) < 600

    bf_dir.write("events.jsonl", b"", mode=0o600, durable=False)
    assert events.latest_event_seq(brain) == 0
    bf_dir.write("events.jsonl", b"\n\n", mode=0o600, durable=False)
    assert events.latest_event_seq(brain) == 0
    bf_dir.delete("events.jsonl")
    assert events.read_events(brain) == ([], 0)
    first_dedup, d_first = events.append_event(brain, "test.dedup", "t", {"id": "d1"}, dedupe=True)
    second_dedup, d_second = events.append_event(brain, "test.dedup", "t", {"id": "d1"}, dedupe=True)
    assert (d_first, d_second) == (False, True)
    assert second_dedup["id"] == first_dedup["id"]

    sec_ev, _ = events.append_event(
        brain, "test.sec", "t", {"id": "s-1", "OPENAI_API_KEY": "sk-secretvalue1234", "msg": "Bearer tok99999999"}
    )
    assert sec_ev["data"]["OPENAI_API_KEY"] == "[REDACTED]"
    assert "tok99999999" not in sec_ev["data"]["msg"]
    assert b"sk-secretvalue1234" not in bf_dir.read("events.jsonl")
    with pytest.raises(Error, match="event kind"):
        events.append_event(brain, "BAD KIND", "t", {})
    with pytest.raises(Error, match="event source"):
        events.append_event(brain, "ok.ev", "BAD_SRC", {})

    (bf_dir.root / "events.jsonl").unlink()
    (bf_dir.root / "events.jsonl").symlink_to(brain.root / "bf.yaml")
    with pytest.raises(Error, match="symlinks are not followed"):
        events.append_event(brain, "test.sym", "t", {"id": "s1"})
    (bf_dir.root / "events.jsonl").unlink()
    os.mkfifo(bf_dir.root / "events.jsonl", 0o600)
    with pytest.raises(Error, match="expected a regular file"):
        events.latest_event_seq(brain)
    with pytest.raises(Error, match="expected a regular file"):
        events.append_event(brain, "test.fifo", "t", {"id": "f1"})
    (bf_dir.root / "events.jsonl").unlink()


def test_ingest_atomic_jsonl_write_url_records_and_stderr_logger_edges(brain: Store) -> None:
    payload = json.dumps(
        [
            {
                "id": "u-1",
                "title": "URL links",
                "links": [
                    "jira:https://example.com/issue/1",
                    "https://example.com/page#frag",
                    {"to": "https://example.com/other", "anchor": "sec"},
                    "/concepts/welcome.md#top",
                ],
            }
        ]
    ).encode()
    res = records.ingest(brain, "ext", payload)
    assert res["added"] == 1
    links = load_jsonl(brain, "memories/ext.jsonl")[0]["links"]
    assert {lnk["to"]: lnk["kind"] for lnk in links} == {
        "jira:https://example.com/issue/1": "record",
        "https://example.com/page#frag": "url",
        "https://example.com/other#sec": "url",
        "concepts/welcome.md": "note",
    }

    cb = state.make_stderr_logger(brain, "demo", "run-1", secrets=("exact_forwarded_secret_42",))
    dash = b"-" * 5
    pem_hdr = b"".join((dash, b"BEGIN ", b"PRIVATE KEY", dash))
    pem_ftr = b"".join((dash, b"END ", b"PRIVATE KEY", dash))
    pem_rsa_hdr = b"".join((dash, b"BEGIN ", b"RSA PRIVATE KEY", dash))
    pem_rsa_ftr = b"".join((dash, b"END ", b"RSA PRIVATE KEY", dash))
    stderr_stream = b"".join(
        (
            b"   \n",
            b"{not-json\n",
            b"[1,2]\n",
            b'{"message":"safe exact_forwarded_secret_42","time_iso":"2026-11-20T00:00:00Z","loop":"spoof","run":"spoof"}\n',
            pem_hdr + b"SECRET1" + pem_ftr + b"\n",
            pem_rsa_hdr + b"\n",
            b"LINE2_SECRET\n",
            pem_rsa_ftr + b" " + pem_hdr + b"\n",
            b"CHAINED_SECRET\n",
            pem_ftr + b"\n",
            pem_hdr + b"\n",
            b"X" * 17000 + b"\n",
            b"after pem ok\n",
        )
    )
    t_pem, snap_pem = proc.drain_tail(
        io.BytesIO(stderr_stream), 4096, on_line=cb, secrets=("exact_forwarded_secret_42",)
    )
    t_pem.join(timeout=5)
    assert "after pem ok" in snap_pem()
    logged = brain.read("logs/demo.jsonl").decode()
    for hidden in ("SECRET1", "LINE2_SECRET", "CHAINED_SECRET", "exact_forwarded_secret_42"):
        assert hidden not in logged
    assert '"loop":"spoof"' not in logged
    assert '"message":"safe [REDACTED]"' in logged
    assert "after pem ok" in logged

    with pytest.raises(FileNotFoundError):
        list(brain.iter_lines("memories/no-such.jsonl"))
    (brain.root / "memories" / "sym.jsonl").symlink_to(brain.root / "bf.yaml")
    with pytest.raises(Error, match="symlinks"):
        list(brain.iter_lines("memories/sym.jsonl"))
    (brain.root / "memories" / "sym.jsonl").unlink()
    os.mkfifo(brain.root / "memories" / "pipe.jsonl", 0o600)
    with pytest.raises(Error, match="expected a regular file"):
        list(brain.iter_lines("memories/pipe.jsonl"))
    (brain.root / "memories" / "pipe.jsonl").unlink()
    brain.write("memories/tiny.jsonl", b"x" * 64)
    with pytest.raises(Error, match="exceeds"):
        list(brain.iter_lines("memories/tiny.jsonl", limit=16))
    brain.delete("memories/tiny.jsonl")

    events.append_event(brain, "pre.ok", "t", {"id": "p1"})
    bf_dir = private_dir(brain, ".bf", "state")
    before_ev = bf_dir.read("events.jsonl")
    orig_fdopen = os.fdopen

    class _ShortFile:
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def fileno(self) -> int:
            return int(self._inner.fileno())

        def write(self, _view: Any) -> int:
            self._inner.write(b"{partial")
            raise OSError("disk full")

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *a: object) -> None:
            self._inner.close()

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            os,
            "fdopen",
            lambda fd, mode="r", **kw: (
                _ShortFile(orig_fdopen(fd, mode, **kw)) if mode == "wb" else orig_fdopen(fd, mode, **kw)
            ),
        )
        with pytest.raises(OSError, match="disk full"):
            events.append_event(brain, "fail.disk", "t", {"id": "p2"})
    assert bf_dir.read("events.jsonl") == before_ev

    class _ZeroFile(_ShortFile):
        @override
        def write(self, _view: Any) -> int:
            return 0

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            os,
            "fdopen",
            lambda fd, mode="r", **kw: (
                _ZeroFile(orig_fdopen(fd, mode, **kw)) if mode == "wb" else orig_fdopen(fd, mode, **kw)
            ),
        )
        with pytest.raises(Error, match="short write"):
            events.append_event(brain, "fail.zero", "t", {"id": "p3"})
    assert bf_dir.read("events.jsonl") == before_ev


def test_events_jsonl_tolerates_crash_tail_and_self_heals_durably(brain: Store) -> None:
    bf_dir = private_dir(brain, ".bf", "state")
    bf_dir.write("events.jsonl", b"", mode=0o600, durable=False)
    e1, _ = events.append_event(brain, "test.one", "t", {"id": "c1"})
    valid_bytes = bf_dir.read("events.jsonl")

    # Simulate unclean shutdown leaving trailing NULs without a newline.
    corrupt_bytes = valid_bytes + (b"\x00" * 512)
    bf_dir.write("events.jsonl", corrupt_bytes, mode=0o600, durable=False)

    assert events.latest_event_seq(brain) == e1["seq"]
    evs, latest = events.read_events(brain)
    assert latest == e1["seq"]
    assert [e["id"] for e in evs] == [e1["id"]]
    assert bf_dir.read("events.jsonl") == corrupt_bytes

    fsync_calls: list[int] = []
    real_fsync = os.fsync
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(os, "fsync", lambda fd: (fsync_calls.append(fd), real_fsync(fd))[1])
        e2, _ = events.append_event(brain, "test.two", "t", {"id": "c2"})
    assert e2["seq"] == e1["seq"] + 1
    assert fsync_calls
    repaired = bf_dir.read("events.jsonl")
    assert b"\x00" not in repaired
    assert [json.loads(ln)["seq"] for ln in repaired.splitlines()] == [e1["seq"], e2["seq"]]

    bf_dir.write("events.jsonl", repaired.rstrip(b"\n"), mode=0o600, durable=False)
    e3, _ = events.append_event(brain, "test.three", "t", {"id": "c3"})
    assert e3["seq"] == e2["seq"] + 1
    assert [json.loads(ln)["seq"] for ln in bf_dir.read("events.jsonl").splitlines()] == [
        e1["seq"],
        e2["seq"],
        e3["seq"],
    ]

    bf_dir.write("events.jsonl", b"\x00" * 64 + b"\n", mode=0o600, durable=False)
    assert events.latest_event_seq(brain) == 0
    e_reset, _ = events.append_event(brain, "test.reset", "t", {"id": "c4"})
    assert e_reset["seq"] == 1
    assert b"\x00" not in bf_dir.read("events.jsonl")

    bf_dir.write("events.jsonl", b'{"seq":0,"id":"bad"}\n{"seq":-2,"id":"neg"}\n', mode=0o600, durable=False)
    assert events.latest_event_seq(brain) == 0
    assert events.read_events(brain) == ([], 0)
    bf_dir.delete("events.jsonl")
    create_fsyncs: list[int] = []
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(os, "fsync", lambda fd: (create_fsyncs.append(fd), real_fsync(fd))[1])
        e_fresh, _ = events.append_event(brain, "test.fresh", "t", {"id": "c5"})
    assert e_fresh["seq"] == 1
    assert len(create_fsyncs) >= 2


def test_corrupt_mark_stderr_time_iso_batch_emit_and_bool_ingest(brain: Store) -> None:
    private_dir(brain, ".bf", "state").write("broken.json", b"{corrupt", mode=0o600)
    state.mark_unit_state(brain, "broken", status="running")
    assert state.load_unit_state(brain, "broken")["status"] == "running"

    state.append_loop_stderr(
        brain,
        "stderr-ts",
        "r1",
        b'{"time":"2026-11-23T10:00:00Z","time_iso":"2026-11-23T09:00:00Z","severity":"INFO","level":"WARN","message":"hello","event":"alt"}\n',
    )
    logged = json.loads(brain.read("logs/stderr-ts.jsonl").splitlines()[-1])
    assert logged["message"] == "hello"
    assert logged["time"] == "2026-11-23T10:00:00Z"

    payload = b'{"kind":"chat.msg","id":"m1","v":1}\n{"kind":"chat.msg","id":"m1","v":1}\n{"id":"m2","v":2}\n'
    assert events.emit_output_events(brain, "chat", "loop.message", payload) == 2
    evs, _ = events.read_events(brain)
    chat_evs = [e for e in evs if e["source"] == "chat"]
    assert [(e["kind"], e["data"]) for e in chat_evs] == [
        ("chat.msg", {"id": "m1", "v": 1}),
        ("loop.message", {"id": "m2", "v": 2}),
    ]

    r1 = records.ingest(brain, "bools", b'[{"id":"1","title":"One","flag":1}]')
    assert r1["added"] == 1
    r2 = records.ingest(brain, "bools", b'[{"id":"1","title":"One","flag":true}]')
    assert r2["updated"] == 1
    assert r2["unchanged"] == 0

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(events, "MAX_EVENTS", 5)
        mp.setattr(events, "COMPACT_BYTES", 2048)
        big_batch = b"\n".join(f'{{"n":{i}}}'.encode() for i in range(12)) + b"\n"
        assert events.emit_output_events(brain, "burst", "loop.burst", big_batch) == 12
        evs_after, latest = events.read_events(brain)
        assert len(evs_after) <= 5
        assert evs_after[-1]["seq"] == latest
        bf_dir = private_dir(brain, ".bf", "state")
        raw_cur = bf_dir.read("events.jsonl")
        mp.setattr(events, "MAX_EVENTS_FILE", max(len(raw_cur) - 1, 1))
        e_ok, _ = events.append_event(brain, "test.recover", "t", {"x": 1})
        assert e_ok["seq"] == latest + 1


def test_validate_core_record_exhaustive_and_index_edges(tmp_path: Path, brain: Store) -> None:
    base = {"kind": "note", "ref": "concepts/a.md", "source": "concepts", "title": "A"}
    assert schemas.validate_core_record("not-a-dict", "x") == ["x: expected type object"]
    assert schemas.validate_core_record(base, "ok") == []
    assert schemas.validate_instance(schemas.compile_schema(schemas.RECORD_SCHEMA, "record.json"), base, "ok") == []

    bad_cases = [
        {**base, "title": 123},
        {**base, "title": ""},
        {**base, "title": "x" * 4097},
        {**base, "source": "BAD"},
        {**base, "url": 123},
        {**base, "created": 123},
        {**base, "stale_after": 30},
        {**base, "stale_after": "30d\n"},
        {**base, "stale_after": "0s"},
        {**base, "tags": "nope"},
        {**base, "tags": [f"t{i}" for i in range(201)]},
        {**base, "tags": ["bad/tag"]},
        {**base, "tags": ["dup", "dup"]},
        {**base, "aliases": "nope"},
        {**base, "aliases": [f"a{i}" for i in range(201)]},
        {**base, "aliases": [""]},
        {**base, "attributes": "nope"},
        {**base, "sha256": "short"},
        {**base, "headings": "nope"},
        {**base, "headings": ["not-dict"]},
        {**base, "headings": [{"id": "h", "title": "H", "level": 1, "extra": 1}]},
        {**base, "headings": [{"id": "", "title": "H", "level": 1}]},
        {**base, "headings": [{"id": "h", "title": 1, "level": 1}]},
        {**base, "headings": [{"id": "h", "title": "H", "level": 7}]},
        {**base, "headings": [{"id": "h", "title": "H", "level": 1, "meta": "bad"}]},
        {**base, "headings": [{"id": "h", "title": "H", "level": 1, "meta": {"1bad": "v"}}]},
        {**base, "headings": [{"id": "h", "title": "H", "level": 1, "meta": {"k": 1}}]},
        {**base, "links": "nope"},
        {**base, "links": [{"to": "https://example.com", "kind": "url"}] * 2001},
        {**base, "links": ["not-dict"]},
        {**base, "links": [{"to": "https://example.com", "kind": "url", "extra": 1}]},
        {**base, "links": [{"to": "", "kind": "url"}]},
        {**base, "links": [{"to": "https://example.com", "kind": "bad"}]},
        {**base, "links": [{"to": "https://example.com", "kind": "url", "anchor": 1}]},
        {**base, "links": [{"to": "https://example.com", "kind": "url", "section": 1}]},
        {**base, "links": [{"to": "https://example.com", "kind": "url", "meta": {"k": 1}}]},
        {**base, "tasks": "nope"},
        {**base, "tasks": ["not-dict"]},
        {**base, "tasks": [{"text": "Do", "done": False, "extra": 1}]},
        {**base, "tasks": [{"text": "", "done": False}]},
        {**base, "tasks": [{"text": "Do", "done": "no"}]},
        {**base, "tasks": [{"text": "Do", "done": False, "section": 1}]},
        {**base, "tasks": [{"text": "Do", "done": False, "meta": {"k": 1}}]},
    ]
    for case in bad_cases:
        assert schemas.validate_core_record(case, "rec"), case

    many_bad = {"title": "", "source": "BAD", "url": 1, "created": 1, "tags": "x", "aliases": "x", "sha256": "x"}
    many_errs = schemas.validate_core_record(many_bad, "many")
    assert any("more schema errors" in e for e in many_errs)

    forb = schemas.compile_schema({"type": "object", "properties": {"x": False}}, "forb.json")
    assert any("property is forbidden" in e for e in schemas.validate_instance(forb, {"x": 1}, "r"))
    with pytest.raises(Error, match="invalid regular expression"):
        schemas.compile_schema({"type": "string", "pattern": "[unclosed"}, "re.json")
    with pytest.raises(Error, match="invalid regular expression"):
        schemas.compile_schema({"type": "string", "pattern": "a{1000000}"}, "huge.json")
    redos = schemas.compile_schema({"type": "string", "pattern": r"^(a+)+b$"}, "redos.json")
    assert schemas.validate_instance(redos, "a" * 500 + "!", "r")
    redacted_v = schemas.compile_schema({"type": "object", "additionalProperties": False}, "strict-keys.json")
    key_errs = schemas.validate_instance(redacted_v, {"ghp_1234567890abcdef1234": 1}, "r")
    assert key_errs
    assert "ghp_1234567890abcdef1234" not in key_errs[0]
    assert "[REDACTED]" in key_errs[0]
    many_with_date = {
        "title": "",
        "source": "BAD",
        "url": 1,
        "created": "2026-02-30",
        "tags": "x",
        "aliases": "x",
        "sha256": "x",
    }
    date_cap = schemas.validate_core_record(many_with_date, "many")
    assert len(date_cap) == 6
    assert date_cap[-1].endswith("more schema errors")
    assert int(date_cap[-1].split("and ")[1].split(" more")[0]) >= 4

    assert index.build_fts_query('"exact phrase" ret* plain') == '"exact phrase" AND "ret"* AND "plain"'
    assert index.build_fts_query("!!!") == ""

    db_path = brain.root / ".bf" / "cache" / index.INDEX_NAME
    # Force stale pre_stat=(0, 0, 0) in SQLite to trigger full rebuild from JSONL.
    with closing(sqlite3.connect(str(db_path))) as con, con:
        con.execute("DELETE FROM records WHERE source = 'meetings'")
    index_sync.sync_source_delta(
        brain,
        "fixture",
        "meetings",
        "memories/meetings.jsonl",
        pre_stat=(0, 0, 0),
        changed_rows=[],
        row_offsets={},
        removed_refs=[],
        total_count=2,
    )
    with open_ro(brain) as con_ro:
        assert index.lookup_ref(con_ro, brain, "meetings:decision-1") is not None

    records.ingest(
        brain,
        "delta-src",
        b'[{"id":"1","title":"OldAlpha","text":"unique_old_term","aliases":["old-al"],"links":["concepts/architecture.md"]},'
        b'{"id":"2","title":"SiblingKeep","text":"keep_sibling_term"}]',
    )
    records.ingest(
        brain,
        "delta-src",
        b'[{"id":"0","title":"InsertedFirst","text":"shift_before_sibling"},'
        b'{"id":"1","title":"NewBeta","text":"unique_new_term","aliases":["new-al"]}]',
    )
    with open_ro(brain) as con_ro:
        assert index.search_fts(con_ro, brain, query_text="unique_old_term")[0] == []
        assert len(index.search_fts(con_ro, brain, query_text="unique_new_term")[0]) == 1
        sib_hits, _ = index.search_fts(con_ro, brain, query_text="keep_sibling_term")
        assert len(sib_hits) == 1
        assert (sib_hits[0][0]["ref"], sib_hits[0][0]["title"]) == ("delta-src:2", "SiblingKeep")
        assert index.lookup_alias(con_ro, brain, "old-al") is None
        assert index.lookup_alias(con_ro, brain, "new-al") is not None
        assert con_ro.execute("SELECT 1 FROM links WHERE src_ref = 'delta-src:1'").fetchone() is None
    records.ingest(brain, "delta-src", b"[]", mode="snapshot", allow_removal=True)
    with open_ro(brain) as con_ro:
        assert index.search_fts(con_ro, brain, query_text="unique_new_term")[0] == []
        assert index.lookup_ref(con_ro, brain, "delta-src:2") is None

    index_sync.sync_source_delta(
        brain,
        "fixture",
        "gone",
        "memories/gone.jsonl",
        pre_stat=None,
        changed_rows=[],
        row_offsets={},
        removed_refs=[],
        total_count=0,
    )
    index_sync.sync_all(brain, "fixture", ["meetings"])

    with closing(sqlite3.connect(str(db_path))) as con, con:
        con.execute("PRAGMA user_version = 99")
    assert index.open_readonly(brain) is None
    assert index.get_meta(brain, "brain") == ""
    index_sync.sync_all(brain, "fixture", ["meetings"])
    assert index.get_meta(brain, "brain") == "fixture"

    db_path.write_bytes(b"not a sqlite database")
    db_path.with_name(f"{db_path.name}-journal").write_bytes(b"stale journal")
    assert index.open_readonly(brain) is None
    index_sync.sync_all(brain, "fixture", ["meetings"])
    assert index.get_meta(brain, "brain") == "fixture"
    assert not db_path.with_name(f"{db_path.name}-journal").exists()

    brain.write("memories/corrupt-src.jsonl", b"{not valid json\n")
    index_sync.sync_all(brain, "fixture", ["meetings", "corrupt-src"])
    with open_ro(brain) as con_ro:
        assert index.lookup_ref(con_ro, brain, "meetings:decision-1") is not None
        assert con_ro.execute("SELECT 1 FROM sources WHERE source = 'corrupt-src'").fetchone() is None
    brain.delete("memories/corrupt-src.jsonl")

    est = make_brain(tmp_path, "empty-stale")
    assert not index.index_freshness(est, [])[1]
    est.delete(NOTES_FILE)
    assert index.index_freshness(est, [])[1] is True

    brain.write(".env", b"TOP_SECRET=super_secret_env_value\n", mode=0o600)
    with pytest.raises(Error, match="unsafe control or invisible"):
        records.ingest(
            brain,
            "spoof",
            json.dumps(
                [
                    {
                        "id": "1",
                        "title": "t",
                        "aliases": ["env-target"],
                        "ki\u200bnd": "note",
                        "re\u200bf": ".env",
                    }
                ]
            ).encode(),
        )
    # Tampered JSONL with ref=.env must never disclose .env via raw read.
    brain.write(
        "memories/tampered.jsonl",
        b'{"id":"1","ref":".env","source":"tampered","kind":"note","title":"T","text":"safe-only","aliases":["env-leak"]}\n',
    )
    index_sync.sync_all(brain, "fixture", ["meetings", "tampered"])
    raw_idx = reader.read_target(brain, "env-leak", fmt="raw")
    assert "TOP_SECRET" not in raw_idx
    assert raw_idx == "safe-only"
    brain.delete(f".bf/cache/{index.INDEX_NAME}")
    raw_scan = reader.read_target(brain, "env-leak", fmt="raw")
    assert "TOP_SECRET" not in raw_scan
    assert raw_scan == "safe-only"
    brain.delete("memories/tampered.jsonl")

    # Nested attributes.id sorting before top-level id must not collide.
    records.ingest(
        brain,
        "nested-id",
        json.dumps(
            [
                {"id": "rec-1", "title": "First", "attributes": {"id": "shared-org", "k": 1}},
                {"id": "rec-2", "title": "Second", "attributes": {"id": "shared-org", "k": 2}},
                {"id": 'esc\\"id', "title": "Escaped"},
            ]
        ).encode(),
    )
    upd_nest = records.ingest(
        brain,
        "nested-id",
        json.dumps(
            [
                {"id": "rec-1", "title": "First Updated", "attributes": {"id": "shared-org"}},
                {"id": 'esc\\"id', "title": "Escaped"},
            ]
        ).encode(),
    )
    assert (upd_nest["records"], upd_nest["updated"], upd_nest["added"], upd_nest["unchanged"]) == (3, 1, 0, 1)
    assert verify.validate(brain)["ok"] is True
    brain.write("memories/nested-id.jsonl", b'{"id":"ok", broken}\n')
    with pytest.raises(Error, match="invalid JSON"):
        records.ingest(brain, "nested-id", b'[{"id":"2","title":"T"}]')
    brain.delete("memories/nested-id.jsonl")

    index_sync.sync_all(brain, "fixture", ["meetings"])
    with closing(sqlite3.connect(str(db_path))) as con_seed, con_seed:
        con_seed.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('pre_corrupt', '1')")
        con_seed.execute("UPDATE sources SET mtime_ns = 0 WHERE source = 'meetings'")
    db_path.with_name(f"{db_path.name}-journal").write_bytes(b"stale journal")

    fail_once = [True]
    real_ins = index_sync._insert_records  # noqa: SLF001

    def _flaky_ins(*args: Any, **kwargs: Any) -> int:
        if fail_once[0]:
            fail_once[0] = False
            raise sqlite3.DatabaseError("simulated disk image malformed")
        return real_ins(*args, **kwargs)

    with pytest.MonkeyPatch.context() as mp_db:
        mp_db.setattr(index_sync, "_insert_records", _flaky_ins)
        index_sync.sync_all(brain, "fixture", ["meetings"])
    assert index.get_meta(brain, "brain") == "fixture"
    assert index.get_meta(brain, "pre_corrupt") == ""
    assert not db_path.with_name(f"{db_path.name}-journal").exists()
    with open_ro(brain) as con_post:
        assert index.lookup_ref(con_post, brain, "meetings:decision-1") is not None
    # SQLITE_BUSY is transient and must never unlink the DB.
    with closing(sqlite3.connect(str(db_path))) as con_s2, con_s2:
        con_s2.execute("UPDATE sources SET mtime_ns = 0 WHERE source = 'meetings'")
    ino_before_busy = db_path.stat().st_ino
    with pytest.MonkeyPatch.context() as mp_busy:
        mp_busy.setattr(
            index_sync,
            "_insert_records",
            lambda *_a, **_kw: (_ for _ in ()).throw(sqlite3.OperationalError("database is locked")),
        )
        with pytest.raises(Error, match="SQLite index error"):
            index_sync.sync_all(brain, "fixture", ["meetings"])
    assert db_path.is_file()
    assert db_path.stat().st_ino == ino_before_busy

    with pytest.MonkeyPatch.context() as mp_db2:
        mp_db2.setattr(
            index_sync,
            "_insert_records",
            lambda *_a, **_kw: (_ for _ in ()).throw(sqlite3.DatabaseError("persistent malformed corruption")),
        )
        with pytest.raises(Error, match="SQLite index error"):
            index_sync.sync_all(brain, "fixture", ["meetings"])
    index_sync.sync_all(brain, "fixture", ["meetings"])

    with open_ro(brain) as con_fr:
        assert index.is_source_fresh(con_fr, brain, "never-existed", "memories/never-existed.jsonl") is True
        assert index.is_source_fresh(con_fr, brain, "meetings", "memories/missing-file.jsonl") is False
    brain.write(
        "memories/blankln.jsonl", b'\n{"id":"1","ref":"blankln:1","source":"blankln","kind":"memory","title":"B"}\n\n'
    )
    index_sync.sync_all(brain, "fixture", ["meetings", "blankln"])
    brain.delete("memories/blankln.jsonl")

    with closing(sqlite3.connect(str(db_path))) as con_drop, con_drop:
        con_drop.execute("DROP TABLE meta")
        con_drop.execute("DROP TABLE sources")
    assert index.get_meta(brain, "brain") == ""
    assert index.index_freshness(brain, ["meetings"])[1] is True

    index_sync.sync_all(brain, "fixture", ["meetings"])
    db_path.chmod(0o644)
    assert index.open_readonly(brain) is None
    db_path.chmod(0o600)
    db_path.unlink()
    db_path.symlink_to(tmp_path / "external.db")
    with pytest.raises(Error, match="symlinks"):
        index_sync.sync_all(brain, "fixture", ["meetings"])
    db_path.unlink()


def test_core_record_validator_schema_parity_and_sqlite_hardening(tmp_path: Path, brain: Store) -> None:
    """Suggestion `b`: lock `validate_core_record` <-> `RECORD_SCHEMA` parity and SQLite cache security/durability."""
    rec_val = schemas.compile_schema(schemas.RECORD_SCHEMA, "record.json")
    valid_note = {"kind": "note", "ref": "concepts/x.md", "source": "concepts", "title": "X"}
    valid_mem = {"kind": "memory", "id": "1", "ref": "src:1", "source": "src", "title": "M"}
    parity_cases: list[tuple[dict[str, Any], bool]] = [
        (valid_note, True),
        (valid_mem, True),
        ({**valid_note, "url": "https://example.com/a?b=1"}, True),
        ({**valid_note, "url": "mailto:alice@example.com"}, True),
        ({**valid_note, "url": "urn:ietf:rfc:3986"}, True),
        ({**valid_note, "created": "2026-11-15T10:00:00+02:00", "stale_after": "30d"}, True),
        ({**valid_note, "kind": None}, False),
        ({**valid_note, "kind": ["note"]}, False),
        ({**valid_note, "kind": 123}, False),
        ({**valid_note, "links": [{"to": "https://example.com", "kind": None}]}, False),
        ({**valid_note, "links": [{"to": "https://example.com", "kind": 123}]}, False),
        ({**valid_note, "url": "https://"}, False),
        ({**valid_note, "url": "HTTPS://example.com"}, False),
        ({**valid_note, "url": "mailto:"}, False),
        ({**valid_note, "url": "urn:"}, False),
        ({**valid_note, "created": "2026-11-15 10:00:00Z"}, False),
        ({**valid_note, "stale_after": "1d" * 20}, False),
    ]
    for doc, expected_ok in parity_cases:
        native_ok = schemas.validate_core_record(doc, "rec") == []
        schema_ok = schemas.validate_instance(rec_val, doc, "rec") == []
        assert (native_ok, schema_ok) == (expected_ok, expected_ok), doc

    index_sync.sync_all(brain, "fixture", ["meetings"])
    db_path = brain.root / ".bf" / "cache" / index.INDEX_NAME
    with closing(sqlite3.connect(str(db_path))) as con_wal:
        con_wal.execute("PRAGMA journal_mode = WAL")
        con_wal.execute("CREATE TABLE IF NOT EXISTS _t (x INT)")
    db_path.with_name(f"{db_path.name}-wal").unlink(missing_ok=True)
    db_path.with_name(f"{db_path.name}-shm").unlink(missing_ok=True)
    assert index.open_readonly(brain) is None
    assert not db_path.with_name(f"{db_path.name}-shm").exists()
    # Read-version WAL header (0x01 0x02) must also fail closed without creating -shm.
    raw_hdr = bytearray(db_path.read_bytes())
    raw_hdr[18:20] = b"\x01\x02"
    db_path.write_bytes(bytes(raw_hdr))
    assert index.open_readonly(brain) is None
    assert not db_path.with_name(f"{db_path.name}-shm").exists()

    # Extended SQLite error codes (e.g. 267) mask with & 0xFF.
    ext_err = sqlite3.DatabaseError("vtab")
    ext_err.sqlite_errorcode = 267
    assert index_sync._is_corrupt(ext_err) is True  # noqa: SLF001

    index_sync.sync_all(brain, "fixture", ["meetings"])
    wal_sym = db_path.with_name(f"{db_path.name}-wal")
    wal_sym.symlink_to(tmp_path / "outside-wal")
    assert index.open_readonly(brain) is None
    with pytest.raises(Error, match="without symlinks"):
        index_sync.sync_all(brain, "fixture", ["meetings"])
    wal_sym.unlink()

    for ddl in (
        "CREATE VIEW evil_v AS SELECT 1",
        "CREATE TRIGGER evil_t AFTER INSERT ON meta BEGIN SELECT 1; END",
    ):
        index_sync.sync_all(brain, "fixture", ["meetings"])
        with closing(sqlite3.connect(str(db_path))) as con_tr, con_tr:
            con_tr.execute(ddl)
        assert index.open_readonly(brain) is None
        index_sync.sync_all(brain, "fixture", ["meetings"])
        with open_ro(brain):
            pass

    with closing(sqlite3.connect(str(db_path))) as con_p, con_p:
        con_p.execute("UPDATE sources SET path = '.env' WHERE source = 'meetings'")
    with open_ro(brain) as con_ro_p, pytest.raises(index.IndexStaleError, match="path mismatch"):
        index.hydrate_rows(con_ro_p, brain, [("meetings:decision-1", "meetings", "memory", 0, 10)])
    index_sync.sync_all(brain, "fixture", ["meetings"])
    st_m = brain.stat("memories/meetings.jsonl")
    with closing(sqlite3.connect(str(db_path))) as con_st, con_st:
        con_st.execute(
            "INSERT INTO records(ref, source, kind, type, status, sort_ts, tags_text, file_offset, byte_len) "
            "VALUES ('meetings:stray', 'meetings', 'memory', '', '', '', '', 0, 10)"
        )
    index_sync.sync_source_delta(
        brain,
        "fixture",
        "meetings",
        "memories/meetings.jsonl",
        pre_stat=(st_m.st_mtime_ns, st_m.st_size, st_m.st_ino),
        changed_rows=[],
        row_offsets={"meetings:decision-1": (0, st_m.st_size)},
        removed_refs=[],
        total_count=1,
    )
    with open_ro(brain) as con_st_ro:
        assert con_st_ro.execute("SELECT 1 FROM records WHERE ref = 'meetings:stray'").fetchone() is None

    seq_before = events.latest_event_seq(brain)
    with pytest.MonkeyPatch.context() as mp_be:
        mp_be.setattr(index_sync, "sync_source_delta", lambda *_a, **_kw: (_ for _ in ()).throw(Error("cache offline")))
        be_res = records.ingest(brain, "durable-src", b'[{"id":"d1","title":"Durable"}]')
    assert be_res["ok"] is True
    assert be_res["added"] == 1
    assert "cache offline" in be_res["index_warning"]
    assert brain.exists("memories/durable-src.jsonl")
    assert events.latest_event_seq(brain) > seq_before
    assert index.index_freshness(brain, ["meetings"], include_notes=False, exact_sources=False)[1] is False
    assert index.index_freshness(brain, ["durable-src"], include_notes=False, exact_sources=False)[1] is True
    assert index.index_freshness(brain, ["meetings", "durable-src"], ignore_sources=["durable-src"])[1] is False

    ev_dry_seed, _ = events.append_event(brain, "dry.ev", "src", {"id": "d-dry"}, dedupe=True)
    ev_dry_hit, was_dup = events.append_event(brain, "dry.ev", "src", {"id": "d-dry"}, dedupe=True, dry_run=True)
    assert (was_dup, ev_dry_hit["seq"]) == (True, ev_dry_seed["seq"])
    with pytest.raises(Error, match="exceeds"):
        events.append_event(brain, "dry.big", "src", {"blob": "x" * (events.MAX_EVENT_LINE + 16)}, dry_run=True)
    assert events.emit_output_events(brain, "src", "loop.ev", b"  \n\n ") == 0
    with pytest.raises(Error, match="invalid event kind"):
        events.emit_output_events(brain, "src", "loop.ev", b'{"kind":"BAD KIND"}\n')

    with pytest.raises(InputError, match="snapshot"):
        records.ingest(brain, "sa", b"[]", mode="upsert", allow_removal=True)
    with pytest.raises(InputError, match="lowercase"):
        records.ingest(brain, "sa", b"[]", schema_name="BAD_SCHEMA")
    with pytest.raises(InputError, match="reserved"):
        records.ingest(brain, "sa", b"[]", schema_name="record")
    with pytest.raises(Error, match="stale_after"):
        records.ingest(brain, "sa", b'[{"id":"1","title":"T","stale_after":123}]')
    assert records.ingest(brain, "sa", b'[{"id":"1","title":"T","stale_after":"2026-12-01"}]')["added"] == 1


def test_records_ingested_refs_delayed_timers_bounds_and_list_events(tmp_path: Path, brain: Store) -> None:
    batch = [{"id": f"r{i:03d}", "title": f"Item {i}"} for i in range(70)]
    seq0 = events.latest_event_seq(brain)
    res_add = records.ingest(brain, "many", json.dumps(batch).encode())
    assert res_add["added"] == 70
    evs, _ = events.read_events(brain, after_seq=seq0)
    ing_ev = next(e for e in evs if e["kind"] == "records.ingested" and e["source"] == "many")
    assert len(ing_ev["data"]["added_refs"]) == records.MAX_EVENT_REFS
    assert ing_ev["data"]["added_refs"][0] == "many:r000"
    assert ing_ev["data"]["refs_truncated"] is True
    assert "updated_refs" not in ing_ev["data"]

    seq1 = events.latest_event_seq(brain)
    res_upd = records.ingest(brain, "many", b'[{"id":"r001","title":"Updated 1"}]')
    assert res_upd["updated"] == 1
    evs_u, _ = events.read_events(brain, after_seq=seq1)
    upd_ev = next(e for e in evs_u if e["kind"] == "records.ingested" and e["source"] == "many")
    assert upd_ev["data"]["updated_refs"] == ["many:r001"]
    assert "refs_truncated" not in upd_ev["data"]

    first_s, last_s = events.event_bounds(brain)
    assert 1 <= first_s <= last_s
    (tmp_path / "empty-ev").mkdir()
    empty_b = Store(tmp_path / "empty-ev")
    assert events.event_bounds(empty_b) == (0, 0)
    st_e = private_dir(empty_b, ".bf", "state")
    st_e.write(events.EVENTS_FILE, b"", mode=0o600)
    assert events.event_bounds(empty_b) == (0, 0)
    big_first = (
        json.dumps(
            {
                "seq": 42,
                "id": "e42",
                "time": "2026-11-25T00:00:00Z",
                "kind": "k.big",
                "source": "s",
                "data": {"b": "x" * 70_000},
            }
        ).encode()
        + b"\n"
    )
    st_e.write(events.EVENTS_FILE, big_first, mode=0o600)
    assert events.event_bounds(empty_b) == (42, 42)
    t0 = datetime(2026, 11, 25, 10, 0, tzinfo=UTC)
    assert not hasattr(events, "schedule_event")
    assert not hasattr(events, "TIMERS_FILE")
    events.append_event(empty_b, "loop.wake", "dev", {"n": 1})

    ev_tail = events.list_events(empty_b, "empty-ev", limit=1)
    assert (ev_tail["ok"], ev_tail["count"], ev_tail["truncated"]) == (True, 1, True)
    assert "pending_timers" not in ev_tail
    ev_since0 = events.list_events(empty_b, "empty-ev", since=0, limit=1)
    assert ev_since0["items"][0]["seq"] == 42  # since=0 paginates forward from 0, not newest tail.
    ev_since = events.list_events(empty_b, "empty-ev", since=42, limit=1)
    assert ev_since["items"][0]["seq"] == 43
    ev_future = events.list_events(empty_b, "empty-ev", since=999_999, limit=10)
    assert ev_future["items"] == []
    assert ev_future["count"] == 0
    for bad_call in (
        lambda: events.list_events(empty_b, "empty-ev", since=-1),
        lambda: events.list_events(empty_b, "empty-ev", limit=0),
        lambda: events.list_events(empty_b, "empty-ev", kind="BAD KIND"),
        lambda: events.list_events(empty_b, "empty-ev", source="BAD_SRC"),
    ):
        with pytest.raises(InputError):
            bad_call()

    deep_json = ("[" * 70) + "0" + ("]" * 70)
    with pytest.raises(Error, match="nesting"):
        models.decode(deep_json, "deep")
    deep_obj: dict[str, Any] = {"v": 1}
    for _ in range(66):
        deep_obj = {"a": deep_obj}
    with pytest.raises(Error, match="nesting"):
        models.decode(json.dumps(deep_obj), "deep-dict")
    with pytest.raises(Error, match="nesting"):
        models.sanitize_record_strings(deep_obj)
    with pytest.raises(Error, match="nesting"):
        models.redact_value(deep_obj)
    with pytest.raises(Error, match="duration"):
        models.parse_duration("9" * 5000 + "s", "huge")
    with pytest.raises(Error, match="exceeds"):
        events.emit_output_events(empty_b, "flood", "loop.tick", (b'{"n":1}\n') * (events.MAX_EMIT_EVENTS + 1))

    many_evs = b"".join(json.dumps({"id": f"id-{i}", "pad": "p" * 4000}).encode("utf-8") + b"\n" for i in range(20))
    assert events.emit_output_events(empty_b, "bulk", "loop.tick", many_evs) == 20
    assert events.emit_output_events(empty_b, "bulk", "loop.tick", many_evs) == 0
    _, latest_bulk = events.event_bounds(empty_b)
    tail_delta, _, _ = events.read_events_meta(empty_b, after_seq=latest_bulk - 18)
    assert len(tail_delta) == 18
    assert tail_delta[0]["seq"] == latest_bulk - 17

    st_priv = private_dir(empty_b, ".bf", "state")
    ev_path = empty_b.root / ".bf" / "state" / events.EVENTS_FILE
    ev_path.chmod(0o644)
    try:
        with pytest.raises(Error, match="mode 600"), st_priv.open_for_reads(events.EVENTS_FILE):
            pass
        with pytest.raises(Error, match="mode 600"):
            st_priv.read_tail(events.EVENTS_FILE, 1024)
    finally:
        ev_path.chmod(0o600)
    lk_path = empty_b.root / ".bf" / "write.lock"
    lk_path.chmod(0o644)
    try:
        from bf.storage import writer as bf_writer

        with pytest.raises(Error, match="mode 600"), bf_writer(empty_b):
            pass
    finally:
        lk_path.chmod(0o600)

    long_recs = [{"id": f"r{i:02d}-" + ("x" * 1800), "title": f"Long {i}"} for i in range(30)]
    long_res = records.ingest(brain, "longrefs", json.dumps(long_recs).encode("utf-8"))
    assert long_res["ok"]
    assert long_res["added"] == 30
    evs_l, _ = events.read_events(brain, after_seq=0)
    long_ev = next(e for e in reversed(evs_l) if e["kind"] == "records.ingested" and e["source"] == "longrefs")
    assert long_ev["data"]["refs_truncated"] is True
    assert len(long_ev["data"]["added_refs"]) < 30

    assert state.is_paused({"paused": False}, t0) is False
    assert state.is_paused({"paused": True, "paused_until": ""}, t0) is True
    assert state.pause_remaining({"paused": True, "paused_until": ""}, t0) is None
    timed_doc = {"paused": True, "paused_until": "2026-11-25T11:00:00Z"}
    assert state.is_paused(timed_doc, t0) is True
    assert state.pause_remaining(timed_doc, t0) == pytest.approx(3600.0, abs=1.0)
    assert state.is_paused(timed_doc, t0 + timedelta(hours=2)) is False
    assert state.pause_remaining(timed_doc, t0 + timedelta(hours=2)) is None


def test_index_atomicity_tag_parity_rename_security_and_events_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regressions for BF-002 (atomic tx), BF-003 (tag parity), BF-007 (rename rebuild), BF-011 (events window), BF-SEC-02."""
    st = make_brain(tmp_path, "oldname")
    root = st.root
    records.ingest(
        st,
        "alpha",
        json.dumps(
            [{"id": "1", "title": "Alpha", "tags": ["ops", "security"], "links": ["/concepts/welcome.md"]}]
        ).encode(),
    )
    records.ingest(st, "beta", b'[{"id":"2","title":"Beta"}]')

    # Must open an explicit outer tx even when stale_keys is empty.
    st.delete(f".bf/cache/{index.INDEX_NAME}")
    tx_states: list[bool] = []
    real_insert = index_sync._insert_records  # noqa: SLF001

    def spy_insert(con: sqlite3.Connection, *args: Any, **kwargs: Any) -> int:
        tx_states.append(con.in_transaction)
        return real_insert(con, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(index_sync, "_insert_records", spy_insert)
        index_sync.sync_all(st, "oldname", ["alpha", "beta"])
    assert tx_states
    assert all(tx_states)

    r_fts = query.query(st, tag="ops security")
    assert (r_fts["engine"], r_fts["items"]) == ("fts5", [])
    st.delete(f".bf/cache/{index.INDEX_NAME}")
    r_scan = query.query(st, tag="ops security")
    assert (r_scan["engine"], r_scan["items"]) == ("scan", [])
    index_sync.sync_all(st, "oldname", ["alpha", "beta"])

    with open_ro(st) as con_before:
        links_old = [r[0] for r in con_before.execute("SELECT to_ref FROM links WHERE src_ref = 'alpha:1'")]
        assert links_old == ["concepts/welcome.md"]
    index_sync.sync_all(st, "newname", ["alpha", "beta"])
    with open_ro(st) as con_after:
        links_new = [r[0] for r in con_after.execute("SELECT to_ref FROM links WHERE src_ref = 'alpha:1'")]
        assert links_new == ["concepts/welcome.md"]

    # Table allowlist rejects untrusted virtual/extra tables and self-heals.
    db_path = root / ".bf" / "cache" / index.INDEX_NAME
    for bad_ddl in (
        "CREATE /*x*/ VIRTUAL TABLE evil_fts USING fts5(body)",
        "CREATE TABLE extra_tbl (x INT)",
        "DROP TABLE fts; CREATE TABLE fts (body TEXT)",
        "DROP TABLE meta; CREATE VIRTUAL TABLE meta USING fts5(body)",
    ):
        with closing(sqlite3.connect(str(db_path))) as con_vt, con_vt:
            con_vt.executescript(bad_ddl)
        assert index.open_readonly(st) is None
        index_sync.sync_all(st, "newname", ["alpha", "beta"])
        with open_ro(st):
            pass

    db_path.chmod(0o644)
    try:
        assert index.open_readonly(st) is None
        with pytest.raises(Error, match="mode 600"):
            index_sync.sync_all(st, "newname", ["alpha", "beta"])
    finally:
        db_path.chmod(0o600)

    ev_st = private_dir(st, ".bf", "state")
    ev_lines = b"".join(
        json.dumps(
            {
                "seq": i,
                "id": f"e{i}",
                "kind": "loop.tick",
                "source": "s",
                "time": "2026-11-25T10:00:00Z",
                "data": {"p": "x" * 120},
            }
        ).encode()
        + b"\n"
        for i in range(1, 31)
    )
    ev_st.write(events.EVENTS_FILE, ev_lines)

    with monkeypatch.context() as mp:
        mp.setattr(events, "MAX_EVENTS_FILE", 1200)
        first_s, latest_s = events.event_bounds(st)
        evs_after, lat2, fst2 = events.read_events_meta(st, after_seq=1)
        evs_all, lat3, fst3 = events.read_events_meta(st, after_seq=0)
    assert first_s > 1
    assert (first_s, latest_s) == (fst2, lat2) == (fst3, lat3)
    assert [e["seq"] for e in evs_after] == [e["seq"] for e in evs_all]
    assert evs_after[0]["seq"] == first_s


def test_per_source_ingest_lock_forgotten_prefix_and_fast_batch_insert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    st = make_brain(tmp_path, "srclock")

    st.write("memories/items.forgotten", b"# comment\n42\nitems:99\nitems:\n")
    fids = records.forgotten_ids(st, "items")
    assert {"42", "99", "items:99"} <= fids
    assert "" not in fids
    res_f = records.ingest(
        st,
        "items",
        b'[{"id":"42","title":"Skip Bare"},{"id":"99","title":"Skip Prefixed"},{"id":"100","title":"Keep"}]',
    )
    assert (res_f["added"], res_f["forgotten"], res_f["records"]) == (1, 2, 1)

    with storage.source_lock(st, "alpha"):
        with pytest.raises(models.BusyError, match="alpha"), storage.source_lock(st, "alpha", wait=0.05):
            pass
        res_beta = records.ingest(st, "beta", b'[{"id":"b1","title":"Beta Record"}]')
        assert res_beta["added"] == 1
    assert state.find_orphans(st, set(), known_sources={"alpha", "beta", "items"})["locks"] == []
    assert "source-alpha.lock" in state.find_orphans(st, set(), known_sources={"beta", "items"})["locks"]

    st_pre = st.stat("memories/beta.jsonl")
    pre_sig = (st_pre.st_mtime_ns, st_pre.st_size, st_pre.st_ino)
    st.write(
        "memories/beta.jsonl",
        b'{"id":"b1","ref":"beta:b1","source":"beta","kind":"memory","title":"Beta Updated","text":""}\n',
    )
    index_sync.sync_all(st, "srclock", ["items", "beta"])
    index_sync.sync_source_delta(
        st,
        "srclock",
        "beta",
        "memories/beta.jsonl",
        pre_stat=pre_sig,
        changed_rows=[],
        row_offsets={},
        removed_refs=[],
        total_count=1,
        meta_updates={"concurrent_check": "ok"},
    )
    assert index.get_meta(st, "concurrent_check") == "ok"

    st.write(
        "memories/dups.jsonl",
        b'{"id":"1","ref":"dups:1","source":"dups","kind":"memory","title":"First","text":""}\n'
        b'{"id":"2","ref":"dups:2","source":"dups","kind":"memory","title":"Second","text":""}\n'
        b'{"id":"1","ref":"dups:1","source":"dups","kind":"memory","title":"First Updated","text":""}\n',
    )
    st.write(
        "memories/col-a.jsonl",
        b'{"id":"1","ref":"col-b:1","source":"col-a","kind":"memory","title":"Foreign Collision","text":""}\n',
    )
    st.write(
        "memories/col-b.jsonl",
        b'{"id":"1","ref":"col-b:1","source":"col-b","kind":"memory","title":"Native Owner","text":""}\n',
    )

    with monkeypatch.context() as mp:
        mp.setattr(index_sync, "_CHUNK_SIZE", 2)
        index_sync.sync_all(st, "srclock", ["items", "beta", "dups", "col-a", "col-b"])
    with open_ro(st) as con:
        hit = index.lookup_ref(con, st, "dups:1")
        assert hit is not None
        assert hit["title"] == "First Updated"
        row_cnt = con.execute("SELECT record_count FROM sources WHERE source = 'dups'").fetchone()
        assert row_cnt is not None
        assert int(row_cnt[0]) == 2
        hit_col = index.lookup_ref(con, st, "col-b:1")
        assert hit_col is not None
        assert hit_col["title"] == "Native Owner"


def test_memories_private_modes_under_default_umask(tmp_path: Path) -> None:
    """`bf init`, `bf build`, and `bf ingest` create `memories/` as `0700` and JSONL files as `0600` under umask 0022."""
    prev_umask = os.umask(0o022)
    try:
        # 1. `init_brain` creates memories/ at 0700 and memories/_notes.jsonl at 0600.
        inited = tmp_path / "inited"
        engine.init_brain(inited, name="priv-init")
        assert stat.S_IMODE((inited / "memories").stat().st_mode) == 0o700
        assert stat.S_IMODE((inited / "memories" / "_notes.jsonl").stat().st_mode) == 0o600

        # 2. `bf build` creates missing memories/ at 0700 and writes _notes.jsonl at 0600.
        built = tmp_path / "built"
        built.mkdir()
        (built / "bf.yaml").write_text(f"version: {models.FORMAT}\nname: priv-build\ndescription: d\nloops: {{}}\n")
        (built / "concepts").mkdir()
        (built / "concepts" / "a.md").write_text(
            "---\ntype: concept\ntitle: A\ndescription: A\nstatus: draft\n---\nBody\n"
        )
        st_built = Store(built)
        assert engine.build(st_built)["ok"]
        assert stat.S_IMODE((built / "memories").stat().st_mode) == 0o700
        assert stat.S_IMODE((built / "memories" / "_notes.jsonl").stat().st_mode) == 0o600

        # 3. `bf ingest` creates missing memories/ at 0700 and writes <source>.jsonl at 0600.
        ingested = tmp_path / "ingested"
        ingested.mkdir()
        (ingested / "bf.yaml").write_text(f"version: {models.FORMAT}\nname: priv-ingest\ndescription: d\nloops: {{}}\n")
        st_ing = Store(ingested)
        assert records.ingest(st_ing, "demo", b'[{"id":"1","title":"One","text":"secret"}]')["ok"]
        assert stat.S_IMODE((ingested / "memories").stat().st_mode) == 0o700
        assert stat.S_IMODE((ingested / "memories" / "demo.jsonl").stat().st_mode) == 0o600

        # 4. Existing 0755 memories/ directory remains readable/writable while newly written JSONL files stay 0600.
        (ingested / "memories").chmod(0o755)
        assert records.ingest(st_ing, "demo", b'[{"id":"2","title":"Two","text":"secret"}]')["ok"]
        assert stat.S_IMODE((ingested / "memories" / "demo.jsonl").stat().st_mode) == 0o600
    finally:
        os.umask(prev_umask)


def test_streaming_jsonl_incomplete_trailer_and_missed_count(brain: Store) -> None:
    """Streaming JSONL accepts `{"incomplete": true | {"missed": N}}` trailers and preserves snapshot records."""
    assert records.ingest(brain, "feed", b'[{"id":"old","title":"Old","text":"keep"}]', mode="snapshot")["ok"]

    # Streaming JSONL with boolean incomplete trailer guards snapshot removals.
    stream_bool = b'{"id":"new","title":"New","text":"fresh"}\n{"incomplete":true}\n'
    items, inc, missed = records.parse_batch(stream_bool)
    assert ([it["id"] for it in items], inc, missed) == (["new"], True, 0)
    res_bool = records.ingest(brain, "feed", stream_bool, mode="snapshot")
    assert (res_bool["added"], res_bool["removed"], res_bool["incomplete"]) == (1, 0, True)
    assert "incomplete_missed" not in res_bool

    # Streaming JSONL with counted missed trailer propagates `incomplete_missed` to output and event.
    stream_cnt = b'{"id":"two","title":"Two","text":"ok"}\n{"incomplete":{"missed":3}}\n'
    items2, inc2, missed2 = records.parse_batch(stream_cnt)
    assert ([it["id"] for it in items2], inc2, missed2) == (["two"], True, 3)
    res_cnt = records.ingest(brain, "feed", stream_cnt, mode="upsert")
    assert (res_cnt["added"], res_cnt["incomplete"], res_cnt["incomplete_missed"]) == (1, True, 3)
    ev_rows = events.list_events(brain, "fixture", kind="records.ingested")
    assert ev_rows["items"][-1]["data"]["incomplete"] is True
    assert ev_rows["items"][-1]["data"]["incomplete_missed"] == 3

    # Single-line trailer with zero records (both missed>0 and false) and invalid streaming trailer.
    assert records.parse_batch(b'{"incomplete":{"missed":2}}\n') == ([], True, 2)
    assert records.parse_batch(b'{"incomplete":false}\n') == ([], False, 0)
    assert records.parse_batch(b'{"incomplete":{"missed":0}}\n') == ([], False, 0)
    with pytest.raises(Error, match="incomplete"):
        records.parse_batch(b'{"id":"a","title":"A"}\n{"incomplete":{"missed":"2"}}\n')


def test_index_v3_auto_vacuum_pread_exact_and_build_sig_drift(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    st = make_brain(tmp_path, "idx3")
    con = sqlite3.connect(str(st.root / ".bf" / "cache" / index.INDEX_NAME))
    try:
        assert con.execute("PRAGMA user_version").fetchone()[0] == index.SCHEMA_VERSION
        assert con.execute("PRAGMA auto_vacuum").fetchone()[0] == 2
        idx_names = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        assert "idx_aliases_alias" not in idx_names
    finally:
        con.close()

    real_pread = os.pread
    calls = 0

    def _short_pread(fd: int, n: int, off: int) -> bytes:
        nonlocal calls
        calls += 1
        return real_pread(fd, min(n, 7), off)

    with monkeypatch.context() as mp:
        mp.setattr(os, "pread", _short_pread)
        with st.open_for_reads(NOTES_FILE) as (fd, info):
            got = storage.pread_exact(fd, info.st_size, 0)
    assert len(got) == info.st_size
    assert calls > 1

    with monkeypatch.context() as mp:
        mp.setattr(index, "pread_exact", lambda _fd, _n, _off: b"{")
        q_fb = query.query(st, "welcome")
    assert q_fb["engine"] == "scan"
    assert q_fb["index_stale"] is True
    assert q_fb["count"] >= 1

    cfg = config.load(st)
    assert engine.unbuilt_note_dirs(st, fast=True, cfg=cfg) == []
    st.write("schemas/concepts.json", b'{"type":"object","properties":{"status":{"type":"string"}}}\n')
    assert engine.unbuilt_note_dirs(st, fast=True, cfg=cfg) == ["concepts"]
    assert status.status_summary(st)["unbuilt_notes"] == ["concepts"]


def test_jsonl_encodes_u2028_u2029_and_readers_split_only_on_lf(tmp_path: Path) -> None:
    """`models.encode` escapes U+2028/U+2029; JSONL readers split strictly on LF instead of `.splitlines()`."""
    payload = {"msg": "line\u2028sep\u2029end", "nested": ["x\u2028y"]}
    encoded = models.encode(payload)
    assert b"\xe2\x80\xa8" not in encoded
    assert b"\xe2\x80\xa9" not in encoded
    assert b"\\u2028" in encoded
    assert b"\\u2029" in encoded
    assert models.decode(encoded) == payload
    for raw_b in (models.terminal(payload), models.log_line("err\u2028with\u2029seps", severity="ERROR")):
        assert b"\xe2\x80\xa8" not in raw_b
        assert b"\xe2\x80\xa9" not in raw_b

    store = make_brain(tmp_path, "jsonl-seps", yaml_extra="loops:\n  job:\n    run: [echo]\n")
    raw_batch = '{"id":"r1","title":"One","text":"a\u2028b"}\n{"id":"r2","title":"Two","text":"c\u2029d"}\n'.encode()
    assert [it["id"] for it in records.parse_batch(raw_batch)[0]] == ["r1", "r2"]
    assert records.ingest(store, "feed", raw_batch)["added"] == 2
    mem_bytes = store.read("memories/feed.jsonl")
    assert b"\xe2\x80\xa8" not in mem_bytes
    assert b"\xe2\x80\xa9" not in mem_bytes

    store.write("memories/feed.forgotten", b"# comment\r\nr1\r\nfeed:r2\n", mode=0o600)
    assert records.forgotten_ids(store, "feed") == {"r1", "r2", "feed:r2"}

    assert (
        events.emit_output_events(
            store, "sensor", "loop.msg", '{"id":"m1","text":"a\u2028b\u2029c"}\n{"id":"m2","text":"ok"}\n'.encode()
        )
        == 2
    )
    st_dir = private_dir(store, ".bf", "state")
    raw_ev_file = st_dir.read(events.EVENTS_FILE)
    assert b"\xe2\x80\xa8" not in raw_ev_file
    assert b"\xe2\x80\xa9" not in raw_ev_file

    raw_events = (
        '{"seq":1,"id":"e1","time":"2026-12-01T00:00:00Z","kind":"k.a","source":"s","data":{"id":"d1","t":"x\u2028y"}}\n'
        '{"seq":2,"id":"e2","time":"2026-12-01T00:00:01Z","kind":"k.a","source":"s","data":{"id":"d2","t":"p\u2029q"}}\n'
    ).encode()
    st_dir.write(events.EVENTS_FILE, raw_events, mode=0o600)
    assert events.event_bounds(store) == (1, 2)
    assert events.latest_event_seq(store) == 2
    assert (
        events.read_events(store, after_seq=0)[1],
        [e["seq"] for e in events.read_events(store, after_seq=0)[0]],
    ) == (2, [1, 2])
    assert (
        events.read_events(store, after_seq=1)[1],
        [e["seq"] for e in events.read_events(store, after_seq=1)[0]],
    ) == (2, [2])
    assert events.append_event(store, "k.a", "s", {"id": "d2", "t": "dup"}, dedupe=True)[1] is True

    st_dir.write(events.EVENTS_FILE, raw_events.replace(b"\n", b"\r\n") + b'{"seq":3,"corrupt', mode=0o600)
    ev3, _ = events.append_event(store, "k.a", "s", {"id": "d3", "t": "healed\u2028ok"})
    assert ev3["seq"] == 3
    assert [e["seq"] for e in events.read_events(store, after_seq=0)[0]] == [1, 2, 3]
    healed_bytes = st_dir.read(events.EVENTS_FILE)
    assert b"healed\\nok" in healed_bytes
    assert b"healed\xe2\x80\xa8ok" not in healed_bytes

    def _ev_ln(seq: int, data: dict[str, Any], ts: str = "2026-12-01T00:00:00Z") -> str:
        return (
            json.dumps(
                {"seq": seq, "id": f"e{seq}", "time": ts, "kind": "k.a", "source": "s", "data": data},
                ensure_ascii=False,
            )
            + "\n"
        )

    pre_evs = "".join(_ev_ln(i, {"id": f"d{i}", "pad": "a" * 100}) for i in range(1, 5))
    tail_ev = _ev_ln(6, {"id": "d6", "pad": "b" * 65000}, "2026-12-01T00:00:01Z")
    pad2 = max(1, 65536 - len(tail_ev.encode()) - 5)
    ev5 = _ev_ln(5, {"id": "d5", "t": f"X\u2028{'c' * pad2}"})
    boundary_raw = (pre_evs + ev5 + tail_ev).encode("utf-8")
    sep_off = boundary_raw.index(b"\xe2\x80\xa8")
    assert sep_off < (len(boundary_raw) - 65536) < sep_off + 3
    st_dir.write(events.EVENTS_FILE, boundary_raw, mode=0o600)
    bwd_64k, latest_64k = events.read_events(store, after_seq=2)
    assert (latest_64k, [e["seq"] for e in bwd_64k]) == (6, [3, 4, 5, 6])
    assert "\u2028" in bwd_64k[2]["data"]["t"]
    assert events.append_event(store, "k.a", "s", {"id": "d5", "t": "dup"}, dedupe=True)[1] is True

    big_ev = _ev_ln(7, {"id": "d7", "blob": "z" * 140_000}, "2026-12-01T00:00:02Z").encode("utf-8")
    st_dir.write(events.EVENTS_FILE, boundary_raw + big_ev, mode=0o600)
    bwd_big, latest_big = events.read_events(store, after_seq=4)
    assert (latest_big, [e["seq"] for e in bwd_big]) == (7, [5, 6, 7])
    assert events.append_event(store, "k.a", "s", {"id": "d7"}, dedupe=True)[1] is True

    logs_dir = private_dir(store, "logs")
    logs_dir.write(
        "job.jsonl",
        '{"time":"2026-12-01T00:00:00Z","severity":"ERROR","message":"loop.failed","exit_code":1,"error":"bad\u2028line\u2029err"}\n'.encode(),
        mode=0o600,
    )
    log_res = logs.read_logs(store, "job")
    assert log_res["count"] == 1
    assert log_res["items"][0]["error"] == "bad\u2028line\u2029err"
    assert "bad\u2028line\u2029err" in status._log_error_fallback(store, "job")  # noqa: SLF001
    store.append_log("job", models.log_line("ok", severity="INFO"), max_lines=2)
    assert len(logs.read_logs(store, "job")["items"]) == 2
    crlf_seed = b"".join(
        f'{{"time":"2026-12-01T00:00:0{i}Z","severity":"INFO","message":"m{i}\u2028x","pad":"{"p" * 80}"}}\r\n\r\n'.encode()
        for i in range(5)
    )
    logs_dir.write("job.jsonl", crlf_seed, mode=0o600)
    store.append_log("job", models.log_line("final\u2029ok", severity="INFO"), max_lines=50, max_bytes=350)
    assert b"\r" not in logs_dir.read("job.jsonl")
    assert [it["message"] for it in logs.read_logs(store, "job")["items"]] == ["m4\u2028x", "final\u2029ok"]
    assert loop_exec._last_error_line('{"message":"boom\u2028sep"}\n') == "boom\u2028sep"  # noqa: SLF001
