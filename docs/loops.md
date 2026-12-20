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
version: 23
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

- **Ingestion modes (`ingest:`)**: `upsert` preserves existing line order (with atomic replacement and an O(delta) append-only SQLite sync fast path when no existing offsets shift) and merges by `id` into `memories/<loop>.jsonl`; `snapshot` replaces the source set (guarded by `--allow-removal` and `.forgotten`). Object form `ingest: {mode, schema, search}` binds a shared schema or sets `search: exclude`. For `bf ingest`-only memory sources without a loop, declare them under top-level `sources:` (`{description?, schema?, search?}`). Sensors can signal partial runs with a trailing `{"incomplete": true | {"missed": N}}` line to hold watermarks (see [Reference](reference.md#loop-environment-placeholders-and-event-predicates)).
- **Time windows (`window:`)**: `bf` passes `BF_START` and `BF_END` on every cycle. `window.backfill` (default `1d`) sets the first-run lookback, and `window.overlap` (default `0s`) rewinds later runs slightly to catch late-arriving edits.

A complete runnable offline brain with sensors, routines, event-triggered agents, and schemas lives in [examples/brain/](https://github.com/fmind/brain-framework/tree/main/examples/brain).

## 2. Choose how loops trigger

Every loop runs in either `mode: cycle` (default; manual, scheduled, or event-triggered) or `mode: daemon` (long-running listener supervised continuously by `bf watch`).

| Trigger in `when:` (cycle loops)                           | Behavior                                                                  |
| :--------------------------------------------------------- | :------------------------------------------------------------------------ |
| Omit `when:`                                               | Manual only via `bf run <loop>`                                           |
| `30m`, `@daily`, `"30 7 * * 1"`                            | Interval or 5-field cron schedule                                         |
| `{every: 1d, backfill: 7d, overlap: 1h}`                   | Schedule with per-trigger time-window overrides (`cron:` works too)       |
| `{cron: "0 8 * * 1-5", max_delay: 3h}`                     | Skips stale missed cron fires older than `max_delay:` after sleep/wake    |
| `{event: "records.ingested", active_hours: "07:00-21:00"}` | Holds quiet-hour events/schedules until the local wall-clock window opens |
| `{event: "records.ingested", debounce: 10s}`               | Runs after matching events, coalescing bursts with optional `debounce:`   |
| `{event: {kind: ..., source: ..., where: {...}}}`          | Matches events using declarative dot-path predicates                      |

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

Passive `mode: daemon` listeners stay running cheaply in plain code, while agents wake on a schedule or matching event, run your preferred coding harness, and write outcomes back to the brain. Combine both in `bf.yaml` so the same agent runs scheduled checks and replies immediately when live messages or custom events arrive:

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

## 4. Coordinate pools and supporting files

- **Taxonomy, groups, gates & views**: Top-level `groups.<name>:` defines reusable loop defaults (`pool`, `timeout`, `active_hours`, `ingest`, `window`, `view`, `env`, `env_from`, `gate`, `gate_timeout`, `network`, `home`) inherited by loops declaring `group: <name>` (per-loop values override; cycle loops opt out of group `ingest:` with `ingest: false` or group `gate:` with `gate: false`; daemons inherit `view`, `env`, `env_from`, and `home` only). `group:` also filters `bf status --loops --group <name>` and `bf run --group <name> [--due|--failed]`. Optional `gate:` runs a lightweight pre-check (timeout `gate_timeout:`, default `60s`) before `run:`: exit `10` skips silently, exit `75` defers, and exit `0` pipes stdout (or original stdin) to `run:`. Event runs triggered by `records.ingested` also receive bounded `BF_CHANGED_REFS`. Optional `home: isolated` confines `HOME`/`XDG_*` to a private `0700` `.bf/state/<loop>/home/`. Optional `view:` binds `BF_VIEW` fail-closed inside the child process to a read-only allowlist declared under `views:` without `exclude_attrs` (views may opt in specific intent kinds via `allow_intents:`). `bf view export <VIEW> <DEST>` materializes a standalone, scrubbed, indexed projection (`views.<name>.exclude_attrs`) for file-reading sandboxes.
- **Timers, intents & network grace**: Schedule one-shot events via `bf emit --at ISO | --in DUR [--id ID]` (manage with `bf timers list|cancel`). Queue approval-gated actions with `bf intent propose|list|show|approve|reject|prune` (SHA-256-sealed payloads with optional `--sha256` prefix check and `--at`/`--in` scheduled `intent.approved`). Mark loops or groups `network: true` and configure top-level `watch: {wake_settle, network_probe}` so `bf watch` holds network loops while offline, preserves wake retries, emits `watch.network` transitions, and resumes automatically on reconnect.
- **Named schedules, cooldowns & exit codes `10`/`75`**: Schedule triggers accept optional `name:` (exposed via `BF_SCHEDULE`); event triggers accept optional `cooldown:` (minimum wait after a successful event run before firing again, never triggered by `exit 10` skips). Exit `10` marks a cycle run `skipped` (increments `skips`, advances cursors/schedules without updating `last_change`, ingesting stdout, or emitting `loop.failed`). Exit `75` (`EX_TEMPFAIL`) marks a cycle or daemon `deferred` (backing off silently without incrementing `failures`/`consecutive_failures`, dead-lettering events, or emitting `loop.failed`; `bf run --due` exits `0`). Staying `deferred` beyond its overdue window (`max(3*every, every+1h)` or cron delay on scheduled loops, `24h` on event-only loops, `6h` on daemons) surfaces `overdue` in `bf status` as `deferred overdue`.

- **Zero hidden magic**: You can omit `run:` only for zero-argument scripts at `<dir>/<name>` (or `.sh`/`.py`) under `sensors/`, `routines/`, or `agents/`. Always declare `ingest:` explicitly on loops (or their `groups.<name>:`) that write records to `memories/`.
- **Concurrency pools**: Map `concurrency:` to plain integer worker caps (`1..32`, e.g. `{default: 4, agents: 2}`) and assign slow or shared-credential loops with `pool:` so long runs never starve quick sensors. Put shared `pool`, `timeout`, `active_hours`, `ingest`, `window`, `view`, `env`, and `env_from` defaults under `groups.<name>:`. Event triggers always dispatch ahead of schedules.
- **Offline recovery**: `bf watch` backs off failing scheduled loops (`1m..6h`), event triggers (`10s..60s`), and daemons (`1s..5m`), and sweeps failed scheduled loops and daemons automatically after recovery, wake jumps, or `SIGUSR1` (see [Operations](operations.md)).
- **Supporting folders**: Keep reusable API clients in `clients/` and prompt templates in `prompts/`.

Next, run loops continuously in [Operations](operations.md), review trust boundaries in [Security](security.md), or look up exact `BF_*` variables and predicate operators in [Reference](reference.md#loop-environment-placeholders-and-event-predicates).
