"""Tests for the bf v22 CLI surface, JSON/JSONL/text/raw outputs, sanitized stderr, and exit codes (0/1/2/130/143)."""

from __future__ import annotations

import io
import json
import os
import signal
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import override

import pytest
from tests.conftest import CliRunner, make_brain, wait_until

from bf import __version__, cli, engine, events, index, index_sync, records, render_read, render_text, review
from bf import main as bf_main
from bf import status as status_mod
from bf import watch as watch_mod
from bf.models import FORMAT, MAX_BATCH, NOTES_FILE
from bf.storage import Store


def test_cli_commands_and_exit_codes(tmp_path: Path, run_cli: CliRunner, monkeypatch: pytest.MonkeyPatch) -> None:
    dot_dir = tmp_path / "dot-brain"
    dot_dir.mkdir()
    monkeypatch.chdir(dot_dir)
    assert run_cli.json(["init", "."]) == {"ok": True, "brain": "dot-brain", "path": str(dot_dir.resolve())}
    monkeypatch.chdir(tmp_path)

    target = tmp_path / "my-brain"
    assert run_cli.json(["init", str(target), "--name", "cli-demo"]) == {
        "ok": True,
        "brain": "cli-demo",
        "path": str(target.resolve()),
    }
    c = run_cli.bind(target)

    stdin_payload = b'[{"id":"m-1","title":"Stdin item","text":"hello"}]\n'
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(stdin_payload), encoding="utf-8"))
    ing_reply = c.json(["ingest", "notes-feed"])
    assert (ing_reply["ok"], ing_reply["source"], ing_reply["added"], ing_reply["dry_run"]) == (
        True,
        "notes-feed",
        1,
        False,
    )

    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(stdin_payload), encoding="utf-8"))
    assert "explicitly requested schema not found" in c.fail(["ingest", "notes-feed", "--schema", "missing"], code=1)

    (target / "schemas" / "shared.json").write_text('{"type":"object","required":["owner"]}\n')
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(stdin_payload), encoding="utf-8"))
    assert "missing required 'owner'" in c.fail(["ingest", "notes-feed", "--schema", "shared"], code=1)

    batch_file = tmp_path / "batch.json"
    batch_file.write_text('[{"id":"m-2","title":"File item","owner":"alice"}]\n')
    dry_reply = c.json(["ingest", "notes-feed", "--input", str(batch_file), "--schema", "shared", "--dry-run"])
    assert (dry_reply["added"], dry_reply["dry_run"]) == (1, True)

    assert "bf: cannot read input file" in c.fail(
        ["ingest", "notes-feed", "--input", str(tmp_path / "missing.json")], code=1
    )

    class _TtyStdin(io.StringIO):
        @override
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr(sys, "stdin", _TtyStdin(""))
    assert "stdin is a terminal" in c.fail(["ingest", "notes-feed"])

    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"x" * (MAX_BATCH + 1)), encoding="utf-8"))
    assert "exceeds" in c.fail(["ingest", "notes-feed"], code=1)

    for removed_cmd in (
        ["new", "concept", "x"],
        ["action", "Audit"],
        ["post", "hi"],
        ["validate"],
        ["eval"],
        ["mcp", "--brain", str(target)],
        ["ingest", "notes-feed", "--to", "usages", "--brain", str(target)],
        ["query", "--jq", ".", "--brain", str(target)],
        ["query", "--sql", "SELECT 1", "--brain", str(target)],
        ["read", "concepts/welcome.md", "--raw", "--brain", str(target)],
        ["check", "--notes", "--brain", str(target)],
        ["status", "--all", "--brain", str(target)],
        ["watch", "--format", "tui", "--brain", str(target)],
        ["run", "--prune", "--brain", str(target)],
        ["run", "--reset", "x", "--brain", str(target)],
    ):
        run_cli.fail(removed_cmd)

    act_dir = target / "actions" / "audit-cli"
    (act_dir / "inputs").mkdir(parents=True)
    (act_dir / "inputs" / "raw.md").write_text("# Ignored attachment\n")
    (act_dir / "index.md").write_text(
        "---\ntype: action\nstatus: open\ncreated: 2026-11-16\n---\n\n# Audit CLI\n\n- [ ] Check help text\n"
    )
    b_dry = c.json(["build", "--dry-run"])
    assert (b_dry["ok"], b_dry["dry_run"], b_dry["notes"], b_dry["written"]) == (True, True, 2, 1)
    b_real = c.json(["build"])
    assert (b_real["ok"], b_real["dry_run"], b_real["notes"]) == (True, False, 2)

    assert (
        "conventions"
        in run_cli.json(["--brain", str(target), "read", "/concepts/welcome.md#conventions"])["text"].lower()
    )
    assert "# Welcome" in c.text(["read", "concepts/welcome.md", "--format", "raw"])
    assert "conflicting --brain" in run_cli.fail(
        ["--brain", str(target), "read", "/concepts/welcome.md#conventions", "--brain", str(tmp_path / "other")]
    )
    assert "empty" in run_cli.fail(["read", "concepts/welcome.md", "--brain", ""])
    assert "does not accept --brain" in run_cli.fail(["--brain", str(target), "init", str(tmp_path / "b2")])

    c.fail(["read"])
    c.fail(["read", "notes-feed:m-1#.title"])

    q_fts = c.json(["query", "Conventions", "-s", "concepts", "-n", "5"])
    assert (q_fts["engine"], q_fts["truncated"]) == ("fts5", False)
    assert q_fts["count"] >= 1
    assert "concepts/welcome.md" in c.text(["query", "--kind", "note", "--format", "text"])
    run_cli.text(["query", "--brain", str(target), "--", "-unknown"])

    assert "pass QUERY or at least one filter" in c.fail(["query"])
    run_cli.fail(["review", "--brain", str(target), "--", "extra"])

    (target / "bf.yaml").write_text(
        f"version: {FORMAT}\nname: cli-demo\nloops:\n  check-a:\n    run: [bf, check]\n  check-b:\n    run: [bf, check]\n"
    )
    for bad_run in (
        ["run", "--brain", str(target)],
        ["run", "check-a", "--due", "--brain", str(target)],
        ["run", "--due", "--brain", str(target), "--", "x"],
        ["run", "--all", "--brain", str(target), "--", "x"],
    ):
        run_cli.fail(bad_run)
    glob_out = c.json(["run", "--dry-run", "check-*"])
    assert glob_out["dry_run"] is True
    assert [r["loop"] for r in glob_out["results"]] == ["check-a", "check-b"]
    assert c.json(["run", "--dry-run", "--all"])["ran"] == 2
    assert run_cli.json(["--brain", str(target), "run", "--due"])["ok"] is True

    assert c.json(["check"])["ok"] is True

    st_out = c.json(["status"])
    assert st_out["ok"] is True
    assert set(st_out["counts"]) == {"notes", "memories", "sources", "loops"}
    assert st_out["counts"]["notes"] == 2
    assert st_out["attention"] == []
    assert "loops" not in st_out
    assert "check-a" in c.json(["status", "--loops"])["loops"]
    assert "HEALTHY" in c.text(["status", "--format", "text"])
    assert c.json(["status", "--check"])["ok"] is True

    em_dry = c.json(["emit", "custom.ping", "--source", "agent", "--data", '{"id":"p1","x":1}', "--dry-run"])
    assert (em_dry["ok"], em_dry["dry_run"]) == (True, True)
    em_out = c.json(["emit", "custom.ping", "--source", "agent", "--data", '{"id":"p1","x":1}', "--dedupe"])
    assert (em_out["ok"], em_out["deduped"], em_out["dry_run"], em_out["event"]["kind"]) == (
        True,
        False,
        False,
        "custom.ping",
    )
    em_dup = c.json(["emit", "custom.ping", "--source", "agent", "--data", '{"id":"p1","x":1}', "--dedupe"])
    assert (em_dup["deduped"], em_dup["event"]["seq"]) == (True, em_out["event"]["seq"])
    assert "requires a non-empty string 'id'" in c.fail(["emit", "custom.ping", "--dedupe"])
    em_def = c.json(["emit", "custom.default"])["event"]
    assert (em_def["source"], em_def["data"]) == ("bf", {})
    c.fail(["emit", "custom.ping", "--data", "{bad"])
    c.fail(["emit", "custom.ping", "--data", "[1,2]"])

    called_watch: list[tuple[Path, str]] = []

    def fake_watch_serve(
        store: Store, *, fmt: str = "auto", color: bool | None = None, theme: str = "auto"
    ) -> dict[str, object]:
        del color, theme
        called_watch.append((store.root, fmt))
        return {"ok": True, "brain": "cli-demo", "exit_code": 0 if len(called_watch) == 1 else 143}

    monkeypatch.setattr("bf.watch.serve", fake_watch_serve)
    c.text(["watch", "--format", "jsonl"])
    c.text(["watch"], code=143)
    assert called_watch == [(target.resolve(), "jsonl"), (target.resolve(), "auto")]

    rv_ok = c.json(["review", "-n", "10"])
    assert (rv_ok["ok"], rv_ok["brain"]) == (True, "cli-demo")

    (target / "concepts" / "broken.md").write_text("---\nid: forbidden\n---\n# Bad\n")
    assert c.json(["build"], code=1)["problems"]
    assert c.json(["check"], code=1)["ok"] is False
    (target / "memories" / "corrupt.jsonl").write_text('{"links":[{"to":"x"}]}\n{bad\n')
    (target / ".bf" / "cache" / index.INDEX_NAME).unlink(missing_ok=True)
    assert c.json(["review"], code=1)["ok"] is False
    (target / "memories" / "corrupt.jsonl").unlink()

    assert "bf: invalid input:" in run_cli.fail(["--unknown-flag"])
    assert "bf: invalid input:" in c.fail(["query", "--sc", "concepts"])
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"[]"), encoding="utf-8"))
    assert "reserved" in c.fail(["ingest", "concepts"])

    monkeypatch.setattr(review, "review", lambda *_a, **_kw: (_ for _ in ()).throw(KeyboardInterrupt()))
    c.text(["review"], code=130)


class _StdinBuf:
    def __init__(self, payload: bytes, tty: bool = False) -> None:
        self._payload, self._tty = payload, tty

    @property
    def buffer(self) -> io.BytesIO:
        return io.BytesIO(self._payload)

    def isatty(self) -> bool:
        return self._tty


def _assert_sigterm_waiter(b: Path) -> None:
    (b / "routines" / "waiter.py").write_text(
        "import pathlib, time\npathlib.Path('routines/waiter.up').write_text('1')\ntime.sleep(10)\n"
    )
    (b / "bf.yaml").write_text(
        f"version: {FORMAT}\nname: f20\nloops:\n  waiter:\n    run: [{sys.executable!r}, routines/waiter.py]\n"
    )
    with subprocess.Popen(  # noqa: S603
        [sys.executable, "-m", "bf", "run", "waiter", "--brain", str(b)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as sig_proc:
        try:
            assert wait_until(lambda: (b / "routines" / "waiter.up").exists(), timeout=5.0)
            sig_proc.send_signal(signal.SIGTERM)
            assert sig_proc.wait(timeout=5) == 143
        finally:
            if sig_proc.poll() is None:
                sig_proc.kill()
                sig_proc.wait(timeout=2)


def test_cli_schema_state_formats_and_sigterm_exit_143(
    tmp_path: Path, run_cli: CliRunner, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("BF_BRAIN", raising=False)
    monkeypatch.setenv("NO_COLOR", "1")
    assert run_cli.json(["schema", "bf"])["title"] == "Config"
    assert set(run_cli.json(["schema"])) == {"bf", "record"}
    for bad_s in ("unknown", "evals", "concepts", "usages", ""):
        run_cli.fail(["schema", bad_s])
    run_cli.fail(["--brain", str(tmp_path), "schema", "bf"])
    run_cli.fail(["init", str(tmp_path / "empty-name"), "--name", ""])
    assert (
        run_cli.json(["init", str(tmp_path / "bool-name"), "--name", "true", "--description", "Custom desc."])["brain"]
        == "true"
    )
    assert "Custom desc." in (tmp_path / "bool-name" / "bf.yaml").read_text()
    run_cli.fail(["init", str(tmp_path / "bad-desc"), "--description", "x" * 1025])

    b = tmp_path / "f20"
    run_cli.json(["init", str(b), "--name", "f20"])
    c = run_cli.bind(b)
    (b / "concepts" / "topic-a.md").write_text("---\ntype: architecture\nstatus: draft\n---\n\n# Topic A\n")
    (b / "projects" / "bundle-proj").mkdir(parents=True)
    (b / "projects" / "bundle-proj" / "index.md").write_text(
        "---\ntype: project\nstatus: active\ncreated: 2026-11-15\n---\n\n# Bundle Proj\n"
    )
    (b / "concepts" / "stale-tab.md").write_text(
        "---\ntype: guide\nstatus: stable\nupdated: 2020-01-01\nstale_after: 30d\n---\n\n# Stale\tTab\n"
    )
    c.json(["build"])

    rd_rec = c.json(["read", "concepts/topic-a.md"])
    assert (rd_rec["ok"], rd_rec["kind"], rd_rec["record"]["ref"]) == (True, "note", "concepts/topic-a.md")
    assert "# Topic A" in c.text(["read", "concepts/topic-a.md", "--format", "raw"])
    raw_out, raw_err = c.out_err(["read", "concepts/topic-a.md", "--format", "raw", "--max-bytes", "15"])
    assert len(raw_out.encode("utf-8")) <= 15
    assert "truncated" in raw_err
    rd_cap = c.json(["read", "concepts/topic-a.md", "--full", "--max-bytes", "260"])
    assert rd_cap["truncated"] is True
    assert "record" in rd_cap
    assert "too small" in c.fail(["read", "concepts/topic-a.md", "--max-bytes", "140"])

    q_out, q_err = c.out_err(["query", "--kind", "note", "-n", "1", "--format", "jsonl"])
    assert len(q_out.splitlines()) == 1
    assert "truncated" in q_err
    assert any(
        r["ref"] == "concepts/topic-a.md" and "text" not in r
        for r in c.jsonl(["query", "--kind", "note", "--format", "jsonl"])
    )

    assert any(r["ref"] == "concepts/stale-tab.md" for r in c.jsonl(["review", "--format", "jsonl"]))
    c.fail(["review", "--format", "tsv"])

    chk = c.json(["check", "--all", "--strict"])
    assert (chk["ok"], chk["scope"], chk["counts"]["notes"]) == (True, "all", 4)
    chk_notes_txt = c.text(["check", "--only", "notes", "--format", "text"])
    assert "Check (notes):" in chk_notes_txt
    assert "[OK]" in chk_notes_txt
    assert c.json(["check", "--only", "config"])["scope"] == "config"
    c.fail(["check", "--only", "invalid"])
    rev_txt = c.text(["review", "--format", "text"])
    assert "STALE" in rev_txt
    assert "concepts/stale-tab.md" in rev_txt
    c.fail(["check", "-n", "10", "--all"])

    (b / "concepts" / "unbuilt.md").write_text("---\ntype: guide\nstatus: stable\n---\n# Unbuilt\n")
    before_jsonl = (b / NOTES_FILE).read_bytes()
    assert c.json(["check"], code=1)["ok"] is False
    assert "FAILED" in c.text(["check", "--format", "text"], code=1)
    assert (b / NOTES_FILE).read_bytes() == before_jsonl
    (b / "concepts" / "unbuilt.md").unlink()
    c.json(["build"])

    (b / "actions" / "fresh.md").write_text("---\ntype: action\nstatus: open\ncreated: 2026-11-22\n---\n# Fresh\n")
    assert "unbuilt notes: actions" in c.text(["status", "--format", "text"])
    _, q_unbuilt_err = c.out_err(["query", "--kind", "note", "--format", "jsonl"])
    assert "unbuilt notes in actions" in q_unbuilt_err
    assert c.json(["query", "--kind", "note"])["unbuilt_notes"] == ["actions"]
    (b / "actions" / "fresh.md").unlink()

    c.fail(["emit", "BAD_KIND"])
    c.fail(["emit", "ok.ev", "--source", "BAD_SRC"])

    monkeypatch.setattr(sys, "stdin", _StdinBuf(b'{"id":"e-in","ok":true}\n'))
    assert c.json(["emit", "stdin.ev", "--data", "-"])["event"]["data"]["id"] == "e-in"
    for bad_in in (_StdinBuf(b"{bad"), _StdinBuf(b"", tty=True), _StdinBuf(b"   \n")):
        monkeypatch.setattr(sys, "stdin", bad_in)
        c.fail(["emit", "stdin.ev", "--data", "-"])

    (b / "bf.yaml").write_text(f'version: {FORMAT}\nname: f20\nloops:\n  miss:\n    run: ["false"]\n')
    (b / ".bf" / "state").mkdir(parents=True, mode=0o700, exist_ok=True)
    (b / ".bf" / "state" / "miss.json").write_text('{"name":"miss","status":"failed","consecutive_failures":2}\n')
    (b / ".bf" / "state" / "miss.json").chmod(0o600)
    st_out = c.json(["status", "--loops"])
    assert st_out["ok"] is False
    assert st_out["problems"]
    assert c.json(["status", "--check", "--loops"], code=1)["ok"] is False

    (b / "memories" / "badsrc.jsonl").write_text('{"links":[{"to":"x"}]}\n{broken\n')
    (b / ".bf" / "cache" / index.INDEX_NAME).unlink(missing_ok=True)
    rev_err = c.fail(["review", "--format", "jsonl"], code=1)
    assert rev_err.startswith("bf: ")
    assert "badsrc.jsonl" in rev_err
    (b / "memories" / "badsrc.jsonl").unlink()

    (b / ".bf" / "state" / "orphan-loop.json").write_text('{"name":"orphan-loop","status":"failed"}\n')
    (b / ".bf" / "state" / "orphan-loop.json").chmod(0o600)
    (b / ".bf" / "state" / "orphan-dir").mkdir(mode=0o700)
    (b / ".bf" / "state" / "orphan-dir" / "state.txt").write_text("x")
    (b / ".bf" / "locks").mkdir(parents=True, mode=0o700, exist_ok=True)
    (b / ".bf" / "locks" / "loop-orphan-loop.lock").write_text("")
    (b / "logs" / "orphan-loop.jsonl").write_text("{}\n")
    (b / "logs" / "orphan-loop.jsonl").chmod(0o600)
    prune_dry = run_cli.json(["state", "--brain", str(b), "prune", "--dry-run"])
    assert prune_dry["dry_run"] is True
    assert "orphan-loop" in prune_dry["pruned"]["states"]
    assert "orphan-dir" in prune_dry["pruned"]["dirs"]
    assert "loop-orphan-loop.lock" in prune_dry["pruned"]["locks"]
    assert "orphan-loop" in prune_dry["pruned"]["logs"]
    assert (b / ".bf" / "state" / "orphan-loop.json").is_file()
    assert c.json(["state", "prune"])["dry_run"] is False
    assert not (b / ".bf" / "state" / "orphan-loop.json").exists()
    assert not (b / ".bf" / "state" / "orphan-dir").exists()
    assert not (b / ".bf" / "locks" / "loop-orphan-loop.lock").exists()
    assert not (b / "logs" / "orphan-loop.jsonl").exists()

    reset_dry = c.json(["state", "reset", "miss", "--dry-run"])
    assert (reset_dry["dry_run"], reset_dry["reset"]) == (True, ["miss"])
    reset_ok = c.json(["state", "reset", "miss"])
    assert (reset_ok["dry_run"], reset_ok["reset"]) == (False, ["miss"])
    # Reset anchors event_seq to latest instead of 0 so old events are not replayed.
    reset_doc = json.loads((b / ".bf" / "state" / "miss.json").read_text())
    assert (reset_doc["status"], reset_doc["event_seq"]) == ("idle", reset_ok["event_seq"])

    (b / "concepts" / "linker.md").write_text(
        "---\ntype: guide\nstatus: stable\n---\n# Linker\n\nSee [Topic A](topic-a.md).\n"
    )
    c.json(["build"])
    assert [it["ref"] for it in c.json(["query", "--links-to", "concepts/topic-a.md"])["items"]] == [
        "concepts/linker.md"
    ]
    assert c.json(["query", "Topic A", "--all-sources"])["count"] >= 1
    assert c.json(["state", "reset", "--all"])["reset"] == ["miss"]
    c.fail(["state", "reset"])
    c.fail(["state", "reset", "no-such"])

    _assert_sigterm_waiter(b)

    with pytest.raises(SystemExit) as help_exc:
        cli.run(["read", "--help"])
    assert help_exc.value.code == 0
    help_txt = capsys.readouterr().out
    assert "raw UTF-8 text" in help_txt
    assert "Maximum UTF-8 response size" in help_txt

    closed_io = io.StringIO("")
    closed_io.close()

    class _ErrTty:
        closed = False

        def isatty(self) -> bool:
            raise ValueError("closed fd")

    class _NoBuf:
        closed = False

        def isatty(self) -> bool:
            return False

    for bad_stdin in (None, closed_io, _ErrTty(), _NoBuf()):
        monkeypatch.setattr(sys, "stdin", bad_stdin)
        assert "stdin is closed" in c.fail(["ingest", "closed-src"])
        assert "stdin is closed" in c.fail(["emit", "closed.ev", "--data", "-"])

    with monkeypatch.context() as mp_w:
        mp_w.setattr(index_sync, "sync_all", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("cache readonly")))
        mp_w.setattr(
            index_sync, "sync_source_delta", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("cache readonly"))
        )
        (b / "concepts" / "warn-idx.md").write_text("---\ntype: guide\nstatus: stable\n---\n# Warn\n")
        bw_out, bw_err = c.out_err(["build"])
        assert "inaccessible file or directory" in json.loads(bw_out)["index_warning"]
        assert "bf: warning: inaccessible file or directory" in bw_err
        monkeypatch.setattr(sys, "stdin", _StdinBuf(b'[{"id":"w1","title":"W"}]\n'))
        iw_out, iw_err = c.out_err(["ingest", "warn-src"])
        assert "inaccessible file or directory" in json.loads(iw_out)["index_warning"]
        assert "bf: warning: inaccessible file or directory" in iw_err

    for empty_argv in (
        ["init", ""],
        ["init", "   "],
    ):
        run_cli.fail(empty_argv)
    for empty_b_argv in (
        ["ingest", "empty-src", "--schema", ""],
        ["query", "Topic", "--scope", ""],
        ["query", "Topic", "--type", ""],
        ["query", "Topic", "--status", ""],
        ["query", "Topic", "--tag", ""],
        ["query", "Topic", "--since", ""],
        ["query", "Topic", "--links-to", ""],
        ["query", "Topic", "--exclude", ""],
        ["emit", "empty.ev", "--data", ""],
        ["emit", "empty.ev", "--data", "   "],
    ):
        c.fail(empty_b_argv)

    with pytest.raises(SystemExit) as root_help:
        cli.run(["--help"])
    assert root_help.value.code == 0
    root_help_txt = capsys.readouterr().out
    assert "Start small (core):" in root_help_txt
    assert "Automate when ready (sensors, loops & supervision):" in root_help_txt
    assert root_help_txt.index("init") < root_help_txt.index("ingest")

    assert "bf state --help" in run_cli.fail(["state"])
    with pytest.raises(SystemExit) as st_help:
        cli.run(["state", "reset", "--help"])
    assert st_help.value.code == 0
    st_help_txt = capsys.readouterr().out
    assert "latest_event_seq" not in st_help_txt
    assert "event_seq" in st_help_txt

    dry_em = c.json(["emit", "wake.check", "--data", '{"id":"wk-1"}', "--dedupe", "--dry-run"])
    assert (dry_em["ok"], dry_em["dry_run"], dry_em["deduped"]) == (True, True, False)
    ev_out = c.json(["emit", "wake.check", "--data", '{"id":"ev-1"}', "--dedupe"])
    assert (ev_out["ok"], ev_out["deduped"]) == (True, False)
    assert "scheduled" not in ev_out
    c.fail(["emit", "wake.check", "--in", "30m", "--at", "2026-12-01T09:00:00Z"])

    ev_j = c.json(["events"])
    assert ev_j["ok"] is True
    assert "pending_timers" not in ev_j
    assert "Events: f20" in c.text(["events", "--format", "text"])
    c.text(["events", "--format", "jsonl", "-n", "1"])
    assert c.json(["events", "--all-kinds", "--since", "0", "-n", "1"])["items"][0]["seq"] == 1
    assert c.json(["events", "--since", "999999"])["items"] == []
    for bad_ev in (
        ["events", "--timers"],
        ["events", "--kind", ""],
        ["events", "--source", ""],
        ["events", "--since", "-5"],
    ):
        c.fail(bad_ev)
    assert "exceeds" in c.fail(
        ["emit", "loop.big", "--data", '{"x":"' + ("a" * (events.MAX_EVENT_LINE + 16)) + '"}'], code=1
    )
    monkeypatch.setattr(sys, "stdin", _StdinBuf(b"x" * (events.MAX_EVENT_LINE + 16)))
    assert "exceeds" in c.fail(["emit", "loop.big", "--data", "-"], code=1)

    assert c.json(["pause", "waiter", "--dry-run"])["paused"] == ["waiter"]
    p_out = c.json(["pause", "waiter", "--for", "2h"])
    assert p_out["paused"] == ["waiter"]
    assert p_out["paused_until"]
    assert "paused" in c.text(["status", "--format", "text"])
    assert c.json(["resume", "waiter", "--dry-run"])["resumed"] == ["waiter"]
    assert c.json(["resume", "waiter"])["resumed"] == ["waiter"]
    for bad_p in (["pause"], ["pause", "waiter", "--for", "0s"], ["resume"]):
        c.fail(bad_p)


def test_python_m_bf_entrypoint_and_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, run_cli: CliRunner, capsys: pytest.CaptureFixture[str]
) -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "bf", "--version"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0
    assert proc.stdout.strip() == __version__

    b = tmp_path / "entry"
    monkeypatch.setattr(sys, "argv", ["bf", "init", str(b)])
    with pytest.raises(SystemExit) as exc:
        bf_main()
    assert exc.value.code == 0
    capsys.readouterr()

    (b / "bf.yaml").write_text(f"version: {FORMAT}\nname: entry\nloops:\n  echo-p:\n    run: [echo, base]\n")
    dry_p = run_cli.json(["--brain", str(b), "run", "echo-p", "--dry-run", "--", "--flag"])
    assert dry_p["results"][0]["argv"][-1] == "--flag"

    fifo_p = tmp_path / "in.fifo"
    os.mkfifo(fifo_p)
    assert "regular file" in run_cli.bind(b).fail(["ingest", "src1", "--input", str(fifo_p)])

    with monkeypatch.context() as mp:
        mp.setattr("os.name", "nt")
        with pytest.raises(SystemExit) as nt_exc:
            bf_main()
        assert "Linux or macOS" in str(nt_exc.value)


def test_cli_validation_order_jsonl_hints_and_broken_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, run_cli: CliRunner
) -> None:
    """Bad CLI args exit 2 BEFORE brain/config lookup or I/O; jsonl query hints; broken status keeps inside_brain."""
    non_brain = tmp_path / "not-a-brain"
    non_brain.mkdir()
    broken = tmp_path / "broken-brain"
    broken.mkdir()
    (broken / "bf.yaml").write_text("version: 999\nname: broken\n")
    monkeypatch.delenv("BF_BRAIN", raising=False)
    monkeypatch.chdir(broken)

    for target_brain in (non_brain, broken):
        cb = run_cli.bind(target_brain)
        for argv in (
            ["pause"],
            ["pause", "a", "--all"],
            ["pause", "a", "--for", "0s"],
            ["resume"],
            ["state", "reset"],
            ["state", "show", ""],
            ["state", "show", "BAD_NAME"],
            ["state", "show", "../bf"],
            ["run"],
            ["events", "--since", "-1"],
            ["events", "--kind", "BAD"],
            ["events", "--source", "BAD"],
            ["events", "--limit", "0"],
            ["emit", "BAD KIND"],
            ["check", "--limit", "0"],
            ["review", "--limit", "0"],
            ["review", "--ref", ""],
            ["review", "--ref", "#frag"],
            ["read", ""],
            ["read", "#anchor"],
            ["read", "#"],
            ["read", "concepts/a.md", "concepts/b.md", "--format", "raw"],
            ["read", "concepts/a.md", ""],
            ["read", "concepts/a.md", "#frag"],
            ["ingest", "src1", "--input", ""],
            ["ingest", "BAD_SRC", "--input", str(tmp_path / "missing.json")],
            ["query"],
            ["query", "--limit", "0"],
            ["query", "--tag", "  "],
            ["status", "--watch", "0.1"],
            ["status", "--watch", "3601"],
            ["status", "--watch", "--format", "json"],
            ["status", "--watch", "--check"],
        ):
            cb.fail(argv)

    c_brk = run_cli.bind(broken)
    st_broken = c_brk.json(["status"])
    assert (st_broken["ok"], st_broken["inside_brain"]) == (False, True)
    assert any("version" in p for p in st_broken["problems"])

    (broken / ".bf" / "state").mkdir(parents=True, mode=0o700)
    (broken / ".bf").chmod(0o700)
    (broken / ".bf" / "state").chmod(0o700)
    ev_bad = broken / ".bf" / "state" / events.EVENTS_FILE
    ev_bad.write_text("{}\n")
    ev_bad.chmod(0o644)
    try:
        st_double = c_brk.json(["status"])
        assert (st_double["ok"], st_double["events_seq"]) == (False, 0)
        assert len(st_double["problems"]) >= 2
    finally:
        ev_bad.chmod(0o600)

    qb = tmp_path / "qhint"
    run_cli.json(["init", str(qb)])
    cq = run_cli.bind(qb)
    (qb / "bf.yaml").write_text(f"version: {FORMAT}\nname: qhint\nsources:\n  telemetry:\n    search: exclude\n")
    (qb / ".bf" / "cache" / "index.sqlite3").unlink()
    (qb / "concepts" / "extra.md").write_text("---\ntype: guide\nstatus: stable\n---\n# Extra\n")
    _, q_err = cq.out_err(["query", "welcome", "--format", "jsonl"])
    assert "1 excluded source(s)" in q_err
    assert "search index stale" in q_err
    _, rev_err = cq.out_err(["review", "--format", "jsonl"])
    assert "unbuilt notes in concepts" in rev_err
    cq.fail(["read", "#only-fragment"])

    seen_calls: list[tuple[str, tuple[object, ...]]] = []

    def _fake_watch_status(st: Store, *, interval: float = 2.0, color: bool | None = None) -> int:
        seen_calls.append(("status", (st.root.name, interval, isinstance(color, bool))))
        return 0

    def _fake_serve(st: Store, *, fmt: str = "auto", color: bool | None = None, theme: str = "auto") -> dict[str, int]:
        del theme
        seen_calls.append(("watch", (st.root.name, fmt, isinstance(color, bool))))
        return {"exit_code": 0}

    with monkeypatch.context() as mp_w:
        mp_w.setattr(status_mod, "watch_status", _fake_watch_status)
        mp_w.setattr(watch_mod, "serve", _fake_serve)
        cq.text(["status", "--watch"])
        cq.text(["status", "--watch", "1.5", "--format", "text"])
        cq.text(["watch", "--format", "live"])
    assert seen_calls == [
        ("status", ("qhint", 2.0, True)),
        ("status", ("qhint", 1.5, True)),
        ("watch", ("qhint", "live", True)),
    ]

    with monkeypatch.context() as mp_c:
        mp_c.delenv("NO_COLOR", raising=False)
        mp_c.setenv("FORCE_COLOR", "1")
        assert "\033[1;32mHEALTHY\033[0m" in cq.text(["status", "--format", "text"])
        for argv in (
            ["--no-color", "status", "--format", "text", "--brain", str(qb)],
            ["status", "--no-color", "--format", "text", "--brain", str(qb)],
        ):
            assert "\033[" not in run_cli.text(argv)


def test_cli_state_show_read_only_and_exit_codes(tmp_path: Path, run_cli: CliRunner) -> None:
    """`bf state show LOOP` supports `--brain` before/after `show`, never mutates disk, and maps exit codes 0/1/2."""
    b = tmp_path / "show-cli"
    b.mkdir()
    (b / "bf.yaml").write_text(
        f"version: {FORMAT}\n"
        "name: show-cli\n"
        "loops:\n"
        "  alpha:\n"
        f"    run: [{sys.executable!r}, -c, 'import json; print(json.dumps({{\"cursor\": 7}}))']\n"
    )
    mtime_before = b.stat().st_mtime_ns
    c = run_cli.bind(b)

    for argv in (["state", "show", "alpha", "--brain", str(b)], ["state", "--brain", str(b), "show", "alpha"]):
        out = run_cli.json(argv)
        assert (out["ok"], out["brain"], out["loop"], out["exists"]) == (True, "show-cli", "alpha", False)
        assert (out["state"]["status"], out["state"]["updated"], out["state"]["event_seq"]) == ("idle", "", 0)
    assert not (b / ".bf").exists()
    assert b.stat().st_mtime_ns == mtime_before

    assert "unknown loop" in c.fail(["state", "show", "unknown-loop"])
    assert not (b / ".bf").exists()

    c.json(["run", "alpha"])
    st_file = b / ".bf" / "state" / "alpha.json"
    st_mtime = st_file.stat().st_mtime_ns
    shown = c.json(["state", "show", "alpha"])
    assert (shown["exists"], shown["state"]["status"], shown["state"]["last_run"]) == (True, "ok", {"cursor": 7})
    assert shown["state"]["last_success"] != ""
    assert st_file.stat().st_mtime_ns == st_mtime

    st_file.write_text("[]\n")
    st_file.chmod(0o600)
    assert "expected a JSON object" in c.fail(["state", "show", "alpha"], code=1)


def test_cli_read_format_text_and_max_bytes(tmp_path: Path, run_cli: CliRunner) -> None:
    """`bf read --format text` renders notes, `#anchor` sections, memory records, and attachments within `--max-bytes`."""
    b = tmp_path / "read-text"
    run_cli.json(["init", str(b), "--name", "read-text"])
    c = run_cli.bind(b)

    (b / "concepts" / "guide.md").write_text(
        "---\n"
        "type: guide\n"
        "status: stable\n"
        "updated: 2026-12-01\n"
        "tags: [alpha, beta]\n"
        "url: https://example.test/guide\n"
        "---\n"
        "# Guide Title\n\n"
        "Intro paragraph.\n\n"
        "## Details {#details}\n\n"
        "Detailed section text.\n",
        encoding="utf-8",
    )
    bundle = b / "actions" / "demo-bundle"
    bundle.mkdir(parents=True)
    (bundle / "index.md").write_text(
        "---\ntype: action\nstatus: open\ncreated: 2026-12-01\n---\n# Bundle\n", encoding="utf-8"
    )
    (bundle / "notes.txt").write_text("Raw attachment body.\n", encoding="utf-8")
    c.json(["build"])

    rec_file = tmp_path / "memos.json"
    rec_file.write_text(
        json.dumps(
            [
                {
                    "id": "m1",
                    "title": "Memo One",
                    "text": "Memory body text.",
                    "tags": ["ops"],
                    "url": "https://example.test/m1",
                }
            ]
        ),
        encoding="utf-8",
    )
    c.json(["ingest", "memos", "--input", str(rec_file)])

    note_out = c.text(["read", "concepts/guide.md", "--format", "text", "--no-color"])
    assert "Guide Title  concepts/guide.md" in note_out
    assert "kind=note  type=guide  status=stable  updated=2026-12-01  tags=alpha,beta" in note_out
    assert "url=https://example.test/guide" in note_out
    assert "Intro paragraph." in note_out

    sec_out = c.text(["read", "concepts/guide.md#details", "--format", "text", "--no-color"])
    assert "Details  concepts/guide.md#details" in sec_out
    assert "Detailed section text." in sec_out

    file_out = c.text(["read", "actions/demo-bundle/notes.txt", "--format", "text", "--no-color"])
    assert "actions/demo-bundle/notes.txt" in file_out
    assert "Raw attachment body." in file_out

    rec_out = c.text(["read", "memos:m1", "--format", "text", "--no-color"])
    assert "Memo One  memos:m1" in rec_out
    assert "kind=memory" in rec_out
    assert "tags=ops" in rec_out
    assert "Memory body text." in rec_out

    cap_out, cap_err = c.out_err(["read", "concepts/guide.md", "--format", "text", "--max-bytes", "32", "--no-color"])
    assert len(cap_out.encode("utf-8")) <= 32
    assert "truncated output to 32 bytes" in cap_err


def test_cli_batch_read_and_targeted_review_ref(tmp_path: Path, run_cli: CliRunner) -> None:
    """Batch `bf read` and targeted `bf review --ref` preserve single-target contracts and enforce exit codes 0/1/2."""
    b = tmp_path / "batch-cli"
    run_cli.json(["init", str(b), "--name", "batch-cli"])
    c = run_cli.bind(b)

    (b / "concepts" / "guide.md").write_text(
        "---\ntype: guide\nstatus: stable\nupdated: 2020-01-01\nstale_after: 30d\n---\n"
        "# Guide Title\n\nIntro paragraph.\n\n## Details {#details}\n\nDetailed section text.\n\n- [ ] Guide task\n",
        encoding="utf-8",
    )
    today_s = datetime.now(UTC).date().isoformat()
    (b / "concepts" / "fresh.md").write_text(
        f"---\ntype: guide\nstatus: stable\nupdated: {today_s}\n---\n# Fresh\n\nFresh body.\n",
        encoding="utf-8",
    )
    (b / "concepts" / "other-stale.md").write_text(
        "---\ntype: guide\nstatus: stable\nupdated: 2020-01-01\nstale_after: 30d\n---\n# Other Stale\n\n- [ ] Other\n",
        encoding="utf-8",
    )
    c.json(["build"])

    rec_file = tmp_path / "memos.json"
    rec_file.write_text(json.dumps([{"id": "m1", "title": "Memo One", "text": "Memory body."}]), encoding="utf-8")
    c.json(["ingest", "memos", "--input", str(rec_file)])

    # Single target stays 100% identical (no batch wrapper).
    single = c.json(["read", "concepts/guide.md"])
    assert (single["ok"], single["kind"]) == (True, "note")
    assert "results" not in single

    # Multiple targets deduplicate preserving order and return structured batch JSON.
    batch_ok = c.json(["read", "concepts/guide.md", "concepts/guide.md#details", "memos:m1", "concepts/guide.md"])
    assert (batch_ok["ok"], batch_ok["brain"], batch_ok["count"], batch_ok["found"], batch_ok["missing"]) == (
        True,
        "batch-cli",
        3,
        3,
        0,
    )
    assert [r["kind"] for r in batch_ok["results"]] == ["note", "section", "memory"]

    # Batch supports --outline, --full, and per-target --max-bytes.
    batch_ol = c.json(["read", "concepts/guide.md", "memos:m1", "--outline"])
    assert batch_ol["ok"] is True
    assert [r["kind"] for r in batch_ol["results"]] == ["outline", "outline"]

    batch_cap = c.json(["read", "concepts/guide.md", "concepts/fresh.md", "--full", "--max-bytes", "320"])
    assert (batch_cap["ok"], batch_cap["results"][0]["truncated"]) == (True, True)

    # Missing target records per-item error and exits 1 while keeping found targets intact.
    batch_miss = c.json(["read", "concepts/guide.md", "concepts/missing.md", "memos:m1"], code=1)
    assert (batch_miss["ok"], batch_miss["count"], batch_miss["found"], batch_miss["missing"]) == (False, 3, 2, 1)
    assert batch_miss["results"][1] == {
        "ok": False,
        "target": "concepts/missing.md",
        "error": "note concepts/missing.md not found",
    }

    # --format text separates items with blank-line `---` divider and formats errors calmly.
    txt_ok = c.text(["read", "concepts/guide.md", "memos:m1", "--format", "text", "--no-color"])
    assert "Guide Title  concepts/guide.md" in txt_ok
    assert "\n\n---\n\n" in txt_ok
    assert "Memo One  memos:m1" in txt_ok

    txt_miss = c.text(["read", "concepts/guide.md", "concepts/missing.md", "--format", "text", "--no-color"], code=1)
    assert "\n\n---\n\nERROR  concepts/missing.md  note concepts/missing.md not found\n" in txt_miss

    cap_out, cap_err = c.out_err(
        ["read", "concepts/guide.md", "memos:m1", "--format", "text", "--max-bytes", "32", "--no-color"]
    )
    assert "\n\n---\n\n" in cap_out
    assert "truncated output to 32 bytes" in cap_err

    # --format raw with multiple targets, disallowed path, and >100 targets all exit 2.
    assert "single target" in c.fail(["read", "concepts/guide.md", "memos:m1", "--format", "raw"])
    c.fail(["read", "concepts/guide.md", "README.md"])
    assert "too many targets" in c.fail(["read", *(f"concepts/n{i}.md" for i in range(101))])

    # Targeted `bf review --ref` filters review to requested note(s) across JSON, JSONL, and text.
    rev_ref = c.json(["review", "--ref", "concepts/guide.md", "--ref", "/concepts/fresh.md"])
    assert (rev_ref["ok"], rev_ref["refs"], rev_ref["total_stale"], rev_ref["total_tasks_open"]) == (
        True,
        ["concepts/guide.md", "concepts/fresh.md"],
        1,
        1,
    )
    assert [it["ref"] for it in rev_ref["stale"]] == ["concepts/guide.md"]

    rev_txt = c.text(["review", "--ref", "concepts/guide.md", "--format", "text", "--no-color"])
    assert "Review (1 ref): batch-cli" in rev_txt
    assert "concepts/guide.md" in rev_txt
    assert "concepts/other-stale.md" not in rev_txt

    assert [r["ref"] for r in c.jsonl(["review", "--ref", "concepts/guide.md", "--format", "jsonl"])] == [
        "concepts/guide.md"
    ]

    # Missing compiled ref fails closed with exit 1; invalid/disallowed ref fails with exit 2.
    assert "not found in compiled notes" in c.fail(["review", "--ref", "concepts/missing.md"], code=1)
    c.fail(["review", "--ref", "concepts/guide.md#details"])
    c.fail(["review", "--ref", "README.md"])


def test_cli_state_ack_removed_kv_and_query_until_repeatable_scope(
    tmp_path: Path, run_cli: CliRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify removed `bf state ack` exits 2, exercise `bf state kv` & `reset --errors`, and `bf query --until` + `-s`."""
    monkeypatch.setenv("NO_COLOR", "1")
    b = tmp_path / "cli-up"
    run_cli.json(["init", str(b), "--name", "cli-up"])
    c = run_cli.bind(b)

    # Configure a loop and seed dead-lettered state.
    (b / "bf.yaml").write_text(
        f"version: {FORMAT}\nname: cli-up\nloops:\n  triage:\n    run: [{sys.executable!r}, -c, 'pass']\n"
    )
    c.fail(["state", "ack", "triage"], code=2)

    st_dir = b / ".bf" / "state"
    st_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    st_file = st_dir / "triage.json"
    st_file.write_text(
        json.dumps(
            {
                "name": "triage",
                "status": "failed",
                "event_seq": 55,
                "runs": 12,
                "last_success": "2026-12-01T10:00:00Z",
                "dead_lettered": 3,
                "last_dead_letter_seq": 42,
                "first_failed_at": "2026-12-01T10:05:00Z",
                "consecutive_failures": 2,
                "error": "boom",
            }
        )
        + "\n"
    )
    st_file.chmod(0o600)

    dry_res = run_cli.json(["state", "--brain", str(b), "reset", "triage", "--errors", "--dry-run"])
    assert (dry_res["dry_run"], dry_res["errors_only"]) == (True, True)
    assert json.loads(st_file.read_text())["dead_lettered"] == 3

    rst_res = run_cli.json(["state", "--brain", str(b), "reset", "triage", "--errors"])
    assert (rst_res["ok"], rst_res["reset"], rst_res["errors_only"]) == (True, ["triage"], True)
    saved = json.loads(st_file.read_text())
    assert (
        saved["dead_lettered"],
        saved["last_dead_letter_seq"],
        saved["first_failed_at"],
        saved["event_seq"],
        saved["runs"],
    ) == (0, 0, "", 55, 12)

    # `bf state kv` CLI round-trip (set/get/del, --brain, json/text/raw, error codes).
    kv_dry = run_cli.json(
        ["state", "kv", "--brain", str(b), "set", "--loop", "triage", "cursor", "42", "--json", "--dry-run"]
    )
    assert (kv_dry["dry_run"], kv_dry["value"]) == (True, 42)
    assert not (st_dir / "triage" / "kv.json").exists()

    kv_set = run_cli.json(["state", "kv", "--brain", str(b), "set", "--loop", "triage", "cursor", "42", "--json"])
    assert (kv_set["ok"], kv_set["key"], kv_set["value"], kv_set["dry_run"]) == (True, "cursor", 42, False)
    assert c.text(["state", "kv", "get", "--loop", "triage", "cursor", "--format", "text"]).strip() == (
        "State kv: triage (cli-up)\n  cursor=42"
    )
    assert c.text(["state", "kv", "get", "--loop", "triage", "cursor", "--format", "raw"]).strip() == "42"
    assert c.json(["state", "kv", "get", "--loop", "triage"])["items"] == {"cursor": 42}
    assert c.json(["state", "kv", "del", "--loop", "triage", "cursor"])["deleted"] is True
    assert c.json(["state", "kv", "get", "--loop", "triage", "cursor"])["exists"] is False

    for bad_kv in (
        ["state", "kv", "get", "--loop", "missing"],
        ["state", "kv", "set", "--loop", "triage", "bad key", "v"],
        ["state", "kv", "set", "--loop", "triage", "x", "{bad", "--json"],
    ):
        c.fail(bad_kv)

    # Corrupt KV file fails closed with exit 1.
    kv_file = st_dir / "triage" / "kv.json"
    kv_file.write_text("{corrupt\n")
    kv_file.chmod(0o600)
    assert "bf:" in c.fail(["state", "kv", "get", "--loop", "triage"], code=1)

    # CLI `bf query --until` and repeatable `-s/--scope`.
    (b / "concepts" / "oct.md").write_text(
        "---\ntype: guide\nstatus: stable\nupdated: 2026-10-15\n---\n# Oct\n\nneedle\n"
    )
    (b / "projects" / "nov.md").write_text(
        "---\ntype: project\nstatus: active\nupdated: 2026-11-15\n---\n# Nov\n\nneedle\n"
    )
    (b / "actions" / "dec.md").write_text(
        "---\ntype: action\nstatus: open\ncreated: 2026-12-01\n---\n# Dec\n\nneedle\n"
    )
    c.json(["build"])

    assert {it["ref"] for it in c.json(["query", "needle", "-s", "concepts", "-s", "projects"])["items"]} == {
        "concepts/oct.md",
        "projects/nov.md",
    }
    assert {
        it["ref"] for it in c.json(["query", "needle", "--since", "2026-10-01", "--until", "2026-11-15"])["items"]
    } == {
        "concepts/oct.md",
        "projects/nov.md",
    }
    q_txt = c.text(["query", "--until", "2026-10-31", "--format", "text"])
    assert "concepts/oct.md" in q_txt
    assert "projects/nov.md" not in q_txt
    assert "actions/dec.md" not in q_txt

    for bad_q in (
        ["query", "--until", ""],
        ["query", "--since", "2026-12-01", "--until", "2026-11-01"],
        ["query", "-s", "concepts", "-s", ""],
    ):
        c.fail(bad_q)


def test_format_shorthand_and_compact_text_renderers(tmp_path: Path, run_cli: CliRunner) -> None:
    """`-f`/`--format`, compact text renderers, and memory `bytes`/`~size` hints work end-to-end."""
    store = make_brain(tmp_path, "fmt-ux", yaml_extra="loops:\n  sync:\n    when: 1h\n    run: [echo, ok]\n")
    records.ingest(store, "issues", json.dumps([{"id": "1", "title": "Launch bug", "text": "Fix timeout."}]).encode())
    assert engine.build(store)["ok"] is True

    c = run_cli.bind(store.root)
    st_txt = c.text(["status", "--loops", "-f", "text", "--no-color"])
    assert "every 1h" in st_txt
    assert "every 3600" not in st_txt
    assert c.json(["status", "-f", "json"])["brain"] == "fmt-ux"
    q_txt = c.text(["query", "timeout", "-f", "text", "--no-color"])
    assert "issues:1" in q_txt
    assert "~12 B" in q_txt

    st_show = render_text.format_state_show_text(
        {
            "brain": "fmt-ux",
            "loop": "sync",
            "exists": True,
            "state": {"status": "ok", "last_run": {"records": 5, "added": 2, "updated": 1}},
        }
    )
    assert "last_run: +2 ~1 (5 total)" in st_show
    assert '{"added"' not in st_show

    logs_scoped = render_text.format_logs_text(
        {
            "brain": "fmt-ux",
            "loop": "sync",
            "total": 1,
            "items": [
                {
                    "time": "2026-12-05T10:00:00Z",
                    "severity": "ERROR",
                    "loop": "sync",
                    "run": "sync-1-abcdef",
                    "message": "boom",
                    "exit_code": 1,
                }
            ],
        }
    )
    assert "LOOP" not in logs_scoped
    assert "run=sync-1-abcdef" not in logs_scoped
    assert "exit=1" in logs_scoped

    ev_txt = render_text.format_events_text(
        {
            "brain": "fmt-ux",
            "total": 1,
            "items": [
                {
                    "seq": 1,
                    "time": "2026-12-05T10:00:00Z",
                    "kind": "notes.built",
                    "source": "bf",
                    "data": {"notes": 3, "written": 1},
                }
            ],
        }
    )
    assert "notes=3 written=1" in ev_txt

    ol_txt = render_read.format_read_text(
        {
            "kind": "outline",
            "target_kind": "note",
            "ref": "concepts/welcome.md",
            "title": "Welcome",
            "lines": 10,
            "bytes": 200,
            "headings": [
                {"level": 1, "id": "welcome", "title": "Welcome", "lines": 10, "bytes": 200},
                {"level": 2, "id": "start", "title": "Start", "lines": 5, "bytes": 100},
            ],
        }
    )
    assert "#welcome" not in ol_txt
    assert "#start" in ol_txt

    rev_more = render_text.format_review_text(
        {
            "ok": True,
            "brain": "fmt-ux",
            "total_stale": 1,
            "total_tasks_open": 0,
            "stale": [
                {
                    "ref": "projects/p.md",
                    "reasons": ["newer_evidence"],
                    "newer": ["issues:1"],
                    "newer_truncated": True,
                }
            ],
        }
    )
    assert "newer: issues:1 (+more)" in rev_more
