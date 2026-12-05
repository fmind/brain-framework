---
icon: lucide/repeat
description: Write small sensor scripts, trigger routines and always-on agents from schedules, events, or daemons, and coordinate concurrency pools in bf.yaml.
---

# Loops

Declare plain shell or Python scripts as **loops** in `bf.yaml` to keep tool feeds fresh and run continuous, always-on agents. Every loop communicates over standard UNIX streams with per-loop secret allowlists and zero built-in LLMs.

## 1. Write your first sensor {#ingest-sensor-records}

A sensor is any script that prints JSON Lines records to `stdout` and logs to `stderr`. Here is a minimal sensor in `sensors/github-issues.py`:

```python
#!/usr/bin/env python3
"""Emit JSONL issue records to stdout and status logs to stderr."""
import json
import os
import sys

repo = sys.argv[1]
since = os.environ["BF_START"]  # Window start managed automatically by bf
token = os.environ["GH_TOKEN"]  # Forwarded only because env_from allows it

# Fetch from your CLI or API, then write one JSON record per line to stdout:
record = {
    "id": "42",
    "title": "Add pricing table to product page",
    "type": "issue",
    "text": f"Opened in {repo} since {since}",
    "created": "2026-11-20T10:00:00Z",
}
print(json.dumps(record))
print(json.dumps({"level": "info", "message": "collected", "count": 1}), file=sys.stderr)
```

Declare the sensor in `bf.yaml`:

```yaml
# yaml-language-server: $schema=https://fmind.github.io/brain-framework/bf.schema.json
version: 20
name: my-brain
loops:
  github-issues:
    description: Collect GitHub issues incrementally into memories/github-issues.jsonl.
    run: [python3, sensors/github-issues.py, owner/repo]
    env_from: [GH_TOKEN]
    ingest: upsert
    when: 30m
```

Preview, run once, and inspect health from the CLI (export `GH_TOKEN` or place it in a `0600` `.env` file first):

```bash
# Preview the resolved command, allowed env vars, and time window safely
bf run github-issues --dry-run

# Run once now and verify health
bf run github-issues
bf status --format text
```

!!! tip "Standard UNIX streams"

    Every loop uses the same contract: matched events arrive on `stdin`, JSONL records (`ingest:`) or events (`emit:`) go to `stdout`, and `stderr` is redacted and saved to `logs/<loop>.jsonl`.

- **Ingestion modes (`ingest:`)**: Use `upsert` to merge records by `id`, or `snapshot` to replace the full source set on each run (protected against accidental mass removals by `--allow-removal` and `.forgotten`). Object form `ingest: {mode: upsert, source: ..., schema: ..., search: exclude}` can also mark noisy bulk feeds as search-excluded right on the loop. Sensors may emit JSONL lines, a JSON array, or a batch envelope `{"records": [...], "incomplete": true | {"missed": N}}`; streaming JSONL sensors can signal partial collection without buffering by emitting a trailing `{"incomplete": true}` or `{"incomplete": {"missed": N}}` line (`bf` holds watermarks and surfaces `degraded` with any missed count).
- **Time windows (`window:`)**: `bf` passes `BF_START` and `BF_END` on every cycle. `window.backfill` (default `1d`) sets the first-run lookback, and `window.overlap` (default `0s`) rewinds later runs slightly to catch late-arriving edits.

A complete runnable offline brain with sensors, routines, event-triggered agents, and schemas lives in [examples/brain/](https://github.com/fmind/brain-framework/tree/main/examples/brain).

## 2. Choose how loops trigger

Every loop runs in either `mode: cycle` (default; manual, scheduled, or event-triggered) or `mode: daemon` (long-running listener supervised continuously by `bf watch`).

| Trigger in `when:` (cycle loops)                  | Behavior                                                                |
| :------------------------------------------------ | :---------------------------------------------------------------------- |
| Omit `when:`                                      | Manual only via `bf run <loop>`                                         |
| `30m`, `@daily`, `"30 7 * * 1"`                   | Interval or 5-field cron schedule                                       |
| `{every: 1d, backfill: 7d, overlap: 1h}`          | Schedule with per-trigger time-window overrides (`cron:` works too)     |
| `{event: "records.ingested", debounce: 10s}`      | Runs after matching events, coalescing bursts with optional `debounce:` |
| `{event: {kind: ..., source: ..., where: {...}}}` | Matches events using declarative dot-path predicates                    |

## 3. React to events and run always-on agents

Combine small, focused loops in `bf.yaml` as your needs grow.

### React to newly ingested records

```yaml
loops:
  verify:
    description: Validate notes and links after new records arrive.
    when:
      event: records.ingested
      debounce: 10s
    run: [bf, check, --only, notes, --strict]
```

### Combine a live daemon with an always-on agent

Passive `mode: daemon` listeners stay running cheaply in plain code, while agents wake on a schedule or matching event, run your preferred coding harness, and write outcomes back to the brain. Combine both in `bf.yaml` so the same agent runs scheduled checks and replies immediately when live messages or delayed wakeups arrive:

```yaml
concurrency:
  default: 4
  interactive: 2
loops:
  chat:
    description: Stream incoming chat messages as events.
    mode: daemon
    run: [python3, routines/chat.py, listen]
    emit: loop.message
  triage:
    description: Run hourly checks, Monday briefs, and direct-message replies.
    run: [python3, agents/triage.py]
    pool: interactive
    timeout: 15m
    env_from: [ANTHROPIC_API_KEY]
    when:
      - every: 1h
      - cron: "0 8 * * 1"
      - event:
          kind: loop.message
          source: chat
          where:
            data.direct: true
      - event:
          kind: loop.wake
          where:
            data.target: triage
    emit: loop.event
```

## 4. Coordinate pools, timers, and supporting files

- **Zero hidden magic**: You can omit `run:` only for zero-argument scripts at `<dir>/<name>` (or `.sh`/`.py`) under `sensors/`, `routines/`, or `agents/`. Always declare `ingest:` explicitly on loops that write records to `memories/`.
- **Concurrency pools**: Map `concurrency:` to named pools and assign slow agent tasks with `pool:` so long runs never starve quick sensors or interactive replies. Event triggers always dispatch ahead of schedules.
- **Delayed wakeups**: Any loop or script can schedule a future wakeup with `bf emit loop.wake --in 15m --data '{"id":"wake-triage","target":"triage"}' --dedupe` and inspect pending timers with `bf events --timers --format text`.
- **Offline recovery**: `bf watch` backs off failing scheduled loops (`1m..6h`) and daemons (`1s..5m`), then automatically sweeps remaining failed scheduled loops when a previously failing cycle loop recovers (`300s` cooldown), after suspend/wake jumps, or immediately on `SIGUSR1`.
- **Supporting folders**: Keep reusable API clients in `clients/` and prompt templates in `prompts/`.

Next, run loops continuously in [Operations](operations.md), review trust boundaries in [Security](security.md), or look up exact `BF_*` variables and predicate operators in [Reference](reference.md#loop-environment-placeholders-and-event-predicates).
