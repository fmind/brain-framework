#!/usr/bin/env python3
"""Offline daemon watching its state inbox.jsonl file and emitting loop.message events."""

from __future__ import annotations

import json
import os
import signal
import sys
import time
from pathlib import Path


def main() -> int:
    stop = False

    def _on_stop(*_args: object) -> None:
        nonlocal stop
        stop = True

    signal.signal(signal.SIGTERM, _on_stop)
    signal.signal(signal.SIGINT, _on_stop)

    state_dir = Path(os.environ.get("BF_STATE", ".")).resolve()
    inbox = state_dir / "inbox.jsonl"
    poll = float(os.environ.get("EXAMPLE_INBOX_POLL", "0.2"))
    offset = inbox.stat().st_size if inbox.is_file() else 0

    sys.stderr.write(json.dumps({"level": "info", "message": "inbox.listening", "path": inbox.name}) + "\n")
    sys.stderr.flush()

    while not stop:
        if inbox.is_file() and not inbox.is_symlink():
            size = inbox.stat().st_size
            if size < offset:
                offset = 0
            if size > offset:
                with inbox.open("r", encoding="utf-8") as handle:
                    handle.seek(offset)
                    chunk = handle.read()
                    offset = handle.tell()
                for line in chunk.splitlines():
                    stripped = line.strip()
                    if not stripped:
                        continue
                    try:
                        payload = json.loads(stripped)
                    except json.JSONDecodeError:
                        sys.stderr.write(json.dumps({"level": "warning", "message": "inbox.invalid_json"}) + "\n")
                        sys.stderr.flush()
                        continue
                    if isinstance(payload, dict):
                        sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
                        sys.stdout.flush()
                        sys.stderr.write(json.dumps({"level": "info", "message": "inbox.emitted"}) + "\n")
                        sys.stderr.flush()
        time.sleep(poll)

    sys.stderr.write(json.dumps({"level": "info", "message": "inbox.stopped"}) + "\n")
    sys.stderr.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
