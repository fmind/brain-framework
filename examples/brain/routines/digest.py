#!/usr/bin/env python3
"""Offline routine summarizing notes, memories, and open tasks into one digest record."""

from __future__ import annotations

import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path


def main() -> int:
    brain = Path(os.environ.get("BF_BRAIN", ".")).resolve()
    memories = brain / "memories"
    notes = memories_count = open_tasks = 0
    if memories.is_dir():
        for path in sorted(memories.glob("*.jsonl")):
            if path.stem == "digest":
                continue
            for line in path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                rec = json.loads(line)
                if rec.get("kind") == "note":
                    notes += 1
                    open_tasks += sum(1 for t in rec.get("tasks", []) if not t.get("done"))
                else:
                    memories_count += 1
    now = os.environ.get("BF_END") or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    day = now[:10]
    summary = {
        "id": f"digest-{day}",
        "title": f"Weekly digest ({day})",
        "text": f"Notes: {notes}. Memories: {memories_count}. Open tasks: {open_tasks}.",
        "type": "digest",
        "status": "active",
        "tags": ["digest"],
        "created": now,
        "updated": now,
    }
    sys.stdout.write(json.dumps(summary, ensure_ascii=False) + "\n")
    sys.stderr.write(
        json.dumps({"level": "info", "message": "digest.written", "notes": notes, "open_tasks": open_tasks}) + "\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
