# Events

## Purpose

An append-only local event bus lets builds, ingests, daemons, and loops coordinate asynchronously without an external message broker. Pure-Python predicates, trailing-edge debounce, durable delayed timers, and explicit per-loop cursors keep automation predictable and inspectable.

## Non-goals

- No external broker, webhook server, or `jq` dependency for event filtering.
- No automatic replay of historical events when adding or resetting a loop.

## Examples

```bash
# Schedule a delayed wakeup and inspect bus/timers read-only
bf emit loop.wake --source triage --data '{"target":"triage"}' --in 10m
bf events --since 0 --format jsonl
bf events --timers --format text
```

```yaml
# Event trigger with pure-Python predicate and trailing-edge debounce
when:
  event:
    kind: loop.message
    source: chat
    where: { data.direct: true, data.channel: { prefix: "ops-" } }
  debounce: 10s
```

## Requirements

### Requirement: Append-Only Event Bus and Delayed Timers

Events MUST append to `.bf/state/events.jsonl`, and delayed wakeups MUST persist in `.bf/state/timers.jsonl`.

- **Problem**: in-memory queues lose pending events and wakeups when `bf watch` restarts.
- **Solution**: append to `0600` `events.jsonl` (deduping via `--dedupe` or `emit:`), gating `loop.succeeded` emission to subscribed loops while always emitting `loop.failed`, and promoting `--in`/`--at` timers in `watch` and `run --due`.
- **Limits**: compacts at `10,000` lines or `16 MiB`.

#### Scenario: Delayed timer queued

- **WHEN** `bf emit loop.wake --in 10m` runs
- **THEN** `.bf/state/timers.jsonl` stores the timer, `stdout` emits `"mode": "timer"`, and `bf events --timers` shows it read-only

### Requirement: Pure-Python Predicates and Debounce

`where:` predicates MUST filter events in pure Python and `debounce:` MUST coalesce bursts before dispatch.

- **Problem**: noisy bursts waste agent runs, and delegating filters to `jq` adds a runtime dependency.
- **Solution**: evaluate dot-path predicates (scalar, `{in}`, `{exists}`, `{prefix}`) in Python with trailing-edge `debounce:`.
- **Limits**: `debounce:` `1s..1h`, max wait `min(4x, 1h)`.

#### Scenario: Burst of matching events coalesces

- **WHEN** multiple `records.ingested` events arrive within a loop's `debounce: 10s` window
- **THEN** the loop runs once after the quiet period with the coalesced events on `stdin`

### Requirement: Self-Loop Guard and Retry Isolation

Event loops MUST suppress self-triggers and isolate retry failures from schedules.

- **Problem**: self-triggered events or broken handlers spin forever or starve schedules.
- **Solution**: ignore self-sourced `loop.succeeded`/`loop.failed` unless `source:` names the loop; retry with backoff.
- **Limit**: `3` retries max.
- **Failure**: dead-letters (`dead_lettered++`), spares schedules.

#### Scenario: Dead-lettered event spares schedule

- **WHEN** an event-triggered loop fails 3 consecutive retries
- **THEN** `dead_lettered` increments in `bf status --loops` while periodic schedules keep running

### Requirement: Explicit Cursor Anchoring

Loop cursors MUST anchor at the current bus head on creation or reset without replaying historical events.

- **Problem**: replaying weeks of old events when adding or resetting a loop triggers unintended automation storms.
- **Solution**: anchor new/reset loops at `event_seq`, amortize non-matching cursor flushes (`2,000` events or `4 MiB`), and report lag via `events_missed` and `BF_EVENTS_MISSED`.

#### Scenario: Reset skips old history

- **WHEN** bus head is `40` and `bf state reset triage` runs
- **THEN** `triage` anchors at `event_seq: 40` without replaying events `1..40`
