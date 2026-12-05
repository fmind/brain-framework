#!/usr/bin/env python3
"""Offline agent loop demonstrating prompt loading, stdin events, stderr logs, and emit stdout."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def main() -> int:
    brain = Path(os.environ.get("BF_BRAIN", ".")).resolve()
    prompt = brain / "prompts" / "triage.md"
    if not prompt.is_file():
        sys.stderr.write(json.dumps({"level": "error", "message": "missing prompts/triage.md"}) + "\n")
        return 1
    events = [json.loads(line) for line in sys.stdin if line.strip()]
    trigger = os.environ.get("BF_TRIGGER", "manual")
    payload = {
        "prompt": prompt.name,
        "trigger": trigger,
        "handled_events": len(events),
    }
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stderr.write(json.dumps({"level": "info", "message": "triage.completed", **payload}) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
