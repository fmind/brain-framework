# Loops

Declare plain executable programs as **loops** in `bf.yaml` (`version: 27`) to keep tool feeds fresh and run continuous, always-on agents. Every loop communicates over standard UNIX streams with per-loop host-env allowlists and zero built-in LLMs or language assumptions.

## 1. Write your first sensor {#ingest-sensor-records}

A sensor is any executable script that prints JSON Lines records to `stdout` and logs to `stderr`. Here is a minimal sensor in `sensors/github-issues.py`:

```python
#!/usr/bin/env python3
"""Emit JSONL issue records to stdout and status logs to stderr."""
import json
import os
import sys

repo = sys.argv[1]
since = os.environ["BF_START"]  # Window start managed automatically by bf
token = os.environ["GH_TOKEN"]  # Forwarded only because env_from allows it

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
# yaml-language-server: $schema=https://raw.githubusercontent.com/fmind/brain-framework/v45.0.0/docs/bf.schema.json
version: 27
name: my-brain
groups:
  collector:
    run: [./bin/my-collector]
    env_from: [GH_TOKEN]
loops:
  github-issues:
    description: Collect GitHub issues incrementally into memories/github-issues.jsonl.
    group: collector
    args: [github-issues, owner/repo]
    ingest: upsert
    when: 30m
```

Preview, run once, and inspect health from the CLI (export `GH_TOKEN` in the host environment first):

```bash
bf run github-issues --dry-run
bf run github-issues
bf status
```

> **Standard UNIX streams**: Matched events arrive on `stdin`, JSONL records (`ingest:`) or events (`emit:`) go to `stdout`, and bounded `stderr` output is redacted and saved to `logs/<loop>.jsonl`.

- **Ingestion modes (`ingest:`)**: `upsert` preserves existing line order with atomic replacement and incremental cache sync. `snapshot` replaces the source set (guarded by `--allow-removal`, `.forgotten`, and optional `allow_empty`, `rolling`, and `max_drop_ratio` settings). Object form `ingest: {mode, schema, search, allow_empty, rolling, max_drop_ratio}` binds a shared schema, tunes snapshot guards, or sets `search: exclude`. For `bf ingest`-only memory sources without a loop, declare them under top-level `sources:` (`{description?, schema?, search?}`).
- **Time windows (`window:`)**: `bf` passes `BF_START` and `BF_END` on every cycle. `window.backfill` (default `1d`) sets the first-run lookback, and `window.overlap` (default `0s`) rewinds later runs slightly to catch late-arriving edits.

A complete runnable offline brain lives in [examples/brain/](../examples/brain/README.md).

## 2. Choose how loops trigger

Every loop runs in either `mode: cycle` (default, manual, scheduled, or event-triggered) or `mode: daemon` (long-running listener supervised continuously by `bf watch`).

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

```yaml
concurrency:
  default: 4
  interactive: 2
loops:
  chat:
    description: Stream incoming messages as events.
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

## 4. Coordinate pools, groups, and exit codes

- **Groups (`groups.<name>:`)**: Define reusable loop defaults (`extends`, `run`, `debounce`, `pool`, `timeout`, `active_hours`, `ingest`, `window`, `view`, `env`, `env_from`, `require_network`, `home`) inherited by loops declaring `group: <name>`. Per-loop values override, and cycle loops opt out of group `ingest:` with `ingest: false`. Loops can append extra literal arguments to resolved `run:` with `args:`. Daemons inherit `run`, `view`, `env`, `env_from`, and `home` only.
- **Explicit executables only**: Every loop requires an explicit `run:` (either on the loop or its group). `bf` never scans folders by name, never checks file extensions, and never inspects shebangs. Both `bf check --only loops` and runtime execution (`bf run` and `bf watch` daemons) verify POSIX executable readiness (`PATH` lookup or non-symlink owner-executable file not writable by group/others).
- **Network grace & wake settle**: Mark loops or groups `require_network: true` and configure top-level `watch: {wake_settle}` so `bf watch` holds network loops while offline using its built-in TCP dial probe and resumes automatically on reconnect.
- **Named schedules, cooldowns & exit codes `10`/`75`**: Schedule triggers accept optional `name:` (`BF_SCHEDULE`). Event triggers accept optional `cooldown:`. Exit `10` marks a cycle run `skipped` (advancing cursors/schedules without updating `last_change`, ingesting stdout, or emitting `loop.failed`). Exit `75` (`EX_TEMPFAIL`) marks a cycle or daemon `deferred` (backing off exponentially without incrementing failures, setting `failed`, or dead-lettering events).
- **Concurrency pools**: Map `concurrency:` to integer worker caps (`1..32`, e.g. `{default: 4, agents: 2}`) and assign loops with `pool:`. Event triggers always dispatch ahead of schedules (including under `bf run --due`).
- **Per-loop private state**: Loops receive `BF_STATE` pointing to `.bf/state/<loop>/` (and `home/` when `home: isolated`) to store checkpoints or helper files directly.

Next, run loops continuously in [Operations](operations.md), review trust boundaries in [Security](security.md), or look up exact `BF_*` variables and predicate operators in [Reference](reference.md#loop-environment-placeholders-and-event-predicates).
