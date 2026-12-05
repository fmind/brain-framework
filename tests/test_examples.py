"""End-to-end tests for the unified offline example brain and scale benchmark."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

from bf import engine, events, loops, query, review, verify
from bf.storage import Store

ROOT = Path(__file__).resolve().parents[1]


def test_example_brain_end_to_end(tmp_path: Path) -> None:
    root = tmp_path / "brain"
    shutil.copytree(ROOT / "examples" / "brain", root)
    store = Store(root)
    now = datetime(2026, 9, 28, 12, 0, tzinfo=UTC)

    issues_res = loops.run_loops(store, ("issues",), now=now)
    assert issues_res["ok"], issues_res
    assert issues_res["results"][0]["summary"]["records"] == 2
    assert "issues.collected" in store.read("logs/issues.jsonl").decode()

    built = engine.build(store)
    assert (built["notes"], built["problems"]) == (3, [])
    assert (root / "actions" / "launch-review" / "checklist.txt").is_file()
    val = verify.validate(store)
    assert val["ok"], val["problems"]

    eval_env = {**os.environ, "PATH": f"{Path(sys.executable).parent}:{os.environ.get('PATH', '')}"}
    subprocess.run(  # noqa: S603
        [sys.executable, str(root / "evals" / "smoke.py")], cwd=root, env=eval_env, check=True, timeout=30
    )

    rev_before = review.review(store, now=now)
    assert rev_before["stale"] == []
    assert rev_before["total_tasks_open"] == 1
    fixture = root / "fixtures" / "issues.json"
    items = json.loads(fixture.read_text(encoding="utf-8"))
    items[0]["status"] = "done"
    items[0]["updated"] = "2026-09-28T10:00:00Z"
    fixture.write_text(json.dumps(items), encoding="utf-8")
    assert loops.run_loops(store, ("issues",), now=now)["ok"]
    rev_after = review.review(store, now=now)
    stale_refs = {entry["ref"]: entry for entry in rev_after["stale"]}
    assert "newer_evidence" in stale_refs["projects/website.md"]["reasons"]
    assert "issues:WEB-1" in stale_refs["projects/website.md"]["newer"]

    digest_res = loops.run_loops(store, ("digest",), now=now)
    assert digest_res["ok"], digest_res
    assert query.query(store, None, rtype="digest", scope="digest")["count"] == 1
    assert "digest.written" in store.read("logs/digest.jsonl").decode()

    assert loops.run_loops(store, ("triage",), now=now)["ok"]
    events.append_event(store, "loop.message", "manual", {"text": "check launch"}, now=now)
    triage_res = loops.run_loops(store, due_only=True, now=now)
    assert triage_res["ok"], triage_res
    assert "triage.completed" in store.read("logs/triage.jsonl").decode()
    ev_rows, _ = events.read_events(store)
    emitted = [e for e in ev_rows if e["kind"] == "triage.done"]
    assert len(emitted) == 2
    assert emitted[-1]["data"]["prompt"] == "triage.md"
    assert emitted[-1]["data"]["handled_events"] == 1
    assert verify.validate(store)["ok"]

    inbox_state = root / ".bf" / "state" / "inbox"
    inbox_state.mkdir(parents=True, exist_ok=True)
    with subprocess.Popen(  # noqa: S603
        [sys.executable, str(root / "routines" / "inbox.py")],
        cwd=root,
        env={**os.environ, "BF_BRAIN": str(root), "BF_STATE": str(inbox_state), "EXAMPLE_INBOX_POLL": "0.02"},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as proc:
        try:
            assert proc.stderr is not None
            assert proc.stdout is not None
            ready = json.loads(proc.stderr.readline())
            assert ready["message"] == "inbox.listening"
            (inbox_state / "inbox.jsonl").write_text('{"text":"live ping"}\n', encoding="utf-8")
            emitted_line = json.loads(proc.stdout.readline())
            assert emitted_line == {"text": "live ping"}
        finally:
            proc.terminate()
            rc = proc.wait(timeout=10)
    assert rc == 0


def test_scale_benchmark(tmp_path: Path) -> None:
    bench = subprocess.run(  # noqa: S603
        [
            sys.executable,
            str(ROOT / "scripts" / "benchmark_scale.py"),
            "--dir",
            str(tmp_path / "bench"),
            "--records",
            "20",
            "--notes",
            "4",
            "--batch",
            "5",
            "--repeats",
            "1",
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    summary = json.loads(bench.stdout)
    assert (summary["corpus"]["records"], summary["corpus"]["notes"]) == (20, 4)
    assert summary["notes_jsonl_bytes"] > 0
    assert summary["index_sqlite_bytes"] > 0
