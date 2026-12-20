# Loops, Daemons, and Recovery

Reference for authoring, running, debugging, and recovering Brain Framework loops (`bf.yaml`, `version: 22`).

## `bf.yaml` Loop Rules

- **Commands**: Literal `run:` argv (`shell=False`); omit `run:` only for zero-arg `<dir>/<name>{,.sh,.py}` scripts in `sensors/`, `routines/`, or `agents/`.
- **Outputs & sources**: Explicit `ingest:` (`upsert` | `snapshot` | `{mode, schema, search}` targeting `memories/<loop>.jsonl`) is mutually exclusive with `emit:` and `mode: daemon`. Declare `bf ingest`-only memory streams under top-level `sources:` (`{description?, schema?, search?: exclude}`).
- **Pools & daemons**: `concurrency:` pools accept integer `workers` (`1..32`) or `{workers?, timeout?, active_hours?, env_from?}` objects (loops inherit their pool's `timeout:` and `active_hours:` when omitted, and loops explicitly assigned `pool: <name>` inherit `concurrency.<name>.env_from` unioned with loop `env_from:`; loops without `pool:` do not inherit pool `env_from:`). `mode: daemon` runs under `bf watch` and forbids `when:`, `window:`, `timeout:`, and `pool:`.
- **Groups, views & exit codes**: Optional `group:` labels filter `bf status --loops --group <G>` and `bf run --group <G> [--due|--failed]`; optional `view:` binds `BF_VIEW` fail-closed; `bf view export <VIEW> <DEST>` writes a standalone scrubbed projection using `views.<name>.exclude_attrs`. Exit `10` marks a cycle `skipped` (increments `skips`, advancing cursors without `last_change` or ingest/emit); exit `75` (`EX_TEMPFAIL`) marks a cycle or daemon `deferred` (holding watermarks, backing off silently, no `loop.failed`, surfacing `overdue` if stuck).
- **Triggers & quiet hours**: `cron:`/`every:` triggers accept optional `name:` (exposed via `BF_SCHEDULE`); `cron:` triggers accept optional `max_delay:` (`1s..7d`) to skip stale missed fires after downtime; `event:` triggers accept optional `cooldown:` (`1s..7d`) to throttle after successful event runs (never skips); schedule and event triggers accept optional `active_hours: "HH:MM-HH:MM"` (in brain `timezone:`) to defer routine runs outside the window while keeping unguarded urgent triggers active 24/7.
- **Secrets**: Allowlist host or `.env` variables in per-loop `env_from:` or named pool `concurrency.<pool>.env_from:`; linker, proxy, git, `UV_*`, `PIP_*`, `PATH`, `HOME`, and `BF_*` keys are blocked.

## Streams and Tokens

- `stdin`: matched events as JSONL.
- `stdout`: records (`ingest:`) or events (`emit:`) as JSON/JSONL.
- `stderr`: redacted structured logs appended to `logs/<loop>.jsonl`.
- Argv placeholders: `{{brain}}`, `{{loop}}`, `{{state}}`, `{{start}}`, `{{end}}` (`BF_TRIGGER` and `BF_RUN` arrive via environment).

## Operate

```bash
bf status --loops -f text                        # Per-loop health, failures, lag
bf state show <loop> -f text                     # O(1) checkpoint, safe mid-run
bf logs <loop> --errors -f text                  # Inspect redacted stderr/run logs
bf run <loop> --dry-run                          # Preview argv, env, window
bf run --failed --dry-run                        # Preview/rerun failed scheduled/manual loops
bf pause <loop> --for 2h && bf resume <loop>     # Mute without editing bf.yaml
bf emit loop.wake --data '{"id":"w1"}' --dedupe  # Append immediate event
```

## Recover

- **Observe `bf watch`**: inspect with `bf status --watch` (never launch two supervisors). Send `SIGUSR1` to wake daemon backoffs and retry failed scheduled loops.
- **State cleanup**: clear dead-letter counters via `bf state ack <loop>`, clear failure/backoff/lag state without wiping cursors or history via `bf state reset <loop> --errors`, reset cursors via `bf state reset <loop>`, and clean removed-loop artifacts via `bf state prune`.
- **Cache rebuild**: stop `bf watch`, delete only `.bf/cache/` (never `.bf/state/`), then run `bf build`.
- **Soft-delete records**: list IDs in `memories/<source>.forgotten`.
