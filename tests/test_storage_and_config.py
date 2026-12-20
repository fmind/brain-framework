"""Tests for models, confined O_NOFOLLOW storage, stdlib cron, YAML 1.2 parsing, and brain selection."""

from __future__ import annotations

import fcntl
import importlib.util
import json
import os
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from types import MappingProxyType
from typing import Any
from zoneinfo import ZoneInfo

import pytest
import yaml
from tests.conftest import CliRunner, make_brain

from bf import config, cron, engine, models, proc, reader, refs, render_read, storage, verify, yaml_io
from bf.models import FORMAT, NOTES_FILE, BusyError, Error, FormatError
from bf.storage import Store, expand, private_dir, relative, tail_lines, try_unlink_loop_lock, writer


def test_models_sanitization_json_and_dates() -> None:
    assert models.clean("hello") == "hello"
    for bad in ("", "   ", "line\nbreak", "bell\x07"):
        with pytest.raises(Error, match="nonempty and contain no control"):
            models.clean(bad)

    assert models.clean_text("line 1\n\tline 2\r\n") == "line 1\n\tline 2\r\n"
    with pytest.raises(Error, match="forbidden control"):
        models.clean_text("bad\x00byte")

    assert models.FORMAT == 23
    assert not models.invisible("plain-ascii")
    assert not models.invisible("éàü")
    assert models.invisible("bidir\u202eattack")
    assert models.invisible("tag\U000e0041char")
    assert models.invisible("vs\ufe0fchar")
    assert "\\u001b" in models.printable("esc\x1b[31m")
    assert b"\\u202e" in models.terminal({"msg": "rtl\u202e"})
    assert models.terminal({"msg": "ok"}) == b'{"msg":"ok"}\n'
    line = models.log_line("evt.ok", severity="warn", time_iso="2026-11-15T10:00:00Z", drop=None, msg="rtl\u202e")
    assert line.endswith(b"\n")
    assert b"\\u202e" in line
    log_obj = json.loads(line)
    assert log_obj == {"time": "2026-11-15T10:00:00Z", "severity": "WARN", "message": "evt.ok", "msg": "rtl\u202e"}
    assert "drop" not in log_obj

    with pytest.raises(Error, match="finite UTF-8"):
        models.encode({"bad": float("nan")})
    with pytest.raises(Error, match="duplicate key"):
        models.decode('{"a": 1, "a": 2}')
    with pytest.raises(Error, match="must be finite"):
        models.decode('{"a": NaN}')
    assert models.decode('{"a": 1, "a": 2}', check_duplicates=False) == {"a": 2}
    redacted = models.redact_secrets(
        "Bearer tok_12345678 ya29.a0AfH6SMC_secret_token DB_PASSWORD=pw1 GOOGLE_CLIENT_SECRET=cs1 "
        'AWS_SECRET_ACCESS_KEY=ak1 MY_API_KEY=mk1 "db_password": "pw2" exact_custom_secret_value',
        secrets=("exact_custom_secret_value", "short"),
    )
    for leaked in ("ya29.", "pw1", "cs1", "ak1", "mk1", "pw2", "exact_custom_secret_value"):
        assert leaked not in redacted
    assert redacted.startswith("[REDACTED] [REDACTED]")
    with pytest.raises(Error, match="invalid JSON"):
        models.decode("{broken")

    assert models.normalize_date("2026-11-15") == "2026-11-15"
    for bad_date in ("2026-2-3", "2026-02-29", "0001-01-01", "9999-12-31", "not-a-date"):
        with pytest.raises(Error, match="YYYY-MM-DD"):
            models.normalize_date(bad_date)

    assert models.normalize_time("2026-11-15T10:30:00+02:00") == "2026-11-15T08:30:00Z"
    with pytest.raises(Error, match="ISO 8601"):
        models.normalize_time("nope")
    with pytest.raises(Error, match="timezone offset or Z"):
        models.normalize_time("2026-11-15T10:30:00")
    with pytest.raises(Error, match="outside the supported UTC range"):
        models.normalize_time("0001-01-01T01:00:00+05:00")

    fixed = datetime(2026, 11, 15, 12, 0, tzinfo=timezone(timedelta(hours=2)))
    assert models.now_utc(fixed) == "2026-11-15T10:00:00Z"
    assert models.now_utc().endswith("Z")

    assert models.failure(Error("safe msg")) == "safe msg"
    assert "not valid UTF-8" in models.failure(UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad"))
    assert "locale must use UTF-8" in models.failure(UnicodeEncodeError("utf-8", "\ud800", 0, 1, "surrogate"))
    assert "Permission denied" in models.failure(PermissionError(13, "Permission denied"))
    assert models.failure(OSError()).startswith("inaccessible file")
    assert models.failure(RuntimeError("secret")) == "unexpected failure"

    assert models.parse_duration("30s") == 30
    assert models.parse_duration("0", allow_zero=True) == 0
    assert models.parse_duration(0, allow_zero=True) == 0
    assert models.parse_duration("15m") == 900
    assert models.parse_duration("1h30m") == 5400
    assert models.parse_duration("2h") == 7200
    assert models.parse_duration("1d") == 86400
    assert models.parse_duration("1w") == 604800
    assert models.clean_env("") == ""
    assert models.clean_env("ok-value") == "ok-value"
    with pytest.raises(Error, match="no control characters"):
        models.clean_env("bad\nline")
    for bad_dur in (True, 0, 30, -5, float("nan"), float("inf"), "bad", "0s", "150ms", [], "999y", "30s\n"):
        with pytest.raises(Error):
            models.parse_duration(bad_dur)


def test_stdlib_cron_parsing_macros_and_dst() -> None:
    assert cron.is_valid_cron("0 8 * * *")
    assert cron.is_valid_cron("*/15 9-17 * * mon-fri")
    assert cron.is_valid_cron("@daily")
    assert cron.is_valid_cron("@hourly")
    assert cron.is_valid_cron("@weekly")
    assert cron.is_valid_cron("@monthly")
    assert cron.is_valid_cron("@yearly")
    assert cron.is_valid_cron("0 0 1 jan,jun 5-7")
    assert cron.is_valid_cron("0 0 1 1 7")
    for bad_c in ("not a cron", "0 0 31 2 *", "60 * * * *", "* 24 * * *", "*/0 * * * *", "5-2 * * * *", "0 0 * * 8"):
        assert not cron.is_valid_cron(bad_c)

    t_ref = datetime(2026, 11, 15, 7, 30, tzinfo=UTC)
    assert cron.next_cron("0 8 * * *", t_ref) == datetime(2026, 11, 15, 8, 0, tzinfo=UTC)
    assert cron.prev_cron("0 8 * * *", t_ref) == datetime(2026, 11, 14, 8, 0, tzinfo=UTC)

    # DST spring-forward: Europe/Paris 2026-03-29 skips 02:00 (01:00Z).
    paris = ZoneInfo("Europe/Paris")
    pre_dst = datetime(2026, 3, 29, 0, 59, tzinfo=UTC).astimezone(paris)
    assert cron.prev_cron("0 2 * * *", pre_dst).astimezone(UTC) == datetime(2026, 3, 28, 1, 0, tzinfo=UTC)
    post_dst = datetime(2026, 3, 29, 1, 5, tzinfo=UTC).astimezone(paris)
    assert cron.prev_cron("0 2 * * *", post_dst).astimezone(UTC) == datetime(2026, 3, 29, 1, 0, tzinfo=UTC)

    # DST fall-back: America/New_York 2026-11-01 repeats 01:00 (05:00Z and 06:00Z).
    ny = ZoneInfo("America/New_York")
    mid_edt = datetime(2026, 11, 1, 5, 30, tzinfo=UTC).astimezone(ny)
    assert cron.next_cron("0 * * * *", mid_edt).astimezone(UTC) == datetime(2026, 11, 1, 6, 0, tzinfo=UTC)
    mid_est = datetime(2026, 11, 1, 6, 15, tzinfo=UTC).astimezone(ny)
    assert cron.prev_cron("0 * * * *", mid_est).astimezone(UTC) == datetime(2026, 11, 1, 6, 0, tzinfo=UTC)


def test_check_version_rejects_missing_bool_and_wrong_versions() -> None:
    models.check_version({"version": models.FORMAT}, "bf.yaml")
    with pytest.raises(FormatError, match="has no version"):
        models.check_version({}, "bf.yaml")
    for legacy in (11, 13, 14, 15, 16, 17, 18):
        with pytest.raises(FormatError, match=rf"declares version {legacy}"):
            models.check_version({"version": legacy}, "bf.yaml")
    with pytest.raises(FormatError, match="declares an invalid version"):
        models.check_version({"version": True}, "bf.yaml")
    with pytest.raises(FormatError, match="declares an invalid version"):
        models.check_version({"version": 5000}, "bf.yaml")


def test_store_containment_symlinks_special_files_and_locks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(Error, match="does not exist"):
        Store(tmp_path / "missing")
    regular = tmp_path / "file.txt"
    regular.write_text("hi")
    with pytest.raises(Error, match="must be a directory"):
        Store(regular)

    for bad_rel in ("", "/abs", "a/../b", "a/./b", "a//b", "a\\b", "a\x00b"):
        with pytest.raises(Error, match="normalized brain-relative path"):
            relative(bad_rel)

    root = tmp_path / "store"
    root.mkdir()
    store = Store(root)
    store.write("notes/a.txt", b"alpha", durable=False)
    assert store.is_dir("notes")
    assert not store.is_dir("notes/a.txt")
    assert not store.is_dir("notes/missing")
    assert store.exists("notes/a.txt")
    assert not store.exists("notes/missing.txt")
    assert store.read("notes/a.txt") == b"alpha"
    with pytest.raises(Error, match="exceeds 3 bytes"):
        store.read("notes/a.txt", limit=3)

    big_ln = b"{" + (b"x" * 70_000) + b"}\n{" + (b"y" * 70_000) + b"}\n"
    store.write("notes/biglines.jsonl", big_ln, durable=False)
    got_lines = list(store.iter_lines("notes/biglines.jsonl"))
    assert len(got_lines) == 2
    assert b"".join(got_lines) == big_ln
    store.delete("notes/biglines.jsonl", durable=False)

    with pytest.raises(Error, match="expected a directory, found a file"):
        store.read("notes/a.txt/child")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret")
    (root / "linked-dir").symlink_to(outside)
    with pytest.raises(Error, match="symlinks and special files are not followed"):
        store.read("linked-dir/secret.txt")

    (root / "notes" / "sym.txt").symlink_to(outside / "secret.txt")
    assert not store.exists("notes/sym.txt")
    with pytest.raises(Error, match="symlinks are not followed"):
        store.read("notes/sym.txt")
    with pytest.raises(Error, match="refusing to replace a non-regular file"):
        store.write("notes/sym.txt", b"overwrite")
    with pytest.raises(Error, match="refusing to delete a non-regular file"):
        store.delete("notes/sym.txt")

    fifo = root / "notes" / "pipe.fifo"
    os.mkfifo(fifo)
    with pytest.raises(Error, match="expected a regular file"):
        store.read("notes/pipe.fifo")
    (root / "notes" / ".write-0123456789abcdef0123456789abcdef").write_text("tmp")
    (root / "notes" / "bad\\slash.txt").write_text("backslash")

    with pytest.raises(Error):
        store.subdirs("notes")
    skipped: list[str] = []
    sub_d, listed = store.subdirs("notes", skipped=skipped)
    assert sub_d == []
    assert listed == ["notes/a.txt"]
    assert len(skipped) == 3

    assert store.subdirs("nonexistent", skipped=[]) == ([], [])
    skipped_top: list[str] = []
    assert store.subdirs("linked-dir", skipped=skipped_top) == ([], [])
    assert skipped_top
    assert "symlinks" in skipped_top[0]
    (root / "plain-file").write_text("x")
    skipped_file: list[str] = []
    assert store.subdirs("plain-file", skipped=skipped_file) == ([], [])
    assert skipped_file
    assert "expected a directory" in skipped_file[0]

    store.delete("notes/a.txt", durable=False)
    assert not store.exists("notes/a.txt")
    store.sync_dirs([])
    store.sync_dirs(["notes"])

    store.write("many/f1.txt", b"1", durable=False)
    store.write("many/f2.txt", b"2", durable=False)
    store.sync_dirs(["many", "many", ""])
    with pytest.raises(Error, match="symlinks and special files"):
        store.sync_dirs(["linked-dir"])
    with pytest.raises(Error, match="expected a directory, found a file"):
        store.sync_dirs(["plain-file"])
    with pytest.raises(Error, match="normalized brain-relative path"):
        store.sync_dirs(["../escape"])
    with pytest.raises(FileNotFoundError):
        store.sync_dirs(["missing-dir"])
    monkeypatch.setattr("bf.storage.MAX_FILES", 1)
    with pytest.raises(Error, match="1-entry scan limit"):
        store.subdirs("many")
    monkeypatch.setattr("bf.storage.MAX_FILES", 100_000)

    with pytest.raises(Error, match="invalid private state path"):
        private_dir(store, "../escape")
    bf_dir = private_dir(store)
    assert bf_dir.root == root / ".bf"
    bf_dir.write("sub/nested/file.txt", b"ok", mode=0o600)
    assert oct((root / ".bf" / "sub").stat().st_mode & 0o777) == "0o700"
    bf_dir.delete_tree("sub")
    assert not (root / ".bf" / "sub").exists()
    with pytest.raises(Error, match="restricted to private stores"):
        store.delete_tree("many")

    (root / ".bf").chmod(0o755)
    with pytest.raises(Error, match="mode 700"):
        private_dir(store)
    (root / ".bf").chmod(0o700)

    (root / "bad-state").symlink_to(outside)
    with pytest.raises(Error, match="real directory without symlinks"):
        private_dir(store, "bad-state")
    (root / "bad-state").unlink()
    (root / "bad-state").mkdir(mode=0o755)
    (root / "bad-state").chmod(0o755)
    with pytest.raises(Error, match="bad-state must be owned by you with mode 700"):
        private_dir(store, "bad-state")
    with monkeypatch.context() as mp:
        mp.setattr(os, "geteuid", lambda: os.getuid() + 1)
        with pytest.raises(Error, match="owned by you with mode 700"):
            private_dir(store)

    with writer(store, wait=0.1):
        lock_file = root / ".bf" / "write.lock"
        assert lock_file.is_file()
    lock_fd = os.open(root / ".bf" / "write.lock", os.O_RDWR)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(BusyError, match="another writer is active"), writer(store, wait=0.06):
            pass
    finally:
        os.close(lock_fd)

    assert expand(Path("~/sub")).is_absolute()
    monkeypatch.delenv("HOME")
    monkeypatch.setattr(Path, "expanduser", lambda _self: (_ for _ in ()).throw(RuntimeError("no home")))
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: (_ for _ in ()).throw(RuntimeError("no home"))))
    with pytest.raises(Error, match="set HOME"):
        expand(Path("~/x"))
    with pytest.raises(Error, match="check the user name"):
        expand(Path("~nosuchuser/x"))


def test_yaml_object_and_brain_selection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    parsed = yaml_io.yaml_object(b"oct: 0o10\nhex: 0x10\ndec: 42\ndate: 2026-11-15\nmixed: TrUe\nempty:\n")
    assert parsed == {"oct": 8, "hex": 16, "dec": 42, "date": "2026-11-15", "mixed": "TrUe", "empty": None}
    assert yaml_io.yaml_object(b"") == {}

    # Pure-Python SafeLoader fallback for builds without CSafeLoader (e.g. Python 3.15+).
    with monkeypatch.context() as mp:
        mp.setattr(yaml, "CSafeLoader", None)
        yaml_io._strict_loader.cache_clear()  # noqa: SLF001
        try:
            assert yaml_io.yaml_object(b"a: 1\nflag: on\n") == {"a": 1, "flag": "on"}
            with pytest.raises(Error, match="anchors and aliases"):
                yaml_io.yaml_object(b"a: &anc 1\nb: *anc\n")
        finally:
            yaml_io._strict_loader.cache_clear()  # noqa: SLF001

    for payload, match in (
        (b"x" * ((1 << 20) + 1), "exceeds 1 MiB"),
        (b"\xff\xfe", "not UTF-8"),
        (b"a: &anchor 1\nb: *anchor\n", "anchors and aliases"),
        (b"a: 1\na: 2\n", "unique strings"),
        (b"1: int-key\n", "unique strings"),
        (b"- item\n", "one mapping"),
        (b"a: [unclosed\n", "invalid YAML"),
        (b"deep: " + b"[" * 35 + b"]" * 35, "structure exceeds"),
    ):
        with pytest.raises(Error, match=match):
            yaml_io.yaml_object(payload, "test.yaml")

    monkeypatch.delenv("BF_BRAIN", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "empty-home"))
    monkeypatch.chdir(tmp_path)
    with pytest.raises(Error, match="no brain selected"):
        config.select()

    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    with pytest.raises(Error, match=r"has no bf\.yaml"):
        config.select(str(empty_dir))
    with pytest.raises(Error, match=r"bf\.yaml is missing"):
        config.load(Store(empty_dir))

    b1 = tmp_path / "b1"
    b1.mkdir()
    sib_path = tmp_path / "sib"
    (b1 / "bf.yaml").write_text(f"version: {models.FORMAT}\nname: alpha\nbrains:\n  sib: {sib_path}\n")
    b2 = tmp_path / "b2"
    (b2 / "projects").mkdir(parents=True)
    (b2 / "bf.yaml").write_text(f"version: {models.FORMAT}\nname: beta\n")

    cfg1 = config.load(Store(b1))
    assert cfg1 == config.Config(name="alpha", brains={"sib": str(sib_path)})
    assert config.load(Store(b1)) is cfg1

    bad_b = tmp_path / "bad"
    bad_b.mkdir()
    (bad_b / "bf.yaml").write_text(f"version: {models.FORMAT}\nname: Bad_Upper\n")
    with pytest.raises(Error, match=r"bf\.yaml: name"):
        config.load(Store(bad_b))

    monkeypatch.chdir(b2 / "projects")
    assert config.inside_brain() is not None
    assert config.load(config.select()).name == "beta"
    monkeypatch.setenv("BF_BRAIN", str(b1))
    # Enclosing bf.yaml beats ambient BF_BRAIN unless BF_VIEW locks resolution to BF_BRAIN.
    assert config.load(config.select()).name == "beta"
    assert config.load(config.select(str(b1))).name == "alpha"
    monkeypatch.setenv("BF_VIEW", "ops")
    assert config.load(config.select()).name == "alpha"
    monkeypatch.delenv("BF_VIEW")
    monkeypatch.chdir(tmp_path)
    assert config.inside_brain() is None
    assert config.load(config.select()).name == "alpha"
    monkeypatch.setenv("BF_BRAIN", str(tmp_path / "missing-brain"))
    with pytest.raises(Error, match="does not exist"):
        config.select()
    monkeypatch.delenv("BF_BRAIN")
    home_brain = tmp_path / "empty-home" / "brain"
    home_brain.mkdir(parents=True)
    (home_brain / "bf.yaml").write_text(f"version: {models.FORMAT}\nname: homebrain\n")
    assert config.load(config.select()).name == "homebrain"
    assert config.load(config.select(str(b2))).name == "beta"

    sib_path.mkdir()
    (sib_path / "bf.yaml").write_text(f"version: {models.FORMAT}\nname: sib\n")
    s1 = Store(b1)
    assert config.resolve_brain(s1, cfg1, "").root == b1.resolve()
    assert config.resolve_brain(s1, cfg1, "alpha").root == b1.resolve()
    assert config.resolve_brain(s1, cfg1, "sib").root == sib_path.resolve()
    with pytest.raises(Error, match=r"not declared in bf\.yaml brains:"):
        config.resolve_brain(s1, cfg1, "b2")
    with pytest.raises(Error, match=r"not declared in bf\.yaml brains:"):
        config.resolve_brain(s1, cfg1, "nonexistent-brain")

    rich_b = tmp_path / "rich"
    rich_b.mkdir()
    (rich_b / "bf.yaml").write_text(
        f"version: {models.FORMAT}\nname: rich\ndescription: Rich test brain.\n"
        "timezone: Europe/Paris\nconcurrency: 8\n"
        "sources:\n  agent-telemetry:\n    search: exclude\n"
        "env:\n  GWS_DIR: /var/lib/gws\n  EMPTY_VAR: ''\n"
        "loops:\n"
        "  sync:\n"
        "    description: Sync records.\n"
        "    window:\n      backfill: 2d\n      overlap: 5m\n"
        "    when:\n      - 10m\n      - event: records.ingested\n"
        "    run: [echo, base, hi]\n"
        "    ingest:\n      mode: snapshot\n      schema: custom-schema\n"
        "    timeout: 2m\n"
        "    env:\n      EXTRA_VAR: custom\n"
        "    env_from: [GH_TOKEN, LOCAL_SECRET]\n"
        "  digest:\n"
        "    window:\n      backfill: 1w\n      overlap: 5m\n"
        "    when:\n"
        "      - 1h\n"
        "      - cron: '0 8 * * *'\n        backfill: 2d\n        overlap: 10m\n"
        "      - event:\n"
        "          kind: loop.message\n"
        "          source: chat\n"
        "          where:\n"
        "            data.direct: true\n"
        "            data.channel: {in: [ops, eng]}\n"
        "            data.topic: {prefix: inc-}\n"
        "            data.note: {exists: true}\n"
        "    run: [claude, -p, prompts/digest.md]\n"
        "    emit: loop.event\n"
        "  short-ing:\n    run: [echo, '[]']\n    ingest: upsert\n"
        "  short-snap:\n    mode: cycle\n    run: [echo, '[]']\n    ingest: snapshot\n"
        "  chat:\n    mode: daemon\n    run: [echo, listen]\n    emit: loop.message\n"
        "  daemon:\n    mode: daemon\n    run: [echo, serve]\n"
        "  conv-only:\n    when: 15m\n"
        "  bare-manual:\n"
        "  spaced-cron:\n    when: '0  8   * * *'\n"
    )
    rich_store = Store(rich_b)
    rich_cfg = config.load(rich_store)
    assert rich_cfg.description == "Rich test brain."
    assert rich_cfg.timezone == "Europe/Paris"
    assert rich_cfg.concurrency == 8
    assert rich_cfg.search_exclude == ("agent-telemetry",)
    assert rich_cfg.env == {"GWS_DIR": "/var/lib/gws", "EMPTY_VAR": ""}
    assert rich_cfg.loops["sync"].description == "Sync records."
    assert rich_cfg.loops["sync"].run == ("echo", "base", "hi")
    assert rich_cfg.loops["sync"].schedules[0].every == 600
    assert rich_cfg.loops["sync"].events == (config.EventMatch(kind="records.ingested"),)
    assert rich_cfg.loops["sync"].env_from == ("GH_TOKEN", "LOCAL_SECRET")
    assert [(s.every, s.cron, s.backfill, s.overlap) for s in rich_cfg.loops["digest"].schedules] == [
        (3600, "", None, None),
        (None, "0 8 * * *", 172_800, 600),
    ]
    assert rich_cfg.loops["digest"].emit == "loop.event"
    assert rich_cfg.loops["sync"].backfill == 172_800
    assert rich_cfg.loops["sync"].overlap == 300
    assert rich_cfg.loops["sync"].timeout == 120
    assert (
        rich_cfg.loops["sync"].ingest,
        rich_cfg.loops["sync"].ingest_mode,
        rich_cfg.loops["sync"].schema_name,
    ) == (
        "sync",
        "snapshot",
        "custom-schema",
    )
    assert rich_cfg.loops["sync"].env == {"EXTRA_VAR": "custom"}
    assert (rich_cfg.loops["short-ing"].ingest, rich_cfg.loops["short-ing"].ingest_mode) == ("short-ing", "upsert")
    assert (
        rich_cfg.loops["short-snap"].mode,
        rich_cfg.loops["short-snap"].ingest,
        rich_cfg.loops["short-snap"].ingest_mode,
    ) == (
        "cycle",
        "short-snap",
        "snapshot",
    )
    assert rich_cfg.loops["chat"].mode == "daemon"
    assert rich_cfg.loops["chat"].emit == "loop.message"
    assert rich_cfg.loops["daemon"].mode == "daemon"
    assert rich_cfg.loops["daemon"].emit == ""
    assert rich_cfg.loops["conv-only"].run == ()
    assert rich_cfg.loops["conv-only"].timeout == 300
    assert rich_cfg.loops["bare-manual"].run == ()
    assert rich_cfg.loops["bare-manual"].schedules == ()
    assert rich_cfg.loops["bare-manual"].events == ()
    assert rich_cfg.loops["bare-manual"].enabled is True
    assert rich_cfg.loops["spaced-cron"].schedules[0].cron == "0 8 * * *"
    assert rich_cfg.loops["spaced-cron"].schedules[0].raw == "cron:0 8 * * *"

    assert config.load_dotenv(rich_store) == {}
    rich_store.write(
        ".env",
        b"# local overrides\n\nexport API_TOKEN = 'lit\"quote' # single-quote comment\n"
        b'QUOTED="a\\"b\\\\c" # double-quote comment\n'
        b'SLASH="trailing\\\\"\n'
        b"PLAIN=val # inline comment\nEMPTY=\n",
        mode=0o600,
    )
    assert config.load_dotenv(rich_store) == {
        "API_TOKEN": 'lit"quote',
        "QUOTED": 'a"b\\c',
        "SLASH": "trailing\\",
        "PLAIN": "val",
        "EMPTY": "",
    }
    rich_store.write(".env", b"PLAIN=val\n", mode=0o644)
    with pytest.raises(Error, match="mode 600"):
        config.load_dotenv(rich_store)
    for bad_env_bytes, env_err in (
        (b"\xff\xfe", "not valid UTF-8"),
        (b"NO_EQUALS\n", "invalid environment assignment"),
        (b"1BAD=val\n", "invalid environment assignment"),
        (b"BF_BRAIN=/evil\n", "cannot override reserved or protected"),
        (b"LD_PRELOAD=/evil.so\n", "cannot override reserved or protected"),
        (b"PYTHONSTARTUP=/evil.py\n", "cannot override reserved or protected"),
        (b'UNCLOSED="abc\n', "unclosed quote"),
        (b'ESCAPED_END="abc\\"\n', "unclosed quote"),
        (b'MID_QUOTE="a" "b"\n', "unclosed quote"),
        (b"SINGLE_MID='a' 'b'\n", "unclosed quote"),
    ):
        rich_store.write(".env", bad_env_bytes, mode=0o600)
        with pytest.raises(Error, match=env_err):
            config.load_dotenv(rich_store)

    bad_cfg_dir = tmp_path / "bad-cfg"
    bad_cfg_dir.mkdir()
    bad_cfg = Store(bad_cfg_dir)
    for extra, err_match in (
        ("timezone: Not/AZone\n", "unknown IANA timezone"),
        ("defaults:\n  timeout: 5m\n", "unknown property 'defaults'"),
        ("templates:\n  s:\n    run: [echo]\n", "unknown property 'templates'"),
        ("watch:\n  interval: 1s\n", "watch: unknown property 'interval'"),
        ("loops:\n  l1:\n    when: 'not a cron'\n    run: [echo]\n", "failed schema rule anyOf"),
        ("loops:\n  l1:\n    when: 60\n    run: [echo]\n", "failed schema rule anyOf"),
        ("loops:\n  l1:\n    on:\n      schedules: 5m\n    run: [echo]\n", "unknown property 'on'"),
        ("loops:\n  l1:\n    when:\n      kind: records.ingested\n    run: [echo]\n", "unknown property 'kind'"),
        ("loops:\n  l1:\n    run: [echo]\n    ingest:\n      target: usages\n", "unknown property 'target'"),
        ("loops:\n  l1:\n    run: [echo]\n    ingest:\n      source: concepts\n", "unknown property 'source'"),
        ("loops:\n  concepts:\n    run: [echo]\n    ingest: upsert\n", "reserved"),
        ("notes: [wiki]\n", "unknown property 'notes'"),
        ("loops:\n  l1:\n    run: [echo]\n    ingest: upsert\n    emit: loop.event\n", "conflicting properties"),
        ("loops:\n  l1:\n    when: daemon\n    run: [echo]\n", "failed schema rule"),
        ("loops:\n  l1:\n    mode: worker\n    run: [echo]\n", "must be one of"),
        ("loops:\n  l1:\n    mode: [daemon]\n    run: [echo]\n", "expected type|must be"),
        (
            "loops:\n  l1:\n    mode: daemon\n    window:\n      backfill: 1h\n    run: [echo]\n",
            "loops.l1.window: property is forbidden",
        ),
        (
            "loops:\n  l1:\n    mode: daemon\n    ingest: upsert\n    run: [echo]\n",
            "loops.l1.ingest: property is forbidden",
        ),
        (
            "loops:\n  l1:\n    mode: daemon\n    timeout: 1m\n    run: [echo]\n",
            "loops.l1.timeout: property is forbidden",
        ),
        ("loops:\n  l1:\n    window: {}\n    run: [echo]\n", "violates minProperties 1"),
        ("loops:\n  logs:\n    run: [echo]\n    ingest: upsert\n", "reserved"),
        ("env:\n  BF_BRAIN: /x\n", "cannot override reserved or protected"),
        ("env:\n  LD_PRELOAD: /evil.so\n", "cannot override reserved or protected"),
        ("env:\n  PYTHONPATH: /evil\n", "cannot override reserved or protected"),
        ("env:\n  PATH: /evil\n", "cannot override reserved or protected"),
        ("env:\n  PYTHONSTARTUP: /tmp/x\n", "protected environment"),
        ("env:\n  CURL_HOME: /tmp/x\n", "protected environment"),
        ("env_from: [GH_TOKEN]\n", "unknown property 'env_from'"),
        ("loops:\n  l1:\n    run: [echo]\n    env_from: [LD_PRELOAD]\n", "cannot allowlist reserved or protected"),
        ("loops:\n  l1:\n    run: [echo]\n    env_from: [PATH]\n", "protected variable"),
        ("loops:\n  l1:\n    run: [echo]\n    env_from: [OPENSSL_CONF]\n", "protected variable"),
        ("loops:\n  l1:\n    run: [echo]\n    env_from: [SSLKEYLOGFILE]\n", "protected variable"),
        ("loops:\n  l1:\n    run: [echo]\n    env_from: [BF_CUSTOM]\n", "protected variable"),
        ("loops:\n  clients:\n    run: [echo]\n    ingest: upsert\n", "reserved"),
        ("loops:\n  prompts:\n    run: [echo]\n    ingest: upsert\n", "reserved"),
        ("search:\n  exclude: [feed]\n", "unknown property 'search'"),
        ("sources:\n  concepts: {}\n", "reserved|failed schema"),
        ("concurrency: 0\n", "violates minimum 1"),
        ("concurrency: 64\n", "violates maximum 32"),
        ("concurrency: {}\n", "violates minProperties 1"),
        ("concurrency: 4\nloops:\n  a:\n    pool: agents\n    run: [echo]\n", "unknown concurrency pool 'agents'"),
        (
            "concurrency:\n  agents: 2\nloops:\n  d:\n    mode: daemon\n    pool: agents\n    run: [echo]\n",
            "loops.d.pool: property is forbidden",
        ),
        (
            "loops:\n  a:\n    when:\n      - event: x.y\n        debounce: 2h\n    run: [echo]\n",
            "must be between 1s and 3600s",
        ),
        ("loops:\n  l1:\n    when: '0 0 31 2 *'\n    run: [echo]\n", "duration .*, @macro, or 5-field cron"),
        ('brains:\n  sib: "/tmp/\\u0007bad"\n', "no control characters"),
        ('description: "bad\\u0000desc"\n', "forbidden control"),
        ("loops:\n  l1:\n    when:\n      - 30m\n      - 1800s\n    run: [echo]\n", "duplicate schedule trigger"),
        (
            "loops:\n  l1:\n    when:\n      - '0 8 * * *'\n      - '0  8   * * *'\n    run: [echo]\n",
            "duplicate schedule trigger",
        ),
        ("loops:\n  l1:\n    when: []\n    run: [echo]\n", "violates minItems 1"),
        ("loops:\n  l1:\n    window:\n      backfill: 0s\n    run: [echo]\n", "failed schema rule|must be"),
        ("loops:\n  l1:\n    run: [echo, '{{unknown}}']\n", "unknown placeholder"),
        ("loops:\n  l1:\n    run: [echo, '{{trigger}}']\n", "unknown placeholder"),
        ("loops:\n  l1:\n    run: [echo, '{{run}}']\n", "unknown placeholder"),
        ("loops:\n  l1:\n    run: ['{{brain}}/sensors/s.py']\n", "placeholders are not allowed in executable name"),
        (
            'loops:\n  a:\n    when:\n      event:\n        kind: a.b\n        where:\n          data.x: "bad\\x00val"\n    run: [echo]\n',
            "forbidden control",
        ),
    ):
        bad_cfg.write("bf.yaml", f"version: {models.FORMAT}\nname: badcfg\n{extra}".encode())
        with pytest.raises(Error, match=err_match):
            config.load(bad_cfg)

    bad_env_dir = tmp_path / "bad-dotenv-key"
    bad_env_dir.mkdir()
    bad_lhs = "https://alice:" + "marker_pw" + "@example.test/?a"
    (bad_env_dir / ".env").write_text(f'{bad_lhs}="unclosed\n')
    (bad_env_dir / ".env").chmod(0o600)
    with pytest.raises(Error, match="invalid environment assignment") as env_exc:
        config.load_dotenv(Store(bad_env_dir))
    assert "marker_pw" not in str(env_exc.value)

    sym_brain = tmp_path / "sym-brain"
    sym_brain.mkdir()
    (sym_brain / "bf.yaml").symlink_to(b1 / "bf.yaml")
    monkeypatch.delenv("BF_BRAIN", raising=False)
    monkeypatch.chdir(sym_brain)
    assert config.inside_brain() is None
    with pytest.raises(Error, match="must be a regular file"):
        config.select(str(sym_brain))

    log_store = Store(b1)
    log_store.append_log("stream", b'{"n":1}')
    ino_first = (b1 / "logs" / "stream.jsonl").stat().st_ino
    log_store.append_log("stream", b'{"n":2}')
    assert (b1 / "logs" / "stream.jsonl").stat().st_ino == ino_first
    assert [ln.decode() for ln in log_store.read("logs/stream.jsonl").splitlines()] == ['{"n":1}', '{"n":2}']
    log_store.append_log("sample", b'{"msg":"one"}', max_lines=2, max_bytes=80)
    ino_sample = (b1 / "logs" / "sample.jsonl").stat().st_ino
    log_store.append_log("sample", b'{"msg":"two"}', max_lines=2, max_bytes=80)
    assert (b1 / "logs" / "sample.jsonl").stat().st_ino == ino_sample
    log_store.append_log("sample", b'{"msg":"three"}', max_lines=2, max_bytes=80)
    assert oct((b1 / "logs").stat().st_mode & 0o777) == "0o700"
    assert oct((b1 / "logs" / "sample.jsonl").stat().st_mode & 0o777) == "0o600"
    assert [ln.decode() for ln in log_store.read("logs/sample.jsonl").splitlines()] == [
        '{"msg":"two"}',
        '{"msg":"three"}',
    ]
    log_store.write("logs/big.jsonl", b"".join(f'{{"n":{i}}}\n'.encode() for i in range(40)), mode=0o600)
    log_store.append_log("big", b'{"n":40}', max_lines=5, max_bytes=80)
    big_bytes = log_store.read("logs/big.jsonl")
    assert len(big_bytes) <= 80
    assert big_bytes.endswith(b'{"n":40}\n')
    exact_entry = b'{"msg":"012345678901234567890123"}\n'
    log_store.append_log("sample", exact_entry, max_lines=5, max_bytes=35)
    assert log_store.read("logs/sample.jsonl") == exact_entry

    for i in range(26):
        storage._LOG_APPENDS.clear()  # noqa: SLF001 - simulate fresh CLI invocation per append
        log_store.append_log("multi", f'{{"n":{i}}}'.encode(), max_lines=20, max_bytes=4096)
    multi_lines = log_store.read("logs/multi.jsonl").splitlines()
    assert len(multi_lines) == 20
    assert multi_lines[-1] == b'{"n":25}'
    with pytest.raises(Error, match="exceeds 20 bytes"):
        log_store.append_log("sample", b"x" * 25, max_bytes=20)
    os.mkfifo(b1 / "logs" / "fifo.jsonl")
    with pytest.raises(Error, match="expected a regular file"):
        log_store.append_log("fifo", b'{"msg":"x"}')
    b1_docs = Store(b1)
    b1_docs.write("sub/a.jsonl", b'{"a":1}\n')
    assert list(b1_docs.iter_lines("sub/a.jsonl")) == [b'{"a":1}\n']
    with pytest.raises(Error, match="exceeds 2 bytes"):
        list(b1_docs.iter_lines("sub/a.jsonl", limit=2))
    assert tail_lines([b"a\n", b"b\n"], 0, 100) == []
    assert tail_lines([b"a\n", b"b\n"], 2, 0) == []
    long_jwt = "eyJ" + ("a" * 600)
    for raw_sec in (
        "SECRET_KEY=topsecret1",
        "AWS_SESSION_TOKEN=tok12345",
        "Authorization: Basic dXNlcjpwYXNz",
        f'access_token="{long_jwt}"',
    ):
        assert models.redact_secrets(raw_sec) != raw_sec
        assert "[REDACTED]" in models.redact_secrets(raw_sec)
        assert long_jwt not in models.redact_secrets(raw_sec)
    red_d = models.redact_value(
        {
            "OPENAI_API_KEY": "raw-val",
            "AWS_SECRET_ACCESS_KEY": "raw-2",
            "Authorization": "Basic dXNlcjpwYXNz",
            "GH_TOKEN": "tok-raw",
            "OAUTH_TOKEN": ["t1", "t2"],
            "title": "safe",
        }
    )
    assert red_d == {
        "OPENAI_API_KEY": "[REDACTED]",
        "AWS_SECRET_ACCESS_KEY": "[REDACTED]",
        "Authorization": "[REDACTED]",
        "GH_TOKEN": "[REDACTED]",
        "OAUTH_TOKEN": "[REDACTED]",
        "title": "safe",
    }
    assert models.redact_secrets("Error: basic validation failed") == "Error: basic validation failed"


@pytest.mark.parametrize(
    "snippet",
    [
        (
            "import sys, bf.models, bf.storage, bf.cron, bf.refs, bf.config, bf.schemas, bf.records; "
            "bad = {'structlog', 'yaml', 'croniter', 'jsonschema', 'jsonschema_rs', 'markdown', 'markdown_it', 'watchfiles'} & sys.modules.keys(); "
            "assert not bad, bad"
        ),
        (
            "import sys, bf.markdown, bf.engine, bf.loops, bf.watch, bf.index; "
            "bad = {'yaml', 'croniter', 'jsonschema', 'jsonschema_rs', 'markdown', 'markdown_it', 'rich', 'watchfiles', 'mcp'}; "
            "assert not (bad & set(sys.modules)), bad & set(sys.modules)"
        ),
        (
            "import sys; from bf import cli; assert cli.run(['schema', 'bf']) == 0; "
            "assert not any(m in sys.modules for m in ('bf.engine', 'bf.markdown', 'bf.query', 'bf.records', 'bf.index'))"
        ),
        (
            "import sys, bf.refs, bf.markdown; "
            "bf.refs.parse_link('concepts/a.md', 'jira:WEB-1', 'b'); "
            "assert 'markdown_it' not in sys.modules"
        ),
    ],
)
def test_lazy_imports(snippet: str) -> None:
    proc_chk = subprocess.run(  # noqa: S603
        [sys.executable, "-c", snippet], capture_output=True, text=True, timeout=30, check=False
    )
    assert proc_chk.returncode == 0, proc_chk.stderr


def test_cron_edge_cases_wrap_around_and_config_errors(tmp_path: Path) -> None:
    for bad_expr in (
        "",
        "0 8 * *",
        "@bogus",
        "foo * * * *",
        "99 * * * *",
        "1,,2 * * * *",
        "*/0 * * * *",
        "*/abc * * * *",
        "1-2-3 * * * *",
        "5-2 * * * *",
        "0 0 * * 7-1",
        "0 0 * * 1-9",
        "0 0 31 2 *",
        "0 0 31 4 *",
    ):
        assert not cron.is_valid_cron(bad_expr), bad_expr

    spec_step = cron.parse_cron("5/15 9-17 * jan-mar mon-fri")
    assert spec_step.minutes == frozenset({5, 20, 35, 50})
    assert spec_step.months == frozenset({1, 2, 3})
    assert spec_step.dows == frozenset({1, 2, 3, 4, 5})
    assert cron.parse_cron("0 0 * * 5-7").dows == frozenset({0, 5, 6})
    assert cron.parse_cron("0 0 * * mon-sun").dows == frozenset({0, 1, 2, 3, 4, 5, 6})
    assert cron.parse_cron("0 0 * * fri-sun").dows == frozenset({0, 5, 6})
    assert cron.parse_cron("0 0 * * sat-sun").dows == frozenset({0, 6})
    assert cron.parse_cron("0 0 * * 7-7").dows == frozenset({0})

    # Non-wildcard DOM + DOW uses POSIX OR semantics (Sat Nov 14 -> Sun Nov 15 DOM, Mon Nov 16 DOW).
    t_or = datetime(2026, 11, 14, 12, 0, tzinfo=UTC)
    assert cron.next_cron("0 0 15 * 1", t_or) == datetime(2026, 11, 15, 0, 0, tzinfo=UTC)
    assert cron.next_cron("0 0 15 * 1", datetime(2026, 11, 15, 1, 0, tzinfo=UTC)) == datetime(
        2026, 11, 16, 0, 0, tzinfo=UTC
    )
    assert cron.next_cron("0 0 15 * *", datetime(2026, 11, 16, 0, 0, tzinfo=UTC)) == datetime(
        2026, 12, 15, 0, 0, tzinfo=UTC
    )
    assert cron.prev_cron("0 0 15 * *", datetime(2026, 11, 14, 0, 0, tzinfo=UTC)) == datetime(
        2026, 10, 15, 0, 0, tzinfo=UTC
    )

    assert cron.next_cron("0 0 29 2 *", datetime(2026, 1, 1, 0, 0, tzinfo=UTC)) == datetime(
        2028, 2, 29, 0, 0, tzinfo=UTC
    )
    assert cron.prev_cron("0 0 29 2 *", datetime(2026, 1, 1, 0, 0, tzinfo=UTC)) == datetime(
        2024, 2, 29, 0, 0, tzinfo=UTC
    )
    assert cron.next_cron("30 23 31 12 *", datetime(2026, 12, 31, 23, 35, tzinfo=UTC)) == datetime(
        2027, 12, 31, 23, 30, tzinfo=UTC
    )
    assert cron.prev_cron("30 23 31 12 *", datetime(2026, 1, 1, 0, 0, tzinfo=UTC)) == datetime(
        2025, 12, 31, 23, 30, tzinfo=UTC
    )
    assert cron.next_cron("0 10 * 3,9 *", datetime(2026, 10, 1, 0, 0, tzinfo=UTC)) == datetime(
        2027, 3, 1, 10, 0, tzinfo=UTC
    )
    assert cron.prev_cron("0 10 * 3,9 *", datetime(2026, 2, 1, 0, 0, tzinfo=UTC)) == datetime(
        2025, 9, 30, 10, 0, tzinfo=UTC
    )
    assert cron.next_cron("0 23 * * *", datetime(2026, 11, 15, 23, 30, tzinfo=UTC)) == datetime(
        2026, 11, 16, 23, 0, tzinfo=UTC
    )
    assert cron.prev_cron("0 23 * * *", datetime(2026, 11, 16, 0, 30, tzinfo=UTC)) == datetime(
        2026, 11, 15, 23, 0, tzinfo=UTC
    )
    assert cron.next_cron("0 10 * * *", datetime(2026, 11, 15, 11, 0, tzinfo=UTC)) == datetime(
        2026, 11, 16, 10, 0, tzinfo=UTC
    )
    assert cron.prev_cron("0 10 * * *", datetime(2026, 11, 15, 9, 0, tzinfo=UTC)) == datetime(
        2026, 11, 14, 10, 0, tzinfo=UTC
    )

    with pytest.raises(Error, match="invalid YAML"):
        yaml_io.yaml_object(b"---\na: 1\n---\nb: 2\n")
    with pytest.raises(Error, match="structure exceeds"):
        yaml_io.yaml_object(b"items: [" + b",".join(b"1" for _ in range(20_005)) + b"]\n")

    cfg_root = tmp_path / "cfg-edges"
    cfg_root.mkdir()
    st = Store(cfg_root)

    outside_py = tmp_path / "outside.py"
    outside_py.write_text("print(1)\n")
    outside_dir = tmp_path / "outside-dir"
    outside_dir.mkdir()
    (cfg_root / "clients").mkdir()
    (cfg_root / "clients" / "evil.py").symlink_to(outside_py)
    (cfg_root / "misc").mkdir()
    (cfg_root / "misc" / "sym.txt").symlink_to(outside_py)
    (cfg_root / "root_evil.py").symlink_to(outside_py)
    (cfg_root / "linkdir").symlink_to(outside_dir)
    with pytest.raises(Error, match="regular file inside brain"):
        config.validate_loop_scripts(st, ["python3", "clients/evil.py"], "a")
    with pytest.raises(Error, match=r"symlink misc/sym\.txt"):
        config.validate_loop_scripts(st, ["python3", "misc/sym.txt"], "a")
    with pytest.raises(Error, match=r"symlink misc/sym\.txt"):
        config.validate_loop_scripts(st, ["python3", "--cfg=misc/sym.txt"], "a")
    with pytest.raises(Error, match=r"symlink root_evil\.py"):
        config.validate_loop_scripts(st, ["python3", "root_evil.py"], "a")
    with pytest.raises(Error, match="normalized brain-relative path"):
        config.validate_loop_scripts(st, ["python3", "misc/./sym.txt"], "a")
    with pytest.raises(Error, match="normalized brain-relative path"):
        config.validate_loop_scripts(st, ["python3", "linkdir/a/../../outside.py"], "a")
    with pytest.raises(Error, match=r"symlink linkdir/a/\.\./\.\./\.\./outside\.py"):
        config.validate_loop_scripts(st, ["python3", "linkdir/a/../../../outside.py"], "a")
    config.validate_loop_scripts(st, ["gh", "issue", "list", "--repo", "owner/repo"], "a")

    with pytest.raises(Error, match="valid URL"):
        refs.validate_url("https://[bad")
    with pytest.raises(Error, match="bf:// URIs are not supported"):
        refs.parse_link("concepts/x.md", "bf://[bad/concepts/a.md", "x")

    assert cron.resolve_tz("UTC") is UTC
    s_fast = cron.ScheduleSpec("every:1800", every=1800)
    s_slow = cron.ScheduleSpec("every:86400", every=86400)
    doc_multi = {
        "last_scheduled": "2026-11-15T10:00:00Z",
        "schedule_last": {"every:1800": "2026-11-15T10:00:00Z"},
    }
    assert cron.sched_anchor(doc_multi, s_fast) == "2026-11-15T10:00:00Z"
    assert cron.sched_anchor(doc_multi, s_slow) == ""
    assert (
        cron.backoff_remaining(
            {"name": "u", "consecutive_failures": 0, "incomplete_runs": 1, "last_end": "2026-11-15T10:00:00Z"},
            3600,
            datetime(2026, 11, 15, 10, 0, 5, tzinfo=UTC),
        )
        > 0
    )
    assert (
        cron.backoff_cap(
            config.LoopSpec(name="cron_only", schedules=(cron.ScheduleSpec("cron:0 8 * * *", cron="0 8 * * *"),))
        )
        == 3600
    )
    assert (
        cron.backoff_cap(config.LoopSpec(name="fast", schedules=(cron.ScheduleSpec("every:600", every=600),))) == 3600
    )
    assert (
        cron.backoff_cap(config.LoopSpec(name="hr", schedules=(cron.ScheduleSpec("every:3600", every=3600),))) == 7200
    )
    assert (
        cron.backoff_cap(config.LoopSpec(name="day", schedules=(cron.ScheduleSpec("every:86400", every=86400),)))
        == 21_600
    )
    assert storage.try_unlink_loop_lock(st, "not-a-loop-lock") is False

    assert cron.next_cron("0 8,16 * * *", datetime(2026, 11, 15, 8, 30, tzinfo=UTC)) == datetime(
        2026, 11, 15, 16, 0, tzinfo=UTC
    )
    assert cron.prev_cron("0 8,16 * * *", datetime(2026, 11, 15, 15, 30, tzinfo=UTC)) == datetime(
        2026, 11, 15, 8, 0, tzinfo=UTC
    )
    assert cron.prev_cron("30 8,16 * * *", datetime(2026, 11, 15, 16, 10, tzinfo=UTC)) == datetime(
        2026, 11, 15, 8, 30, tzinfo=UTC
    )
    assert cron.prev_cron("30 8 * * *", datetime(2026, 11, 15, 8, 10, tzinfo=UTC)) == datetime(
        2026, 11, 14, 8, 30, tzinfo=UTC
    )
    assert cron.prev_cron("0 10 * 5 *", datetime(2026, 6, 1, 0, 0, tzinfo=UTC)) == datetime(
        2026, 5, 31, 10, 0, tzinfo=UTC
    )
    assert cron.prev_cron("0 10 31 * *", datetime(2026, 3, 1, 0, 0, tzinfo=UTC)) == datetime(
        2026, 1, 31, 10, 0, tzinfo=UTC
    )

    with pytest.raises(Error, match="invalid YAML"):
        yaml_io.yaml_object(b"n: " + (b"9" * 4500) + b"\n")
    with pytest.raises(Error, match="unknown IANA timezone"):
        config._check_tz("UTC\n", "tz")  # noqa: SLF001
    assert models.parse_iso_utc("not-a-timestamp") is None
    assert cron.next_schedule_delay(config.LoopSpec("u"), {}, datetime(2026, 11, 15, tzinfo=UTC)) is None
    assert (
        cron.next_schedule_delay(
            config.LoopSpec("u", schedules=(config.ScheduleSpec("every:60", every=60),)),
            {},
            datetime(2026, 11, 15, tzinfo=UTC),
        )
        == 0.5
    )
    assert config.normalize_brain_script("{{brain}}/sensors/a.py") == "sensors/a.py"
    assert config.normalize_brain_script("/abs/path.py") == ""
    assert config.normalize_brain_script("./sensors/a.py") == "sensors/a.py"
    assert config.normalize_brain_script("../escape.py") == ""
    assert config.normalize_brain_script("https://example.com/script.py") == ""
    assert config.normalize_brain_script("{{state}}/cursor.json") == ""
    assert config.normalize_brain_script("custom/helper.py") == "custom/helper.py"
    assert config.normalize_brain_script(f"{st.root}/sensors/a.py", st.root) == "sensors/a.py"
    config.validate_loop_scripts(st, (), "u")

    st.write("sensors/concepts.py", b"print('[]')\n")
    with pytest.raises(Error, match="is reserved"):
        config.resolve_loop(st, config.LoopSpec("concepts", ingest="concepts"))
    bf_dir = tmp_path / "bf-is-dir"
    (bf_dir / "bf.yaml").mkdir(parents=True)
    with pytest.raises(Error, match="must be a regular file"):
        config.select(str(bf_dir))

    for i in range(66):
        st.write("bf.yaml", f"version: {models.FORMAT}\nname: c{i}\n".encode())
        assert config.load(st).name == f"c{i}"

    bf_st = private_dir(st)
    bf_st.write("not-a-dir.txt", b"x", mode=0o600)
    with pytest.raises(Error, match="non-directory"):
        bf_st.delete_tree("not-a-dir.txt")
    with pytest.raises(Error, match="exceeds 16 bytes"):
        st.append_log("oversize", b"x" * 32, max_bytes=16)
    for i in range(6):
        st.append_log("compact", f'{{"n":{i}}}\n'.encode(), max_lines=2, max_bytes=120)
    assert len(private_dir(st, "logs").read("compact.jsonl").splitlines()) <= 2
    fifo_lk = st.root / ".bf" / "fifo.lock"
    os.mkfifo(fifo_lk)
    with pytest.raises(Error, match="invalid writer lock"), writer(st, name="fifo.lock"):
        pass
    fifo_lk.unlink()

    paris = ZoneInfo("Europe/Paris")
    ny = ZoneInfo("America/New_York")
    for utc_dt in (
        datetime(2026, 3, 29, 0, 58, tzinfo=UTC),
        datetime(2026, 3, 29, 0, 59, tzinfo=UTC),
    ):
        assert cron.next_cron("0 2 * * *", utc_dt.astimezone(paris)).astimezone(UTC) == datetime(
            2026, 3, 29, 1, 0, tzinfo=UTC
        )
    for utc_dt in (
        datetime(2026, 3, 29, 0, 58, tzinfo=UTC),
        datetime(2026, 3, 29, 0, 59, tzinfo=UTC),
        datetime(2026, 3, 29, 1, 5, tzinfo=UTC),
    ):
        assert cron.next_cron("30 2 * * *", utc_dt.astimezone(paris)).astimezone(UTC) == datetime(
            2026, 3, 29, 1, 30, tzinfo=UTC
        )
    assert cron.prev_cron("30 2 * * *", datetime(2026, 3, 29, 1, 35, tzinfo=UTC).astimezone(paris)).astimezone(
        UTC
    ) == datetime(2026, 3, 29, 1, 30, tzinfo=UTC)
    for utc_dt in (
        datetime(2026, 3, 8, 6, 58, tzinfo=UTC),
        datetime(2026, 3, 8, 6, 59, tzinfo=UTC),
        datetime(2026, 3, 8, 7, 5, tzinfo=UTC),
    ):
        assert cron.next_cron("30 2 * * *", utc_dt.astimezone(ny)).astimezone(UTC) == datetime(
            2026, 3, 8, 7, 30, tzinfo=UTC
        )
    assert 7 not in cron.parse_cron("0 0 * * 5-6,3/2").dows

    cron_lp = config.LoopSpec("c8", schedules=(config.ScheduleSpec("cron:0 8 * * *", cron="0 8 * * *"),))
    st_prev = {"schedule_last": {"cron:0 8 * * *": "2026-11-14T08:00:00Z"}}
    assert cron.due_schedules(cron_lp, st_prev, datetime(2026, 11, 15, 7, 59, 59, 500_000, tzinfo=UTC)) == ()
    assert len(cron.due_schedules(cron_lp, st_prev, datetime(2026, 11, 15, 8, 0, 0, 500_000, tzinfo=UTC))) == 1

    # @hourly gets 2h overdue grace past the first missed fire.
    hr_lp = config.LoopSpec("hr", schedules=(config.ScheduleSpec("cron:@hourly", cron="@hourly"),))
    assert (
        cron.is_schedule_overdue(
            hr_lp,
            {"last_success": "2026-11-15T06:00:00Z"},
            datetime(2026, 11, 15, 9, 5, tzinfo=UTC),
        )
        is True
    )
    assert (
        cron.is_schedule_overdue(
            hr_lp,
            {"last_success": "2026-11-15T06:00:00Z"},
            datetime(2026, 11, 15, 8, 5, tzinfo=UTC),
        )
        is False
    )

    st.write("sensors/legit.py", b"print('ok')\n")
    (st.root / "clients" / "acme").mkdir(parents=True, exist_ok=True)
    # Directory args like clients/acme are not script paths and must pass.
    config.validate_loop_scripts(st, ["python3", "sensors/legit.py", "clients/acme", "--script=sensors/legit.py"], "u")
    for bad_argv in (
        ["./missing-cmd.sh"],
        ["python3", f"./../{st.root.name}/sensors/legit.py"],
        ["python3", "sensors/sub/../legit.py"],
        ["python3", "{{brain}}/sensors/missing.py"],
        ["python3", "--script=sensors/missing.py"],
    ):
        with pytest.raises(Error):
            config.validate_loop_scripts(st, bad_argv, "u")
    for bad_key in (
        "NODE_OPTIONS",
        "SHELLOPTS",
        "BASHOPTS",
        "GIT_SSH",
        "GIT_CONFIG_COUNT",
        "XDG_CONFIG_HOME",
        "XDG_RUNTIME_DIR",
        "NPM_CONFIG_PREFIX",
        "SSL_CERT_FILE",
        "HTTPS_PROXY",
        "GLIBC_TUNABLES",
        "npm_config_node_options",
        "npm_config_prefix",
        "Ld_Preload",
        "pythonstartup",
        "bf_brain",
        "Path",
    ):
        assert config.is_blocked_env_key(bad_key)
    assert not config.is_blocked_env_key("PYTHONDONTWRITEBYTECODE")
    assert config.is_blocked_env_key("PYTHONPATH")
    assert config.is_blocked_env_key("PYTHONSTARTUP")

    mixed_root = tmp_path / "mixed-env-brain"
    mixed_root.mkdir()
    (mixed_root / "bf.yaml").write_text(
        f"version: {models.FORMAT}\n"
        "name: mixed-env\n"
        "env:\n"
        "  PYTHONDONTWRITEBYTECODE: '1'\n"
        "  TF_TOKEN_terraform_example_net: dummy\n"
        "loops:\n"
        "  tfe:\n"
        "    run: [echo, ok]\n"
        "    env_from: [TF_TOKEN_terraform_example_net]\n",
        encoding="utf-8",
    )
    mixed_store = Store(mixed_root)
    mixed_store.write(".env", b"TF_TOKEN_terraform_example_net=tok-123\nPYTHONDONTWRITEBYTECODE=1\n", mode=0o600)
    mixed_cfg = config.load(mixed_store)
    assert mixed_cfg.env == {"PYTHONDONTWRITEBYTECODE": "1", "TF_TOKEN_terraform_example_net": "dummy"}
    assert mixed_cfg.loops["tfe"].env_from == ("TF_TOKEN_terraform_example_net",)
    assert config.load_dotenv(mixed_store) == {
        "TF_TOKEN_terraform_example_net": "tok-123",
        "PYTHONDONTWRITEBYTECODE": "1",
    }

    # Guard against O(N^2) ReDoS in secret redaction and HTML stripping.
    t_r0 = time.monotonic()
    assert models.redact_secrets("-" * 65_536) == "-" * 65_536
    assert time.monotonic() - t_r0 < 0.5


def test_concurrency_pools_debounce_and_logs_lock_isolation(tmp_path: Path) -> None:
    b = tmp_path / "pools-brain"
    b.mkdir()
    (b / "bf.yaml").write_text(
        f"version: {models.FORMAT}\nname: pools\n"
        "concurrency:\n  agents: 2\n  interactive: 3\n"
        "loops:\n"
        "  sensor-a:\n    when: 1h\n    run: [echo, a]\n"
        "  agent-a:\n    pool: agents\n    when:\n      - event: records.ingested\n        debounce: 15s\n    run: [echo, ag]\n"
        "  dm:\n    pool: interactive\n    when:\n      - event:\n          kind: loop.message\n          source: chat\n        debounce: 5s\n    run: [echo, dm]\n"
    )
    cfg = config.load(Store(b))
    assert cfg.concurrency == 4
    assert cfg.effective_pools() == {"default": 4, "agents": 2, "interactive": 3}
    assert cfg.total_concurrency() == 9
    assert cfg.loops["sensor-a"].pool == "default"
    assert cfg.loops["agent-a"].pool == "agents"
    assert cfg.loops["agent-a"].events == (config.EventMatch(kind="records.ingested", debounce=15),)
    assert cfg.loops["dm"].events == (config.EventMatch(kind="loop.message", source="chat", debounce=5),)

    # Logs use per-loop .bf/locks/log-<loop>.lock so logging never contends on .bf/write.lock.
    log_store = Store(b)
    with writer(log_store, name="write.lock"):
        log_store.append_log("agent-a", b'{"severity":"INFO","message":"no contention"}\n')
    assert (b / ".bf" / "locks" / "log-agent-a.lock").is_file()
    assert "no contention" in (b / "logs" / "agent-a.jsonl").read_text()

    priv = private_dir(log_store, ".bf", "state")
    priv.write("nested/item.jsonl", b'{"k":1}\n')
    nested_file = b / ".bf" / "state" / "nested" / "item.jsonl"
    assert (nested_file.stat().st_mode & 0o777) == 0o600
    assert list(priv.iter_lines_with_offsets("nested/item.jsonl")) == [(0, b'{"k":1}\n')]
    with pytest.raises(Error, match="mode 600"):
        priv.write("nested/loose.jsonl", b"x", mode=0o644)
    nested_file.chmod(0o644)
    try:
        with pytest.raises(Error, match="mode 600"):
            list(priv.iter_lines_with_offsets("nested/item.jsonl"))
    finally:
        nested_file.chmod(0o600)
    nested_dir = b / ".bf" / "state" / "nested"
    nested_dir.chmod(0o755)
    try:
        with pytest.raises(Error, match="mode 700"):
            priv.read("nested/item.jsonl")
    finally:
        nested_dir.chmod(0o700)

    # Transient LOCK_SH probe must not block unlinking an unlocked orphan.
    locks_dir = private_dir(log_store, ".bf", "locks")
    locks_dir.write("loop-transient.lock", b"", mode=0o600)
    lock_file = b / ".bf" / "locks" / "loop-transient.lock"
    sh_fd = os.open(lock_file, os.O_RDONLY)
    fcntl.flock(sh_fd, fcntl.LOCK_SH | fcntl.LOCK_NB)

    def _release_soon() -> None:
        time.sleep(0.015)
        os.close(sh_fd)

    rel_t = threading.Thread(target=_release_soon, daemon=True)
    rel_t.start()
    try:
        assert try_unlink_loop_lock(log_store, "loop-transient.lock", wait=0.2) is True
    finally:
        rel_t.join(timeout=1.0)
    assert not lock_file.exists()


def test_security_hardening_immutability_dst_and_lock_retry(
    tmp_path: Path, run_cli: CliRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Removed internal modules, immutable config, cron DST fall-back, dotenv U+2028, env/PATH/state/perms, lock retry."""
    for mod in ("bf.safe_io", "bf.runner", "bf.cli_io", "bf.schema_defs", "bf.query_scan"):
        assert importlib.util.find_spec(mod) is None

    st = make_brain(tmp_path, "sec")
    cfg = config.load(st)
    assert isinstance(cfg.brains, MappingProxyType)
    assert isinstance(cfg.env, MappingProxyType)
    assert isinstance(cfg.loops, MappingProxyType)
    with pytest.raises(TypeError):
        cfg.env["X"] = "1"  # ty: ignore[invalid-assignment]

    ny = ZoneInfo("America/New_York")
    assert cron.prev_cron("0 1 * * *", datetime(2026, 11, 1, 5, 30, tzinfo=UTC).astimezone(ny)).astimezone(
        UTC
    ) == datetime(2026, 11, 1, 5, 0, tzinfo=UTC)
    assert cron.prev_cron("0 1 * * *", datetime(2026, 11, 1, 6, 30, tzinfo=UTC).astimezone(ny)).astimezone(
        UTC
    ) == datetime(2026, 11, 1, 6, 0, tzinfo=UTC)

    st.write(".env", 'API_TOKEN="abc\u2028def"\n'.encode(), mode=0o600)
    assert config.load_dotenv(st) == {"API_TOKEN": "abc\u2028def"}
    st.delete(".env")

    for key in ("UV_INDEX_URL", "PIP_INDEX_URL", "AWS_CA_BUNDLE", "GRPC_DEFAULT_SSL_ROOTS_FILE_PATH"):
        st.write("bf.yaml", f"version: {FORMAT}\nname: sec\nenv:\n  {key}: x\n".encode())
        with pytest.raises(Error, match="cannot override"):
            config.load(st)

    st.write(
        "bf.yaml",
        f"version: {FORMAT}\nname: sec\nloops:\n  ok:\n    run: [{sys.executable!r}, -c, 'print(1)']\n".encode(),
    )
    monkeypatch.setenv("PATH", ":/opt/rel:.:./bin:/usr/bin:/bin")
    _, env, _, _ = proc.prepare_unit(st, "ok", ["echo", "hi"], "r1", "2026-12-05T00:00:00Z", create_state=False)
    assert env["PATH"] == "/opt/rel:/usr/bin:/bin"

    st_dir = private_dir(st, ".bf", "state")
    evil_target = tmp_path / "outside"
    evil_target.mkdir()
    (st_dir.root / "ok").symlink_to(evil_target)
    with pytest.raises(Error, match="symlinks"):
        proc.prepare_unit(st, "ok", ["echo", "hi"], "r1", "2026-12-05T00:00:00Z", create_state=False)
    with pytest.raises(Error, match="state"):
        config.validate_loop_scripts(st, ["python3", "{{state}}/run.py"], "ok")
    (st_dir.root / "ok").unlink()

    st.write(
        "concepts/bidi.md",
        "---\ntype: concept\nstatus: stable\ncreated: 2026-11-01\nupdated: 2026-11-01\ndescription: Bidi test.\n---\n# Title\n\n## Sec {#sec}\n\nHi \u202ebidi\n".encode(),
    )
    engine.build(st)
    assert "\u202e" not in reader.read_target(st, "concepts/bidi.md#sec")["text"]
    assert "\u202e" not in reader.read_target(st, "concepts/bidi.md", fmt="text")
    rendered_ansi = render_read.format_read_text(
        {"kind": "file", "ref": "actions/a/out.txt", "text": "Hi \x1b[31mred\x1b[0m\u202ebidi"}, color=False
    )
    assert "\x1b" not in rendered_ansi
    assert "\u202e" not in rendered_ansi

    root = st.root
    (root / "memories").chmod(0o755)
    (root / NOTES_FILE).chmod(0o644)
    (root / ".bf").chmod(0o755)
    (root / "logs").chmod(0o755)
    (root / "logs" / "ok.jsonl").write_text("{}\n")
    (root / "logs" / "ok.jsonl").chmod(0o644)
    (root / ".bf" / "state" / "ok").mkdir(mode=0o755)
    (root / ".bf" / "state" / "badlink.json").symlink_to(evil_target)
    chk = verify.validate(st)
    probs = "\n".join(chk["problems"])
    assert chk["ok"] is False
    for expected in (
        "memories: warning: permissions should be 0700",
        f"{NOTES_FILE}: warning: permissions should be 0600",
        ".bf: warning: permissions should be 0700",
        ".bf/state/ok: warning: permissions should be 0700",
        "logs: warning: permissions should be 0700",
        "logs/ok.jsonl: warning: permissions should be 0600",
        ".bf/state/badlink.json: symlinks are not allowed",
    ):
        assert expected in probs

    (root / ".bf" / "state" / "badlink.json").unlink()
    for p, m in (
        (root / ".bf" / "state" / "ok", 0o700),
        (root / ".bf", 0o700),
        (root / "logs", 0o700),
        (root / "logs" / "ok.jsonl", 0o600),
        (root / "memories", 0o700),
        (root / NOTES_FILE, 0o600),
    ):
        p.chmod(m)
    out_nc = run_cli.text(["state", "show", "ok", "--no-color", "--brain", str(root)])
    assert "\x1b[" not in out_nc
    assert '"loop":"ok"' in out_nc

    # Repeated ENOENT during inode check in acquire_lock_fd fails closed with BusyError.
    locks_dir = private_dir(st, ".bf", "locks")
    dir_fd = storage.open_dir_chain(root, (".bf", "locks"), (), create=False)
    try:
        orig_stat = os.stat

        def _always_enoent(path: Any, *args: Any, **kwargs: Any) -> Any:
            if path == "ghost.lock":
                raise FileNotFoundError(2, "No such file", "ghost.lock")
            return orig_stat(path, *args, **kwargs)

        with monkeypatch.context() as mp:
            mp.setattr(storage.os, "stat", _always_enoent)
            mp.setattr(storage.time, "sleep", lambda _s: None)
            with pytest.raises(BusyError, match="lock busy"):
                storage.acquire_lock_fd(dir_fd, "ghost.lock", ".bf/locks/ghost.lock", 0.05, "lock busy")
    finally:
        os.close(dir_fd)
    assert locks_dir.root.exists()
