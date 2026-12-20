# Loops, Daemons, and Recovery

Reference for authoring, running, debugging, and recovering Brain Framework loops (`bf.yaml`, `version: 23`).

## `bf.yaml` Loop Rules

- **Commands**: Literal `run:` argv (`shell=False`); omit `run:` only for zero-arg `<dir>/<name>{,.sh,.py}` scripts in `sensors/`, `routines/`, or `agents/`.
- **Outputs & sources**: Explicit `ingest:` (`upsert` | `snapshot` | `{mode, schema, search}` targeting `memories/<loop>.jsonl`, or `false` to opt out of a group default) is mutually exclusive with `emit:` and `mode: daemon`. Declare `bf ingest`-only memory streams under top-level `sources:` (`{description?, schema?, search?: exclude}`).
- **Pools, groups & daemons**: `concurrency:` accepts integer `workers` (`1..32`) or `{pool: workers}` maps. Declare reusable `pool`, `timeout`, `active_hours`, `ingest`, `window`, `view`, `env`, `env_from`, `gate`, `gate_timeout`, `network`, and `home` defaults under top-level `groups.<name>:` (inherited by loops declaring `group: <name>`; opt out of group `ingest:`/`gate:` with `false`; daemons inherit `view`, `env`, `env_from`, and `home` only). `mode: daemon` runs under `bf watch` and forbids `when:`, `window:`, `timeout:`, and `pool:`.
- **Views, gates, isolation & exit codes**: `group:` labels filter `bf status --loops --group <G>` and `bf run --group <G> [--due|--failed]`; optional `view:` binds `BF_VIEW` fail-closed (`exclude_attrs` is export-only via `bf view export <VIEW> <DEST>`; `allow_intents` permits `bf intent propose` for listed kinds). Optional `gate:` runs before `run:` (exit `10` skips, `75` defers, `0` pipes stdout or original stdin); `home: isolated` confines `HOME`/`XDG_*` to `0700` `.bf/state/<loop>/home/`; `network: true` holds loops while offline using `watch: {wake_settle, network_probe}`. Exit `10` marks a cycle `skipped` (increments `skips`, advancing cursors without `last_change` or ingest/emit); exit `75` (`EX_TEMPFAIL`) marks a cycle or daemon `deferred` (holding watermarks, backing off silently, no `loop.failed`, `bf run --due` exits `0`, surfacing `deferred overdue` if stuck).
- **Triggers & quiet hours**: `cron:`/`every:` triggers accept optional `name:` (exposed via `BF_SCHEDULE`); `cron:` triggers accept optional `max_delay:` (`1s..7d`) to skip stale missed fires after downtime; `event:` triggers accept optional `cooldown:` (`1s..7d`) to throttle after successful event runs (never skips); schedule and event triggers accept optional `active_hours: "HH:MM-HH:MM"` (in brain `timezone:`) to defer routine runs outside the window while keeping unguarded urgent triggers active 24/7.
- **Secrets**: Allowlist host or `.env` variables in per-loop `env_from:` or `groups.<name>.env_from:`; linker, proxy, git, `UV_*`, `PIP_*`, `PATH`, `HOME`, and `BF_*` keys are blocked.

## Streams and Tokens

- `stdin`: matched events as JSONL.
- `stdout`: records (`ingest:`) or events (`emit:`) as JSON/JSONL.
- `stderr`: redacted structured logs appended to `logs/<loop>.jsonl`.
- Argv placeholders: `{{brain}}`, `{{loop}}`, `{{state}}`, `{{start}}`, `{{end}}` (`BF_TRIGGER`, `BF_RUN`, `BF_SCHEDULE`, and bounded `BF_CHANGED_REFS` arrive via environment).

## Operate

```bash
bf status --loops -f text                        # Per-loop health, failures, lag
bf state show <loop> -f text                     # O(1) checkpoint, safe mid-run
bf logs <loop> --errors -f text                  # Inspect redacted stderr/run logs
bf run <loop> --dry-run                          # Preview argv, env, window
bf run --failed --dry-run                        # Preview/rerun failed scheduled/manual loops
bf pause <loop> --for 2h && bf resume <loop>     # Mute without editing bf.yaml
bf emit loop.wake --data '{"id":"w1"}' --dedupe  # Append immediate event (add --in/--at/--id for one-shot timer)
bf timers list -f text                           # Inspect pending timers (cancel via bf timers cancel ID)
bf intent list -f text                           # Review pending SHA-256-sealed action intents
```

## Recover

- **Observe `bf watch`**: inspect with `bf status --watch` (never launch two supervisors). Send `SIGUSR1` to wake daemon backoffs and retry failed scheduled loops.
- **State cleanup & KV**: store private loop keys atomically (`0600`) with `bf state kv <get|set --ttl|del> [--loop LOOP]`, clear failure/backoff/lag/dead-letter state without wiping cursors or history via `bf state reset <loop> --errors`, reset cursors via `bf state reset <loop>`, and clean removed-loop/lock artifacts via `bf state prune` (preserves `timers.json` and `intents.json`).
- **Cache rebuild**: stop `bf watch`, delete only `.bf/cache/` (never `.bf/state/`), then run `bf build`.
- **Soft-delete records**: list IDs in `memories/<source>.forgotten`.
