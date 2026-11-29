"""Hermetic test environment and starter brain fixture."""

from __future__ import annotations

import json
import os
import time
from datetime import datetime
from pathlib import Path

import pytest

from bf import engine, records
from bf.storage import Store

ROOT = Path(__file__).resolve().parents[1]
OBJ_SCHEMA = (
    json.dumps(
        {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object", "additionalProperties": True}
    ).encode()
    + b"\n"
)


def pytest_configure() -> None:
    """Run every test in UTC on any host."""
    os.environ["TZ"] = "UTC"
    if hasattr(time, "tzset"):
        time.tzset()
    elif datetime.now().astimezone().utcoffset():
        pytest.exit("run the tests with TZ=UTC: this Python cannot change its timezone at runtime", returncode=4)


@pytest.fixture(autouse=True)
def isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_STATE_HOME", str(home / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "config"))
    monkeypatch.delenv("BF_BRAIN", raising=False)
    monkeypatch.chdir(tmp_path)
    for key in tuple(os.environ):
        if key.startswith("GIT_"):
            monkeypatch.delenv(key)


@pytest.fixture
def brain(tmp_path: Path) -> Store:
    """An initialized brain with one concept, one project note, and two sensor records."""
    root = tmp_path / "brain"
    engine.init_brain(root, name="fixture")
    store = Store(root)
    store.write("schemas/meetings.json", OBJ_SCHEMA)
    records.ingest(
        store,
        "meetings",
        json.dumps(
            [
                {
                    "id": "decision-1",
                    "title": "Preserve durable evidence",
                    "text": "The team chose offline JSONL retrieval.",
                    "created": "2026-08-31T12:00:00Z",
                    "updated": "2026-08-31T12:00:00Z",
                    "links": ["bf:///projects/offline.md"],
                },
                {
                    "id": "lunch",
                    "title": "Lunch plans",
                    "text": "Meet for lunch on Tuesday.",
                    "created": "2026-08-30T12:00:00Z",
                    "updated": "2026-08-30T12:00:00Z",
                },
            ]
        ).encode(),
    )
    store.write(
        "projects/offline.md",
        b"---\ntype: project\nstatus: active\ncreated: 2026-09-01\nupdated: 2026-09-01\ntags: [retention]\n---\n\n"
        b"# Offline retrieval\n\n"
        b"Keep stored reads offline. Decided in [the meeting](meetings:decision-1){rel=cites}.\n"
        b"{: #summary confidence=high}\n\n"
        b"## Decision {#decision owner=alice}\n\n"
        b"Provider retention cannot guarantee historical evidence, so the team keeps durable JSONL records.\n\n"
        b"## Next actions\n\n"
        b"- [ ] Publish the retention guide.\n",
    )
    engine.build(store)
    return store
