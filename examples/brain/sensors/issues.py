#!/usr/bin/env python3
"""Offline sensor emitting fictional issue records from fixtures/issues.json as JSONL."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def main() -> int:
    brain = Path(os.environ.get("BF_BRAIN", ".")).resolve()
    fixture = Path(sys.argv[1]) if len(sys.argv) > 1 else brain / "fixtures" / "issues.json"
    if fixture.is_symlink() or not fixture.is_file():
        sys.stderr.write(json.dumps({"level": "error", "message": f"missing fixture: {fixture.name}"}) + "\n")
        return 1
    items = json.loads(fixture.read_text(encoding="utf-8"))
    if not isinstance(items, list):
        sys.stderr.write(json.dumps({"level": "error", "message": "fixture must be a JSON array"}) + "\n")
        return 1
    for item in items:
        sys.stdout.write(json.dumps(item, ensure_ascii=False) + "\n")
    sys.stderr.write(json.dumps({"level": "info", "message": "issues.collected", "count": len(items)}) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
