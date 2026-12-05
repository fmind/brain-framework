# Loops

## Purpose

Loops let users plug any shell script, Python sensor, or coding-agent command into a brain without embedding integrations into `bf`. Each loop runs under explicit least-privilege rules: literal `argv`, per-loop secret allowlists, standard `stdin`/`stdout`/`stderr` JSONL streams, and concurrency pool locks.

## Non-goals

- No built-in provider SDKs, shell evaluation (`shell=True`), or general templating DSL.
- No hidden folder magic that silently enables ingestion or alters timeouts.

## Examples

```yaml
# bf.yaml: explicit run, per-loop env_from, explicit ingest, named pool
concurrency: { default: 4, interactive: 2 }
loops:
  github-issues:
    run: [python3, sensors/github-issues.py, owner/repo, "{{start}}", "{{end}}"]
    env_from: [GH_TOKEN]
    ingest: upsert
    when: 30m
```

```bash
bf run github-issues --dry-run   # preview resolved argv and ingest target
bf run github-issues             # execute once under per-loop lock
bf state show github-issues      # inspect prior checkpoint in O(1) read-only
```

## Requirements

### Requirement: Zero-Magic Script Resolution and Explicit Ingest

Folder conventions MUST locate scripts only when `run:` is omitted, and `ingest:` MUST be explicit.

- **Problem**: hidden folder magic makes `bf.yaml` hard to audit.
- **Solution**: resolve `sensors/`, `routines/`, `agents/` only without `run:`; allow per-loop `ingest.search: include | exclude`; forbid `ingest:` with `emit:` and cycle keys (`when:`, `window:`, `ingest:`, `timeout:`, `pool:`) on `mode: daemon`.
- **Limit**: default `mode:` `cycle`; default `timeout:` `5m` (`1s..24h`).

#### Scenario: Daemon with ingest rejected

- **WHEN** a loop declares both `mode: daemon` and `ingest: upsert`
- **THEN** `bf check` and `bf run` exit `1`

### Requirement: Literal `argv` Execution and Two-Stream I/O

Loops MUST execute without a shell and keep data on `stdout`, logs on `stderr`.

- **Problem**: shell execution enables injection, and logs on `stdout` corrupt JSONL ingestion.
- **Solution**: run literal `argv` in isolated process groups, pass events on `stdin`, ingest `stdout`, log redacted `stderr`.
- **Limit**: `7` `{{...}}` tokens (`brain`, `loop`, `state`, `start`, `end`, `trigger`, `run`).

#### Scenario: Shell operators passed literally

- **WHEN** a loop defines `run: [echo, "hello; rm -rf /"]`
- **THEN** the child receives `"hello; rm -rf /"` literally with no shell invocation

### Requirement: Blocked Env Overrides and Log Redaction

Loops MUST block unsafe runtime env overrides and redact secrets from saved logs.

- **Problem**: linker, TLS, or interpreter overrides hijack child processes, and raw `stderr` leaks tokens.
- **Solution**: reject `LD_*`, `PYTHON*`, `UV_*`, `PIP_*`, `PATH`, and TLS/proxy overrides; strip relative `PATH` segments; validate `.bf/state/<loop>` confinement; scrub `env_from:` values (`>= 8` chars) and token/PEM patterns in `logs/`.

#### Scenario: Secret written to stderr is redacted

- **WHEN** a loop prints an `env_from:` token (`>= 8` chars) to `stderr`
- **THEN** `logs/<loop>.jsonl` records `[REDACTED]` instead of the raw token

#### Scenario: Dangerous override key rejected

- **WHEN** `bf.yaml` declares `LD_PRELOAD` or `PYTHONPATH` under loop `env:`
- **THEN** `bf check` and `bf run` exit `1` rejecting the blocked key

### Requirement: Named Concurrency Pools and Per-Loop Locks

Cycle loops MUST honor named concurrency pools and never overlap with themselves.

- **Problem**: slow agents starve fast sensors, and overlapping runs of one loop corrupt cursors and rate limits.
- **Solution**: schedule loops inside named `concurrency:` pools and guard each loop with `.bf/locks/loop-<name>.lock`.
- **Limit**: concurrency pool capacity `1..32` (default `4`).

#### Scenario: Overlapping run fails closed

- **WHEN** a second `bf run github-issues` starts while `.bf/locks/loop-github-issues.lock` is held
- **THEN** the second invocation exits `1` without running

### Requirement: Read-Only Single-Loop State Inspection

`bf state show <loop>` MUST inspect one loop's state in O(1) without mutating disk or scanning the corpus.

- **Problem**: `bf status --loops` scans the whole brain just to read one loop.
- **Solution**: read `.bf/state/<loop>.json` via `O_NOFOLLOW` into normalized fields (`exists`, `last_success`, `last_change`, `last_run` capped at `4 KiB`, `paused`).
- **Failure**: exit `2` on unknown loops; `1` on corrupt/unsafe files.

#### Scenario: Unknown loop exits 2

- **WHEN** `bf state show missing` runs for an undeclared loop
- **THEN** exit `2` and leave `.bf/state/` untouched on disk

#### Scenario: Corrupt state file exits 1

- **WHEN** `bf state show broken` runs against invalid JSON in `.bf/state/broken.json`
- **THEN** exit `1` without modifying `.bf/state/broken.json` on disk

### Requirement: Dry-Run Previews and Failed Loop Recovery

`bf run --dry-run` MUST preview resolved execution metadata read-only, and `bf run --failed` MUST retry failed cycle loops cleanly.

- **Problem**: debugging env/window wiring risks side effects, and backoff delays recovery after transient outages.
- **Solution**: report `window`, redacted `env_keys`, and `missing_env_from` on `--dry-run`; retry enabled, unpaused failed cycle loops (excluding event-only loops) on `--failed`.

#### Scenario: Event-only failed loop skipped by failed recovery

- **WHEN** an event-only loop and a scheduled loop are both failed and `bf run --failed` runs
- **THEN** only the scheduled loop executes while the event-only loop stays on event retry backoff

### Requirement: Orphaned Loop Artifact Pruning

`bf state prune` MUST delete only unlocked state, lock, and log artifacts of removed loops.

- **Problem**: removing or renaming loops leaves stale state files, directories, locks, and logs behind.
- **Solution**: delete orphaned `.bf/state/<loop>.json`, `.bf/state/<loop>/`, unlocked `.bf/locks/loop-*.lock`, and `logs/<loop>.jsonl`, skipping active locked runs.

#### Scenario: Active orphan loop spared during prune

- **WHEN** two removed loops leave artifacts while one still holds its lock during `bf state prune`
- **THEN** only the idle loop's artifacts are deleted and the locked loop stays intact
