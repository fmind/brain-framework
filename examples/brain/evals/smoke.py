#!/usr/bin/env python3
"""Retrieval and contract smoke eval for the example brain."""

from __future__ import annotations

import json
import subprocess
from typing import Any


def run_bf(*args: str) -> dict[str, Any]:
    proc = subprocess.run(["bf", *args], capture_output=True, text=True, timeout=30, check=True)
    return json.loads(proc.stdout)


def main() -> int:
    assert run_bf("check")["ok"] is True
    hits = run_bf("query", "keyboard navigation")
    assert hits["engine"] == "fts5"
    assert any(item["ref"] == "issues:WEB-1" for item in hits["items"])
    backlinks = run_bf("query", "--links-to", "issues:WEB-1")
    refs = {item["ref"] for item in backlinks["items"]}
    assert {"projects/website.md", "actions/launch-review/index.md"} <= refs
    section = run_bf("read", "projects/website.md#decision")
    assert section["anchor"] == "decision"
    alias = run_bf("read", "policy:launch")
    assert alias["ref"] == "concepts/launch-policy.md"
    review = run_bf("review")
    assert review["total_tasks_open"] == 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
