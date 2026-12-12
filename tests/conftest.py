"""Hermetic test environment, shared test helpers, and starter brain fixture."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

import pytest

from bf import cli, engine, index, records, watch
from bf.models import FORMAT
from bf.storage import Store

ROOT = Path(__file__).resolve().parents[1]
OBJ_SCHEMA = (
    json.dumps(
        {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object", "additionalProperties": True}
    ).encode()
    + b"\n"
)


def make_brain(tmp_path: Path, name: str = "demo", *, yaml_extra: str = "") -> Store:
    """Initialize a fresh brain at `tmp_path / name`, optionally appending `yaml_extra` to `bf.yaml`."""
    root = tmp_path / name
    engine.init_brain(root, name=name)
    store = Store(root)
    if yaml_extra:
        write_yaml(store, yaml_extra, name=name)
    return store


def write_yaml(store: Store, extra: str = "", *, name: str | None = None) -> None:
    """Overwrite `bf.yaml` in `store` with current `FORMAT`, `name`, and optional `extra` YAML."""
    store.write("bf.yaml", f"version: {FORMAT}\nname: {name or store.root.name}\n{extra}".encode())


def write_note(
    store: Store, rel: str, body: str = "", *, ntype: str = "guide", status: str = "stable", **meta: Any
) -> None:
    """Write a frontmatter Markdown note to `rel` in `store`."""
    fm = [f"type: {ntype}", f"status: {status}", *(f"{k}: {v}" for k, v in meta.items())]
    store.write(rel, ("---\n" + "\n".join(fm) + "\n---\n\n" + body).encode("utf-8"))


def ingest_rows(store: Store, source: str, rows: Sequence[dict[str, Any]], **kw: Any) -> dict[str, Any]:
    """Ingest a sequence of record dicts into `source`."""
    return records.ingest(store, source, json.dumps(list(rows)).encode(), **kw)


@contextmanager
def open_ro(store: Store) -> Generator[sqlite3.Connection]:
    """Open `store`'s read-only SQLite index, asserting it exists, and close on exit."""
    con = index.open_readonly(store)
    assert con is not None
    try:
        yield con
    finally:
        con.close()


@contextmanager
def running_watch(
    store: Store,
    *,
    fmt: Literal["auto", "live", "text", "jsonl"] = "jsonl",
    timeout: float = 6.0,
    result: dict[str, Any] | None = None,
) -> Generator[threading.Event]:
    """Run `watch.serve` in a background thread and stop/join cleanly on exit."""
    stop_ev = threading.Event()

    def _run() -> None:
        res = watch.serve(store, fmt=fmt, stop_event=stop_ev)
        if result is not None:
            result.update(res)

    wt = threading.Thread(target=_run, daemon=True)
    wt.start()
    try:
        yield stop_ev
    finally:
        stop_ev.set()
        wt.join(timeout=timeout)
        assert not wt.is_alive()


def load_jsonl(store: Store, path: str) -> list[dict[str, Any]]:
    """Decode every non-empty JSONL object from `path` in `store`."""
    return [json.loads(line) for line in store.read(path).decode().splitlines() if line.strip()]


def wait_until(pred: Callable[[], object], *, timeout: float = 3.0, step: float = 0.02) -> bool:
    """Poll `pred()` until truthy or `timeout` seconds elapse."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(step)
    return bool(pred())


class CliRunner:
    """Concise `cli.run` wrapper capturing stdout/stderr via `capsys`."""

    def __init__(self, capsys: pytest.CaptureFixture[str], brain: Path | str | None = None) -> None:
        self._capsys = capsys
        self._brain = str(brain) if brain is not None else None

    def bind(self, brain: Path | str) -> CliRunner:
        return CliRunner(self._capsys, brain)

    def call(self, argv: Sequence[str]) -> tuple[int, str, str]:
        full = [*argv, "--brain", self._brain] if self._brain is not None else list(argv)
        rc = cli.run(full)
        cap = self._capsys.readouterr()
        return rc, cap.out, cap.err

    def out_err(self, argv: Sequence[str], *, code: int = 0) -> tuple[str, str]:
        rc, out, err = self.call(argv)
        assert rc == code, f"expected rc={code}, got {rc}: stderr={err!r} stdout={out!r}"
        return out, err

    def text(self, argv: Sequence[str], *, code: int = 0) -> str:
        return self.out_err(argv, code=code)[0]

    def json(self, argv: Sequence[str], *, code: int = 0) -> dict[str, Any]:
        return dict(json.loads(self.text(argv, code=code)))

    def jsonl(self, argv: Sequence[str], *, code: int = 0) -> list[dict[str, Any]]:
        return [json.loads(ln) for ln in self.text(argv, code=code).splitlines() if ln.strip()]

    def fail(self, argv: Sequence[str], *, code: int = 2) -> str:
        return self.out_err(argv, code=code)[1]


@pytest.fixture
def run_cli(capsys: pytest.CaptureFixture[str]) -> CliRunner:
    return CliRunner(capsys)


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
    store = make_brain(tmp_path, "fixture")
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
