"""Tests for the bf v20 CLI surface, JSON/JSONL/text/raw outputs, sanitized stderr, and exit codes (0/1/2/130/143)."""

from __future__ import annotations

import io
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from bf import __version__, cli, events, index
from bf import main as bf_main
from bf.models import FORMAT, MAX_BATCH, NOTES_FILE
from bf.storage import Store


def test_cli_commands_and_exit_codes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    dot_dir = tmp_path / "dot-brain"
    dot_dir.mkdir()
    monkeypatch.chdir(dot_dir)
    assert cli.run(["init", "."]) == 0
    dot_reply = json.loads(capsys.readouterr().out)
    assert dot_reply == {"ok": True, "brain": "dot-brain", "path": str(dot_dir.resolve())}
    monkeypatch.chdir(tmp_path)

    target = tmp_path / "my-brain"
    assert cli.run(["init", str(target), "--name", "cli-demo"]) == 0
    init_reply = json.loads(capsys.readouterr().out)
    assert init_reply == {"ok": True, "brain": "cli-demo", "path": str(target.resolve())}

    stdin_payload = b'[{"id":"m-1","title":"Stdin item","text":"hello"}]\n'
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(stdin_payload), encoding="utf-8"))
    assert cli.run(["ingest", "notes-feed", "--brain", str(target)]) == 0
    ing_reply = json.loads(capsys.readouterr().out)
    assert (ing_reply["ok"], ing_reply["source"], ing_reply["added"], ing_reply["dry_run"]) == (
        True,
        "notes-feed",
        1,
        False,
    )

    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(stdin_payload), encoding="utf-8"))
    assert cli.run(["ingest", "notes-feed", "--schema", "missing", "--brain", str(target)]) == 1
    assert "explicitly requested schema not found" in capsys.readouterr().err

    (target / "schemas" / "shared.json").write_text('{"type":"object","required":["owner"]}\n')
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(stdin_payload), encoding="utf-8"))
    assert cli.run(["ingest", "notes-feed", "--schema", "shared", "--brain", str(target)]) == 1
    assert "missing required 'owner'" in capsys.readouterr().err

    batch_file = tmp_path / "batch.json"
    batch_file.write_text('[{"id":"m-2","title":"File item","owner":"alice"}]\n')
    assert (
        cli.run(
            [
                "ingest",
                "notes-feed",
                "--input",
                str(batch_file),
                "--schema",
                "shared",
                "--dry-run",
                "--brain",
                str(target),
            ]
        )
        == 0
    )
    dry_reply = json.loads(capsys.readouterr().out)
    assert (dry_reply["added"], dry_reply["dry_run"]) == (1, True)

    assert cli.run(["ingest", "notes-feed", "--input", str(tmp_path / "missing.json"), "--brain", str(target)]) == 1
    assert "bf: cannot read input file" in capsys.readouterr().err

    class _TtyStdin(io.StringIO):
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr(sys, "stdin", _TtyStdin(""))
    assert cli.run(["ingest", "notes-feed", "--brain", str(target)]) == 2
    assert "stdin is a terminal" in capsys.readouterr().err

    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"x" * (MAX_BATCH + 1)), encoding="utf-8"))
    assert cli.run(["ingest", "notes-feed", "--brain", str(target)]) == 1
    assert "exceeds" in capsys.readouterr().err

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
        assert cli.run(removed_cmd) == 2, removed_cmd
        capsys.readouterr()

    act_dir = target / "actions" / "audit-cli"
    (act_dir / "inputs").mkdir(parents=True)
    (act_dir / "inputs" / "raw.md").write_text("# Ignored attachment\n")
    (act_dir / "index.md").write_text(
        "---\ntype: action\nstatus: open\ncreated: 2026-11-16\n---\n\n# Audit CLI\n\n- [ ] Check help text\n"
    )
    assert cli.run(["build", "--dry-run", "--brain", str(target)]) == 0
    b_dry = json.loads(capsys.readouterr().out)
    assert (b_dry["ok"], b_dry["dry_run"], b_dry["notes"], b_dry["written"]) == (True, True, 2, 1)
    assert cli.run(["build", "--brain", str(target)]) == 0
    b_real = json.loads(capsys.readouterr().out)
    assert (b_real["ok"], b_real["dry_run"], b_real["notes"]) == (True, False, 2)

    assert cli.run(["--brain", str(target), "read", "bf:///concepts/welcome.md#conventions"]) == 0
    assert "{rel=...}" in json.loads(capsys.readouterr().out)["text"]
    assert cli.run(["read", "concepts/welcome.md", "--format", "raw", "--brain", str(target)]) == 0
    assert "# Welcome" in capsys.readouterr().out
    assert (
        cli.run(
            [
                "--brain",
                str(target),
                "read",
                "bf:///concepts/welcome.md#conventions",
                "--brain",
                str(tmp_path / "other"),
            ]
        )
        == 2
    )
    assert "conflicting --brain" in capsys.readouterr().err
    assert cli.run(["read", "concepts/welcome.md", "--brain", ""]) == 2
    assert "empty" in capsys.readouterr().err
    assert cli.run(["--brain", str(target), "init", str(tmp_path / "b2")]) == 2
    assert "does not accept --brain" in capsys.readouterr().err

    assert cli.run(["read", "--brain", str(target)]) == 2
    capsys.readouterr()
    assert cli.run(["read", "notes-feed:m-1#.title", "--brain", str(target)]) == 2
    capsys.readouterr()

    assert cli.run(["query", "Conventions", "-s", "concepts", "-n", "5", "--brain", str(target)]) == 0
    q_fts = json.loads(capsys.readouterr().out)
    assert q_fts["engine"] == "fts5"
    assert q_fts["count"] >= 1
    assert q_fts["truncated"] is False

    assert cli.run(["query", "--kind", "note", "--format", "text", "--brain", str(target)]) == 0
    assert "concepts/welcome.md" in capsys.readouterr().out

    assert cli.run(["query", "--brain", str(target), "--", "-unknown"]) == 0
    capsys.readouterr()

    assert cli.run(["query", "--brain", str(target)]) == 2
    assert "pass QUERY or at least one filter" in capsys.readouterr().err
    assert cli.run(["review", "--brain", str(target), "--", "extra"]) == 2
    capsys.readouterr()

    (target / "bf.yaml").write_text(
        f"version: {FORMAT}\nname: cli-demo\nloops:\n  check-a:\n    run: [bf, check]\n  check-b:\n    run: [bf, check]\n"
    )
    assert cli.run(["run", "--brain", str(target)]) == 2
    capsys.readouterr()
    assert cli.run(["run", "check-a", "--due", "--brain", str(target)]) == 2
    capsys.readouterr()
    assert cli.run(["run", "--due", "--brain", str(target), "--", "x"]) == 2
    capsys.readouterr()
    assert cli.run(["run", "--all", "--brain", str(target), "--", "x"]) == 2
    capsys.readouterr()
    assert cli.run(["run", "--dry-run", "check-*", "--brain", str(target)]) == 0
    glob_out = json.loads(capsys.readouterr().out)
    assert glob_out["dry_run"] is True
    assert [r["loop"] for r in glob_out["results"]] == ["check-a", "check-b"]
    assert cli.run(["run", "--dry-run", "--all", "--brain", str(target)]) == 0
    assert json.loads(capsys.readouterr().out)["ran"] == 2
    assert cli.run(["--brain", str(target), "run", "--due"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True

    assert cli.run(["check", "--brain", str(target)]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True

    assert cli.run(["status", "--brain", str(target)]) == 0
    st_out = json.loads(capsys.readouterr().out)
    assert st_out["ok"] is True
    assert set(st_out["counts"]) == {"notes", "memories", "sources", "loops"}
    assert st_out["counts"]["notes"] == 2
    assert st_out["attention"] == []
    assert "loops" not in st_out
    assert cli.run(["status", "--loops", "--brain", str(target)]) == 0
    assert "check-a" in json.loads(capsys.readouterr().out)["loops"]
    assert cli.run(["status", "--format", "text", "--brain", str(target)]) == 0
    assert "HEALTHY" in capsys.readouterr().out
    assert cli.run(["status", "--check", "--brain", str(target)]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True

    assert (
        cli.run(
            [
                "emit",
                "custom.ping",
                "--source",
                "agent",
                "--data",
                '{"id":"p1","x":1}',
                "--dry-run",
                "--brain",
                str(target),
            ]
        )
        == 0
    )
    em_dry = json.loads(capsys.readouterr().out)
    assert (em_dry["ok"], em_dry["dry_run"]) == (True, True)
    assert (
        cli.run(
            [
                "emit",
                "custom.ping",
                "--source",
                "agent",
                "--data",
                '{"id":"p1","x":1}',
                "--dedupe",
                "--brain",
                str(target),
            ]
        )
        == 0
    )
    em_out = json.loads(capsys.readouterr().out)
    assert (em_out["ok"], em_out["deduped"], em_out["dry_run"]) == (True, False, False)
    assert em_out["event"]["kind"] == "custom.ping"
    assert (
        cli.run(
            [
                "emit",
                "custom.ping",
                "--source",
                "agent",
                "--data",
                '{"id":"p1","x":1}',
                "--dedupe",
                "--brain",
                str(target),
            ]
        )
        == 0
    )
    em_dup = json.loads(capsys.readouterr().out)
    assert em_dup["deduped"] is True
    assert em_dup["event"]["seq"] == em_out["event"]["seq"]
    assert cli.run(["emit", "custom.ping", "--dedupe", "--brain", str(target)]) == 2
    assert "requires a non-empty string 'id'" in capsys.readouterr().err
    assert cli.run(["emit", "custom.default", "--brain", str(target)]) == 0
    em_def = json.loads(capsys.readouterr().out)["event"]
    assert (em_def["source"], em_def["data"]) == ("bf", {})
    assert cli.run(["emit", "custom.ping", "--data", "{bad", "--brain", str(target)]) == 2
    capsys.readouterr()
    assert cli.run(["emit", "custom.ping", "--data", "[1,2]", "--brain", str(target)]) == 2
    capsys.readouterr()

    called_watch: list[tuple[Path, str]] = []

    def fake_watch_serve(store: Store, *, fmt: str = "auto", color: bool | None = None) -> dict[str, object]:
        del color
        called_watch.append((store.root, fmt))
        return {"ok": True, "brain": "cli-demo", "exit_code": 0 if len(called_watch) == 1 else 143}

    monkeypatch.setattr("bf.watch.serve", fake_watch_serve)
    assert cli.run(["watch", "--format", "jsonl", "--brain", str(target)]) == 0
    assert cli.run(["watch", "--brain", str(target)]) == 143
    assert called_watch == [(target.resolve(), "jsonl"), (target.resolve(), "auto")]

    assert cli.run(["review", "-n", "10", "--brain", str(target)]) == 0
    rv_ok = json.loads(capsys.readouterr().out)
    assert rv_ok["ok"] is True
    assert rv_ok["brain"] == "cli-demo"

    (target / "concepts" / "broken.md").write_text("---\nid: forbidden\n---\n# Bad\n")
    assert cli.run(["build", "--brain", str(target)]) == 1
    assert json.loads(capsys.readouterr().out)["problems"]
    assert cli.run(["check", "--brain", str(target)]) == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False
    (target / "memories" / "corrupt.jsonl").write_text('{"links":[{"to":"x"}]}\n{bad\n')
    (target / ".bf" / "cache" / index.INDEX_NAME).unlink(missing_ok=True)
    assert cli.run(["review", "--brain", str(target)]) == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False
    (target / "memories" / "corrupt.jsonl").unlink()

    assert cli.run(["--unknown-flag"]) == 2
    assert "bf: invalid input:" in capsys.readouterr().err
    assert cli.run(["query", "--sc", "concepts", "--brain", str(target)]) == 2
    assert "bf: invalid input:" in capsys.readouterr().err
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"[]"), encoding="utf-8"))
    assert cli.run(["ingest", "concepts", "--brain", str(target)]) == 2
    assert "reserved" in capsys.readouterr().err

    from bf import review as review_mod

    monkeypatch.setattr(review_mod, "review", lambda *_a, **_kw: (_ for _ in ()).throw(KeyboardInterrupt()))
    assert cli.run(["review", "--brain", str(target)]) == 130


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
            dl = time.monotonic() + 5.0
            while time.monotonic() < dl and not (b / "routines" / "waiter.up").exists():
                time.sleep(0.02)
            assert (b / "routines" / "waiter.up").exists()
            sig_proc.send_signal(signal.SIGTERM)
            assert sig_proc.wait(timeout=5) == 143
        finally:
            if sig_proc.poll() is None:
                sig_proc.kill()
                sig_proc.wait(timeout=2)


def test_cli_schema_state_formats_and_sigterm_exit_143(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("BF_BRAIN", raising=False)
    monkeypatch.setenv("NO_COLOR", "1")
    lazy_proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys; from bf import cli; assert cli.run(['schema', 'bf']) == 0; "
                "assert not any(m in sys.modules for m in ('bf.engine', 'bf.markdown', 'bf.query', 'bf.records', 'bf.index'))"
            ),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert lazy_proc.returncode == 0
    assert json.loads(lazy_proc.stdout)["title"] == "Config"
    assert cli.run(["schema"]) == 0
    assert set(json.loads(capsys.readouterr().out)) == {"bf", "record"}
    for bad_s in ("unknown", "evals", "concepts", "usages", ""):
        assert cli.run(["schema", bad_s]) == 2
        capsys.readouterr()
    assert cli.run(["--brain", str(tmp_path), "schema", "bf"]) == 2
    capsys.readouterr()
    assert cli.run(["init", str(tmp_path / "empty-name"), "--name", ""]) == 2
    capsys.readouterr()
    assert cli.run(["init", str(tmp_path / "bool-name"), "--name", "true", "--description", "Custom desc."]) == 0
    assert json.loads(capsys.readouterr().out)["brain"] == "true"
    assert "Custom desc." in (tmp_path / "bool-name" / "bf.yaml").read_text()
    assert cli.run(["init", str(tmp_path / "bad-desc"), "--description", "x" * 1025]) == 2
    capsys.readouterr()

    b = tmp_path / "f20"
    assert cli.run(["init", str(b), "--name", "f20"]) == 0
    capsys.readouterr()
    (b / "concepts" / "topic-a.md").write_text("---\ntype: architecture\nstatus: draft\n---\n\n# Topic A\n")
    (b / "projects" / "bundle-proj").mkdir(parents=True)
    (b / "projects" / "bundle-proj" / "index.md").write_text(
        "---\ntype: project\nstatus: active\ncreated: 2026-11-15\n---\n\n# Bundle Proj\n"
    )
    (b / "concepts" / "stale-tab.md").write_text(
        "---\ntype: guide\nstatus: stable\nupdated: 2020-01-01\nstale_after: 30d\n---\n\n# Stale\tTab\n"
    )
    assert cli.run(["build", "--brain", str(b)]) == 0
    capsys.readouterr()

    assert cli.run(["read", "concepts/topic-a.md", "--brain", str(b)]) == 0
    rd_rec = json.loads(capsys.readouterr().out)
    assert (rd_rec["ok"], rd_rec["kind"], rd_rec["record"]["ref"]) == (True, "note", "concepts/topic-a.md")
    assert cli.run(["read", "concepts/topic-a.md", "--format", "raw", "--brain", str(b)]) == 0
    assert "# Topic A" in capsys.readouterr().out
    assert cli.run(["read", "concepts/topic-a.md", "--format", "raw", "--max-bytes", "15", "--brain", str(b)]) == 0
    raw_cap = capsys.readouterr()
    assert len(raw_cap.out.encode("utf-8")) <= 15
    assert "truncated" in raw_cap.err
    assert cli.run(["read", "concepts/topic-a.md", "--full", "--max-bytes", "260", "--brain", str(b)]) == 0
    rd_cap = json.loads(capsys.readouterr().out)
    assert rd_cap["truncated"] is True
    assert "record" in rd_cap
    assert cli.run(["read", "concepts/topic-a.md", "--max-bytes", "140", "--brain", str(b)]) == 2
    assert "too small" in capsys.readouterr().err

    assert cli.run(["query", "--kind", "note", "-n", "1", "--format", "jsonl", "--brain", str(b)]) == 0
    q_trunc = capsys.readouterr()
    assert len(q_trunc.out.splitlines()) == 1
    assert "truncated" in q_trunc.err
    assert cli.run(["query", "--kind", "note", "--format", "jsonl", "--brain", str(b)]) == 0
    jsonl_rows = [json.loads(ln) for ln in capsys.readouterr().out.splitlines() if ln.strip()]
    assert any(r["ref"] == "concepts/topic-a.md" and "text" not in r for r in jsonl_rows)

    assert cli.run(["review", "--format", "jsonl", "--brain", str(b)]) == 0
    rev_jsonl = [json.loads(ln) for ln in capsys.readouterr().out.splitlines() if ln.strip()]
    assert any(r["ref"] == "concepts/stale-tab.md" for r in rev_jsonl)
    assert cli.run(["review", "--format", "tsv", "--brain", str(b)]) == 2
    capsys.readouterr()

    assert cli.run(["check", "--all", "--strict", "--brain", str(b)]) == 0
    chk = json.loads(capsys.readouterr().out)
    assert chk["ok"] is True
    assert chk["scope"] == "all"
    assert chk["counts"]["notes"] == 4
    assert cli.run(["check", "--only", "notes", "--format", "text", "--brain", str(b)]) == 0
    chk_notes_txt = capsys.readouterr().out
    assert "Check (notes):" in chk_notes_txt
    assert "[OK]" in chk_notes_txt
    assert cli.run(["check", "--only", "config", "--brain", str(b)]) == 0
    assert json.loads(capsys.readouterr().out)["scope"] == "config"
    assert cli.run(["check", "--only", "invalid", "--brain", str(b)]) == 2
    capsys.readouterr()
    assert cli.run(["review", "--format", "text", "--brain", str(b)]) == 0
    rev_txt = capsys.readouterr().out
    assert "STALE" in rev_txt
    assert "concepts/stale-tab.md" in rev_txt
    assert cli.run(["check", "-n", "10", "--all", "--brain", str(b)]) == 2
    capsys.readouterr()

    (b / "concepts" / "unbuilt.md").write_text("---\ntype: guide\nstatus: stable\n---\n# Unbuilt\n")
    before_jsonl = (b / NOTES_FILE).read_bytes()
    assert cli.run(["check", "--brain", str(b)]) == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False
    assert cli.run(["check", "--format", "text", "--brain", str(b)]) == 1
    assert "FAILED" in capsys.readouterr().out
    assert (b / NOTES_FILE).read_bytes() == before_jsonl
    (b / "concepts" / "unbuilt.md").unlink()
    assert cli.run(["build", "--brain", str(b)]) == 0
    capsys.readouterr()

    (b / "actions" / "fresh.md").write_text("---\ntype: action\nstatus: open\ncreated: 2026-11-22\n---\n# Fresh\n")
    assert cli.run(["status", "--format", "text", "--brain", str(b)]) == 0
    assert "unbuilt notes: actions" in capsys.readouterr().out
    assert cli.run(["query", "--kind", "note", "--format", "jsonl", "--brain", str(b)]) == 0
    q_unbuilt = capsys.readouterr()
    assert "unbuilt notes in actions" in q_unbuilt.err
    assert cli.run(["query", "--kind", "note", "--brain", str(b)]) == 0
    assert json.loads(capsys.readouterr().out)["unbuilt_notes"] == ["actions"]
    (b / "actions" / "fresh.md").unlink()

    assert cli.run(["emit", "BAD_KIND", "--brain", str(b)]) == 2
    capsys.readouterr()
    assert cli.run(["emit", "ok.ev", "--source", "BAD_SRC", "--brain", str(b)]) == 2
    capsys.readouterr()

    monkeypatch.setattr(sys, "stdin", _StdinBuf(b'{"id":"e-in","ok":true}\n'))
    assert cli.run(["emit", "stdin.ev", "--data", "-", "--brain", str(b)]) == 0
    assert json.loads(capsys.readouterr().out)["event"]["data"]["id"] == "e-in"
    monkeypatch.setattr(sys, "stdin", _StdinBuf(b"{bad"))
    assert cli.run(["emit", "stdin.ev", "--data", "-", "--brain", str(b)]) == 2
    capsys.readouterr()
    monkeypatch.setattr(sys, "stdin", _StdinBuf(b"", tty=True))
    assert cli.run(["emit", "stdin.ev", "--data", "-", "--brain", str(b)]) == 2
    capsys.readouterr()
    monkeypatch.setattr(sys, "stdin", _StdinBuf(b"   \n"))
    assert cli.run(["emit", "stdin.ev", "--data", "-", "--brain", str(b)]) == 2
    capsys.readouterr()

    (b / "bf.yaml").write_text(f'version: {FORMAT}\nname: f20\nloops:\n  miss:\n    run: ["false"]\n')
    (b / ".bf" / "state").mkdir(parents=True, mode=0o700, exist_ok=True)
    (b / ".bf" / "state" / "miss.json").write_text('{"name":"miss","status":"failed","consecutive_failures":2}\n')
    (b / ".bf" / "state" / "miss.json").chmod(0o600)
    assert cli.run(["status", "--loops", "--brain", str(b)]) == 0
    st_out = json.loads(capsys.readouterr().out)
    assert st_out["ok"] is False
    assert st_out["problems"]
    assert cli.run(["status", "--check", "--loops", "--brain", str(b)]) == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False

    (b / "memories" / "badsrc.jsonl").write_text('{"links":[{"to":"x"}]}\n{broken\n')
    (b / ".bf" / "cache" / index.INDEX_NAME).unlink(missing_ok=True)
    assert cli.run(["review", "--format", "jsonl", "--brain", str(b)]) == 1
    cap = capsys.readouterr()
    assert cap.err.startswith("bf: ")
    assert "badsrc.jsonl" in cap.err
    (b / "memories" / "badsrc.jsonl").unlink()

    (b / ".bf" / "state" / "orphan-loop.json").write_text('{"name":"orphan-loop","status":"failed"}\n')
    (b / ".bf" / "state" / "orphan-loop.json").chmod(0o600)
    (b / ".bf" / "state" / "orphan-dir").mkdir(mode=0o700)
    (b / ".bf" / "state" / "orphan-dir" / "state.txt").write_text("x")
    (b / ".bf" / "locks").mkdir(parents=True, mode=0o700, exist_ok=True)
    (b / ".bf" / "locks" / "loop-orphan-loop.lock").write_text("")
    (b / "logs" / "orphan-loop.jsonl").write_text("{}\n")
    (b / "logs" / "orphan-loop.jsonl").chmod(0o600)
    assert cli.run(["state", "--brain", str(b), "prune", "--dry-run"]) == 0
    prune_dry = json.loads(capsys.readouterr().out)
    assert prune_dry["dry_run"] is True
    assert "orphan-loop" in prune_dry["pruned"]["states"]
    assert "orphan-dir" in prune_dry["pruned"]["dirs"]
    assert "loop-orphan-loop.lock" in prune_dry["pruned"]["locks"]
    assert "orphan-loop" in prune_dry["pruned"]["logs"]
    assert (b / ".bf" / "state" / "orphan-loop.json").is_file()
    assert cli.run(["state", "prune", "--brain", str(b)]) == 0
    pruned_out = json.loads(capsys.readouterr().out)
    assert pruned_out["dry_run"] is False
    assert not (b / ".bf" / "state" / "orphan-loop.json").exists()
    assert not (b / ".bf" / "state" / "orphan-dir").exists()
    assert not (b / ".bf" / "locks" / "loop-orphan-loop.lock").exists()
    assert not (b / "logs" / "orphan-loop.jsonl").exists()

    assert cli.run(["state", "reset", "miss", "--dry-run", "--brain", str(b)]) == 0
    reset_dry = json.loads(capsys.readouterr().out)
    assert (reset_dry["dry_run"], reset_dry["reset"]) == (True, ["miss"])
    assert cli.run(["state", "reset", "miss", "--brain", str(b)]) == 0
    reset_ok = json.loads(capsys.readouterr().out)
    assert (reset_ok["dry_run"], reset_ok["reset"]) == (False, ["miss"])
    # Reset anchors event_seq to latest instead of 0 so old events are not replayed.
    reset_doc = json.loads((b / ".bf" / "state" / "miss.json").read_text())
    assert reset_doc["status"] == "idle"
    assert reset_doc["event_seq"] == reset_ok["event_seq"]

    (b / "concepts" / "linker.md").write_text(
        "---\ntype: guide\nstatus: stable\n---\n# Linker\n\nSee [Topic A](topic-a.md).\n"
    )
    assert cli.run(["build", "--brain", str(b)]) == 0
    capsys.readouterr()
    assert cli.run(["query", "--links-to", "concepts/topic-a.md", "--brain", str(b)]) == 0
    assert [it["ref"] for it in json.loads(capsys.readouterr().out)["items"]] == ["concepts/linker.md"]
    assert cli.run(["query", "Topic A", "--all-sources", "--brain", str(b)]) == 0
    assert json.loads(capsys.readouterr().out)["count"] >= 1
    assert cli.run(["state", "reset", "--all", "--brain", str(b)]) == 0
    assert json.loads(capsys.readouterr().out)["reset"] == ["miss"]
    assert cli.run(["state", "reset", "--brain", str(b)]) == 2
    capsys.readouterr()
    assert cli.run(["state", "reset", "no-such", "--brain", str(b)]) == 2
    capsys.readouterr()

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
        assert cli.run(["ingest", "closed-src", "--brain", str(b)]) == 2
        assert "stdin is closed" in capsys.readouterr().err
        assert cli.run(["emit", "closed.ev", "--data", "-", "--brain", str(b)]) == 2
        assert "stdin is closed" in capsys.readouterr().err

    with monkeypatch.context() as mp_w:
        mp_w.setattr(index, "sync_all", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("cache readonly")))
        mp_w.setattr(index, "sync_source_delta", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("cache readonly")))
        (b / "concepts" / "warn-idx.md").write_text("---\ntype: guide\nstatus: stable\n---\n# Warn\n")
        assert cli.run(["build", "--brain", str(b)]) == 0
        cap_bw = capsys.readouterr()
        assert "inaccessible file or directory" in json.loads(cap_bw.out)["index_warning"]
        assert "bf: warning: inaccessible file or directory" in cap_bw.err
        monkeypatch.setattr(sys, "stdin", _StdinBuf(b'[{"id":"w1","title":"W"}]\n'))
        assert cli.run(["ingest", "warn-src", "--brain", str(b)]) == 0
        cap_iw = capsys.readouterr()
        assert "inaccessible file or directory" in json.loads(cap_iw.out)["index_warning"]
        assert "bf: warning: inaccessible file or directory" in cap_iw.err

    for empty_argv in (
        ["init", ""],
        ["init", "   "],
        ["ingest", "empty-src", "--schema", "", "--brain", str(b)],
        ["query", "Topic", "--scope", "", "--brain", str(b)],
        ["query", "Topic", "--type", "", "--brain", str(b)],
        ["query", "Topic", "--status", "", "--brain", str(b)],
        ["query", "Topic", "--tag", "", "--brain", str(b)],
        ["query", "Topic", "--since", "", "--brain", str(b)],
        ["query", "Topic", "--links-to", "", "--brain", str(b)],
        ["query", "Topic", "--exclude", "", "--brain", str(b)],
        ["emit", "empty.ev", "--data", "", "--brain", str(b)],
        ["emit", "empty.ev", "--data", "   ", "--brain", str(b)],
    ):
        assert cli.run(empty_argv) == 2
        capsys.readouterr()

    with pytest.raises(SystemExit) as root_help:
        cli.run(["--help"])
    assert root_help.value.code == 0
    root_help_txt = capsys.readouterr().out
    assert "Start small (core):" in root_help_txt
    assert "Automate when ready (sensors, loops & supervision):" in root_help_txt
    assert root_help_txt.index("init") < root_help_txt.index("ingest")

    assert cli.run(["state"]) == 2
    assert "bf state --help" in capsys.readouterr().err
    with pytest.raises(SystemExit) as st_help:
        cli.run(["state", "reset", "--help"])
    assert st_help.value.code == 0
    st_help_txt = capsys.readouterr().out
    assert "latest_event_seq" not in st_help_txt
    assert "event_seq" in st_help_txt

    assert (
        cli.run(
            ["emit", "wake.check", "--in", "30m", "--data", '{"id":"wk-1"}', "--dedupe", "--dry-run", "--brain", str(b)]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["mode"] == "timer"
    assert cli.run(["emit", "wake.check", "--in", "30m", "--data", '{"id":"wk-1"}', "--dedupe", "--brain", str(b)]) == 0
    tmr_out = json.loads(capsys.readouterr().out)
    assert (tmr_out["mode"], tmr_out["deduped"]) == ("timer", False)
    assert "scheduled" not in tmr_out
    assert cli.run(["emit", "wake.check", "--data", '{"id":"ev-1"}', "--brain", str(b)]) == 0
    ev_out = json.loads(capsys.readouterr().out)
    assert ev_out["mode"] == "event"
    assert "scheduled" not in ev_out
    assert (
        cli.run(["emit", "wake.check", "--at", "2026-12-01T09:00:00Z", "--data", '{"id":"wk-2"}', "--brain", str(b)])
        == 0
    )
    assert json.loads(capsys.readouterr().out)["timer"]["deliver_at"] == "2026-12-01T09:00:00Z"
    for bad_em in (
        ["emit", "wake.check", "--in", "0s", "--brain", str(b)],
        ["emit", "wake.check", "--at", "2026-12-01", "--brain", str(b)],
        ["emit", "wake.check", "--in", "5m", "--at", "2026-12-01T09:00:00Z", "--brain", str(b)],
    ):
        assert cli.run(bad_em) == 2
        capsys.readouterr()

    assert cli.run(["events", "--brain", str(b)]) == 0
    ev_j = json.loads(capsys.readouterr().out)
    assert (ev_j["ok"], ev_j["mode"], ev_j["pending_timers"]) == (True, "events", 2)
    assert cli.run(["events", "--timers", "--format", "text", "--brain", str(b)]) == 0
    assert "wake.check" in capsys.readouterr().out
    assert cli.run(["events", "--format", "text", "--brain", str(b)]) == 0
    assert "Events: f20" in capsys.readouterr().out
    assert cli.run(["events", "--format", "jsonl", "-n", "1", "--brain", str(b)]) == 0
    capsys.readouterr()
    assert cli.run(["events", "--since", "0", "-n", "1", "--brain", str(b)]) == 0
    ev_s0 = json.loads(capsys.readouterr().out)
    assert ev_s0["items"][0]["seq"] == 1
    assert cli.run(["events", "--since", "999999", "--brain", str(b)]) == 0
    assert json.loads(capsys.readouterr().out)["items"] == []
    for bad_ev in (
        ["events", "--timers", "--since", "0", "--brain", str(b)],
        ["events", "--timers", "--since", "1", "--brain", str(b)],
        ["events", "--kind", "", "--brain", str(b)],
        ["events", "--source", "", "--brain", str(b)],
        ["events", "--since", "-5", "--brain", str(b)],
        ["emit", "loop.wake", "--in", "9" * 5000 + "s", "--brain", str(b)],
    ):
        assert cli.run(bad_ev) == 2
        capsys.readouterr()
    assert (
        cli.run(
            ["emit", "loop.big", "--data", '{"x":"' + ("a" * (events.MAX_EVENT_LINE + 16)) + '"}', "--brain", str(b)]
        )
        == 1
    )
    assert "exceeds" in capsys.readouterr().err
    monkeypatch.setattr(sys, "stdin", _StdinBuf(b"x" * (events.MAX_EVENT_LINE + 16)))
    assert cli.run(["emit", "loop.big", "--data", "-", "--brain", str(b)]) == 1
    assert "exceeds" in capsys.readouterr().err

    assert cli.run(["pause", "waiter", "--dry-run", "--brain", str(b)]) == 0
    assert json.loads(capsys.readouterr().out)["paused"] == ["waiter"]
    assert cli.run(["pause", "waiter", "--for", "2h", "--brain", str(b)]) == 0
    p_out = json.loads(capsys.readouterr().out)
    assert p_out["paused"] == ["waiter"]
    assert p_out["paused_until"]
    assert cli.run(["status", "--format", "text", "--brain", str(b)]) == 0
    assert "paused" in capsys.readouterr().out
    assert cli.run(["resume", "waiter", "--dry-run", "--brain", str(b)]) == 0
    assert json.loads(capsys.readouterr().out)["resumed"] == ["waiter"]
    assert cli.run(["resume", "waiter", "--brain", str(b)]) == 0
    assert json.loads(capsys.readouterr().out)["resumed"] == ["waiter"]
    for bad_p in (
        ["pause", "--brain", str(b)],
        ["pause", "waiter", "--for", "0s", "--brain", str(b)],
        ["resume", "--brain", str(b)],
    ):
        assert cli.run(bad_p) == 2
        capsys.readouterr()


def test_python_m_bf_entrypoint_and_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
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
    assert cli.run(["--brain", str(b), "run", "echo-p", "--dry-run", "--", "--flag"]) == 0
    dry_p = json.loads(capsys.readouterr().out)
    assert dry_p["results"][0]["argv"][-1] == "--flag"

    fifo_p = tmp_path / "in.fifo"
    os.mkfifo(fifo_p)
    assert cli.run(["ingest", "src1", "--input", str(fifo_p), "--brain", str(b)]) == 2
    assert "regular file" in capsys.readouterr().err

    with monkeypatch.context() as mp:
        mp.setattr("os.name", "nt")
        with pytest.raises(SystemExit) as nt_exc:
            bf_main()
        assert "Linux or macOS" in str(nt_exc.value)


def test_cli_validation_order_jsonl_hints_and_broken_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Bad CLI args exit 2 BEFORE brain/config lookup or I/O; jsonl query hints; broken status keeps inside_brain."""
    non_brain = tmp_path / "not-a-brain"
    non_brain.mkdir()
    broken = tmp_path / "broken-brain"
    broken.mkdir()
    (broken / "bf.yaml").write_text("version: 999\nname: broken\n")
    monkeypatch.delenv("BF_BRAIN", raising=False)
    monkeypatch.chdir(broken)

    for target_brain in (str(non_brain), str(broken)):
        for argv in (
            ["pause", "--brain", target_brain],
            ["pause", "a", "--all", "--brain", target_brain],
            ["pause", "a", "--for", "0s", "--brain", target_brain],
            ["resume", "--brain", target_brain],
            ["state", "reset", "--brain", target_brain],
            ["state", "show", "", "--brain", target_brain],
            ["state", "show", "BAD_NAME", "--brain", target_brain],
            ["state", "show", "../bf", "--brain", target_brain],
            ["run", "--brain", target_brain],
            ["events", "--since", "-1", "--brain", target_brain],
            ["events", "--kind", "BAD", "--brain", target_brain],
            ["events", "--source", "BAD", "--brain", target_brain],
            ["events", "--limit", "0", "--brain", target_brain],
            ["emit", "BAD KIND", "--brain", target_brain],
            ["check", "--limit", "0", "--brain", target_brain],
            ["review", "--limit", "0", "--brain", target_brain],
            ["review", "--ref", "", "--brain", target_brain],
            ["review", "--ref", "#frag", "--brain", target_brain],
            ["read", "", "--brain", target_brain],
            ["read", "#anchor", "--brain", target_brain],
            ["read", "#", "--brain", target_brain],
            ["read", "concepts/a.md", "concepts/b.md", "--format", "raw", "--brain", target_brain],
            ["read", "concepts/a.md", "", "--brain", target_brain],
            ["read", "concepts/a.md", "#frag", "--brain", target_brain],
            ["ingest", "src1", "--input", "", "--brain", target_brain],
            ["ingest", "BAD_SRC", "--input", str(tmp_path / "missing.json"), "--brain", target_brain],
            ["query", "--brain", target_brain],
            ["query", "--limit", "0", "--brain", target_brain],
            ["query", "--tag", "  ", "--brain", target_brain],
            ["status", "--watch", "0.1", "--brain", target_brain],
            ["status", "--watch", "3601", "--brain", target_brain],
            ["status", "--watch", "--format", "json", "--brain", target_brain],
            ["status", "--watch", "--check", "--brain", target_brain],
        ):
            assert cli.run(argv) == 2, argv
            capsys.readouterr()

    assert cli.run(["status", "--brain", str(broken)]) == 0
    st_broken = json.loads(capsys.readouterr().out)
    assert st_broken["ok"] is False
    assert st_broken["inside_brain"] is True
    assert any("version" in p for p in st_broken["problems"])

    (broken / ".bf" / "state").mkdir(parents=True, mode=0o700)
    (broken / ".bf").chmod(0o700)
    (broken / ".bf" / "state").chmod(0o700)
    ev_bad = broken / ".bf" / "state" / events.EVENTS_FILE
    ev_bad.write_text("{}\n")
    ev_bad.chmod(0o644)
    try:
        assert cli.run(["status", "--brain", str(broken)]) == 0
        st_double = json.loads(capsys.readouterr().out)
        assert st_double["ok"] is False
        assert st_double["events_seq"] == 0
        assert len(st_double["problems"]) >= 2
    finally:
        ev_bad.chmod(0o600)

    qb = tmp_path / "qhint"
    assert cli.run(["init", str(qb)]) == 0
    capsys.readouterr()
    (qb / "bf.yaml").write_text(f"version: {FORMAT}\nname: qhint\nsearch:\n  exclude: [telemetry]\n")
    (qb / ".bf" / "cache" / "index.sqlite3").unlink()
    (qb / "concepts" / "extra.md").write_text("---\ntype: guide\nstatus: stable\n---\n# Extra\n")
    assert cli.run(["query", "welcome", "--format", "jsonl", "--brain", str(qb)]) == 0
    captured = capsys.readouterr()
    assert "1 excluded source(s)" in captured.err
    assert "search index stale" in captured.err
    assert cli.run(["review", "--format", "jsonl", "--brain", str(qb)]) == 0
    rev_err = capsys.readouterr().err
    assert "unbuilt notes in concepts" in rev_err
    assert cli.run(["read", "#only-fragment", "--brain", str(qb)]) == 2
    capsys.readouterr()

    from bf import status as status_mod
    from bf import watch as watch_mod

    seen_calls: list[tuple[str, tuple[object, ...]]] = []

    def _fake_watch_status(st: Store, *, interval: float = 2.0, color: bool | None = None) -> int:
        seen_calls.append(("status", (st.root.name, interval, isinstance(color, bool))))
        return 0

    def _fake_serve(st: Store, *, fmt: str = "auto", color: bool | None = None) -> dict[str, int]:
        seen_calls.append(("watch", (st.root.name, fmt, isinstance(color, bool))))
        return {"exit_code": 0}

    with monkeypatch.context() as mp_w:
        mp_w.setattr(status_mod, "watch_status", _fake_watch_status)
        mp_w.setattr(watch_mod, "serve", _fake_serve)
        assert cli.run(["status", "--watch", "--brain", str(qb)]) == 0
        assert cli.run(["status", "--watch", "1.5", "--format", "text", "--brain", str(qb)]) == 0
        assert cli.run(["watch", "--format", "live", "--brain", str(qb)]) == 0
    assert seen_calls == [
        ("status", ("qhint", 2.0, True)),
        ("status", ("qhint", 1.5, True)),
        ("watch", ("qhint", "live", True)),
    ]

    with monkeypatch.context() as mp_c:
        mp_c.delenv("NO_COLOR", raising=False)
        mp_c.setenv("FORCE_COLOR", "1")
        assert cli.run(["status", "--format", "text", "--brain", str(qb)]) == 0
        colored_out = capsys.readouterr().out
        assert "\033[1;32mHEALTHY\033[0m" in colored_out
        for argv in (
            ["--no-color", "status", "--format", "text", "--brain", str(qb)],
            ["status", "--no-color", "--format", "text", "--brain", str(qb)],
        ):
            assert cli.run(argv) == 0
            assert "\033[" not in capsys.readouterr().out


def test_cli_state_show_read_only_and_exit_codes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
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

    for argv in (["state", "show", "alpha", "--brain", str(b)], ["state", "--brain", str(b), "show", "alpha"]):
        assert cli.run(argv) == 0
        out = json.loads(capsys.readouterr().out)
        assert (out["ok"], out["brain"], out["loop"], out["exists"]) == (True, "show-cli", "alpha", False)
        assert out["state"]["status"] == "idle"
        assert out["state"]["updated"] == ""
        assert out["state"]["event_seq"] == 0
    assert not (b / ".bf").exists()
    assert b.stat().st_mtime_ns == mtime_before

    assert cli.run(["state", "show", "unknown-loop", "--brain", str(b)]) == 2
    assert "unknown loop" in capsys.readouterr().err
    assert not (b / ".bf").exists()

    assert cli.run(["run", "alpha", "--brain", str(b)]) == 0
    capsys.readouterr()
    st_file = b / ".bf" / "state" / "alpha.json"
    st_mtime = st_file.stat().st_mtime_ns
    assert cli.run(["state", "show", "alpha", "--brain", str(b)]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["exists"] is True
    assert shown["state"]["status"] == "ok"
    assert shown["state"]["last_run"] == {"cursor": 7}
    assert shown["state"]["last_success"] != ""
    assert st_file.stat().st_mtime_ns == st_mtime

    st_file.write_text("[]\n")
    st_file.chmod(0o600)
    assert cli.run(["state", "show", "alpha", "--brain", str(b)]) == 1
    assert "expected a JSON object" in capsys.readouterr().err


def test_cli_read_format_text_and_max_bytes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """`bf read --format text` renders notes, `#anchor` sections, memory records, and attachments within `--max-bytes`."""
    b = tmp_path / "read-text"
    assert cli.run(["init", str(b), "--name", "read-text"]) == 0
    capsys.readouterr()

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
    assert cli.run(["build", "--brain", str(b)]) == 0
    capsys.readouterr()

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
    assert cli.run(["ingest", "memos", "--input", str(rec_file), "--brain", str(b)]) == 0
    capsys.readouterr()

    assert cli.run(["read", "concepts/guide.md", "--format", "text", "--no-color", "--brain", str(b)]) == 0
    note_out = capsys.readouterr().out
    assert "Guide Title  concepts/guide.md" in note_out
    assert "kind=note  type=guide  status=stable  updated=2026-12-01  tags=alpha,beta" in note_out
    assert "url=https://example.test/guide" in note_out
    assert "Intro paragraph." in note_out

    assert cli.run(["read", "concepts/guide.md#details", "--format", "text", "--no-color", "--brain", str(b)]) == 0
    sec_out = capsys.readouterr().out
    assert "Details  concepts/guide.md#details" in sec_out
    assert "Detailed section text." in sec_out

    assert cli.run(["read", "actions/demo-bundle/notes.txt", "--format", "text", "--no-color", "--brain", str(b)]) == 0
    file_out = capsys.readouterr().out
    assert "actions/demo-bundle/notes.txt" in file_out
    assert "Raw attachment body." in file_out

    assert cli.run(["read", "memos:m1", "--format", "text", "--no-color", "--brain", str(b)]) == 0
    rec_out = capsys.readouterr().out
    assert "Memo One  memos:m1" in rec_out
    assert "kind=memory" in rec_out
    assert "tags=ops" in rec_out
    assert "Memory body text." in rec_out

    assert (
        cli.run(["read", "concepts/guide.md", "--format", "text", "--max-bytes", "32", "--no-color", "--brain", str(b)])
        == 0
    )
    cap = capsys.readouterr()
    assert len(cap.out.encode("utf-8")) <= 32
    assert "truncated output to 32 bytes" in cap.err


def test_cli_batch_read_and_targeted_review_ref(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Batch `bf read` and targeted `bf review --ref` preserve single-target contracts and enforce exit codes 0/1/2."""
    b = tmp_path / "batch-cli"
    assert cli.run(["init", str(b), "--name", "batch-cli"]) == 0
    capsys.readouterr()

    (b / "concepts" / "guide.md").write_text(
        "---\ntype: guide\nstatus: stable\nupdated: 2020-01-01\nstale_after: 30d\n---\n"
        "# Guide Title\n\nIntro paragraph.\n\n## Details {#details}\n\nDetailed section text.\n\n- [ ] Guide task\n",
        encoding="utf-8",
    )
    (b / "concepts" / "fresh.md").write_text(
        "---\ntype: guide\nstatus: stable\nupdated: 2026-12-01\n---\n# Fresh\n\nFresh body.\n",
        encoding="utf-8",
    )
    (b / "concepts" / "other-stale.md").write_text(
        "---\ntype: guide\nstatus: stable\nupdated: 2020-01-01\nstale_after: 30d\n---\n# Other Stale\n\n- [ ] Other\n",
        encoding="utf-8",
    )
    assert cli.run(["build", "--brain", str(b)]) == 0
    capsys.readouterr()

    rec_file = tmp_path / "memos.json"
    rec_file.write_text(json.dumps([{"id": "m1", "title": "Memo One", "text": "Memory body."}]), encoding="utf-8")
    assert cli.run(["ingest", "memos", "--input", str(rec_file), "--brain", str(b)]) == 0
    capsys.readouterr()

    # Single target stays 100% identical (no batch wrapper).
    assert cli.run(["read", "concepts/guide.md", "--brain", str(b)]) == 0
    single = json.loads(capsys.readouterr().out)
    assert single["ok"] is True
    assert single["kind"] == "note"
    assert "results" not in single

    # Multiple targets deduplicate preserving order and return structured batch JSON.
    assert (
        cli.run(
            [
                "read",
                "concepts/guide.md",
                "concepts/guide.md#details",
                "memos:m1",
                "concepts/guide.md",
                "--brain",
                str(b),
            ]
        )
        == 0
    )
    batch_ok = json.loads(capsys.readouterr().out)
    assert (batch_ok["ok"], batch_ok["brain"], batch_ok["count"], batch_ok["found"], batch_ok["missing"]) == (
        True,
        "batch-cli",
        3,
        3,
        0,
    )
    assert [r["kind"] for r in batch_ok["results"]] == ["note", "section", "memory"]

    # Batch supports --outline, --full, and per-target --max-bytes.
    assert cli.run(["read", "concepts/guide.md", "memos:m1", "--outline", "--brain", str(b)]) == 0
    batch_ol = json.loads(capsys.readouterr().out)
    assert batch_ol["ok"] is True
    assert [r["kind"] for r in batch_ol["results"]] == ["outline", "outline"]

    assert (
        cli.run(["read", "concepts/guide.md", "concepts/fresh.md", "--full", "--max-bytes", "320", "--brain", str(b)])
        == 0
    )
    batch_cap = json.loads(capsys.readouterr().out)
    assert batch_cap["ok"] is True
    assert batch_cap["results"][0]["truncated"] is True

    # Missing target records per-item error and exits 1 while keeping found targets intact.
    assert cli.run(["read", "concepts/guide.md", "concepts/missing.md", "memos:m1", "--brain", str(b)]) == 1
    batch_miss = json.loads(capsys.readouterr().out)
    assert (batch_miss["ok"], batch_miss["count"], batch_miss["found"], batch_miss["missing"]) == (False, 3, 2, 1)
    assert batch_miss["results"][1] == {
        "ok": False,
        "target": "concepts/missing.md",
        "error": "note concepts/missing.md not found",
    }

    # --format text separates items with blank-line `---` divider and formats errors calmly.
    assert cli.run(["read", "concepts/guide.md", "memos:m1", "--format", "text", "--no-color", "--brain", str(b)]) == 0
    txt_ok = capsys.readouterr().out
    assert "Guide Title  concepts/guide.md" in txt_ok
    assert "\n\n---\n\n" in txt_ok
    assert "Memo One  memos:m1" in txt_ok

    assert (
        cli.run(
            ["read", "concepts/guide.md", "concepts/missing.md", "--format", "text", "--no-color", "--brain", str(b)]
        )
        == 1
    )
    txt_miss = capsys.readouterr().out
    assert "\n\n---\n\nERROR  concepts/missing.md  note concepts/missing.md not found\n" in txt_miss

    assert (
        cli.run(
            [
                "read",
                "concepts/guide.md",
                "memos:m1",
                "--format",
                "text",
                "--max-bytes",
                "32",
                "--no-color",
                "--brain",
                str(b),
            ]
        )
        == 0
    )
    cap_txt = capsys.readouterr()
    assert "\n\n---\n\n" in cap_txt.out
    assert "truncated output to 32 bytes" in cap_txt.err

    # --format raw with multiple targets, disallowed path, and >100 targets all exit 2.
    assert cli.run(["read", "concepts/guide.md", "memos:m1", "--format", "raw", "--brain", str(b)]) == 2
    assert "single target" in capsys.readouterr().err
    assert cli.run(["read", "concepts/guide.md", "README.md", "--brain", str(b)]) == 2
    capsys.readouterr()
    assert cli.run(["read", *(f"concepts/n{i}.md" for i in range(101)), "--brain", str(b)]) == 2
    assert "too many targets" in capsys.readouterr().err

    # Targeted `bf review --ref` filters review to requested note(s) across JSON, JSONL, and text.
    assert cli.run(["review", "--ref", "concepts/guide.md", "--ref", "bf:///concepts/fresh.md", "--brain", str(b)]) == 0
    rev_ref = json.loads(capsys.readouterr().out)
    assert rev_ref["ok"] is True
    assert rev_ref["refs"] == ["concepts/guide.md", "concepts/fresh.md"]
    assert rev_ref["total_stale"] == 1
    assert rev_ref["total_tasks_open"] == 1
    assert [it["ref"] for it in rev_ref["stale"]] == ["concepts/guide.md"]

    assert cli.run(["review", "--ref", "concepts/guide.md", "--format", "text", "--no-color", "--brain", str(b)]) == 0
    rev_txt = capsys.readouterr().out
    assert "Review (1 ref): batch-cli" in rev_txt
    assert "concepts/guide.md" in rev_txt
    assert "concepts/other-stale.md" not in rev_txt

    assert cli.run(["review", "--ref", "concepts/guide.md", "--format", "jsonl", "--brain", str(b)]) == 0
    rev_rows = [json.loads(ln) for ln in capsys.readouterr().out.splitlines() if ln.strip()]
    assert [r["ref"] for r in rev_rows] == ["concepts/guide.md"]

    # Missing compiled ref fails closed with exit 1; invalid/disallowed ref fails with exit 2.
    assert cli.run(["review", "--ref", "concepts/missing.md", "--brain", str(b)]) == 1
    assert "not found in compiled notes" in capsys.readouterr().err
    assert cli.run(["review", "--ref", "concepts/guide.md#details", "--brain", str(b)]) == 2
    capsys.readouterr()
    assert cli.run(["review", "--ref", "README.md", "--brain", str(b)]) == 2
    capsys.readouterr()
