#!/usr/bin/env python3
"""Retrieval and contract smoke eval for the example brain (run via `python3 evals/smoke.py` or `pytest evals/`)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

BRAIN = Path(__file__).resolve().parents[1]


def run_bf(*args: str) -> dict[str, Any]:
    proc = subprocess.run(
        ["bf", *args, "--brain", str(BRAIN)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    return json.loads(proc.stdout)


def test_brain_check_and_review() -> None:
    assert run_bf("check")["ok"] is True
    assert run_bf("review")["total_tasks_open"] == 1


def test_query_and_backlinks() -> None:
    hits = run_bf("query", "keyboard navigation")
    assert hits["engine"] == "fts5"
    assert any(item["ref"] == "issues:WEB-1" for item in hits["items"])
    backlinks = run_bf("query", "--links-to", "issues:WEB-1")
    refs = {item["ref"] for item in backlinks["items"]}
    assert {"projects/website.md", "actions/launch-review/index.md"} <= refs


def test_section_and_alias_reads() -> None:
    section = run_bf("read", "projects/website.md#decision")
    assert section["anchor"] == "decision"
    alias = run_bf("read", "policy:launch")
    assert alias["ref"] == "concepts/launch-policy.md"


def main() -> int:
    test_brain_check_and_review()
    test_query_and_backlinks()
    test_section_and_alias_reads()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
