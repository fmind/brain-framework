# Loops, Daemons, and Recovery

Reference for authoring, running, debugging, and recovering Brain Framework loops (`bf.yaml`, `version: "0.45"`).

## `bf.yaml` Loop Rules

### Commands and outputs

- **Commands**: Use literal `run:` argv on the loop or its group (`shell=False`), plus optional `args:` appended to the resolved command.
- **Explicit executables only**: `bf` never scans folders by name, checks extensions, or inspects shebangs. Both `bf check --only loops` and runtime execution (`bf run` and `bf watch` daemons) enforce POSIX executable readiness (`PATH` lookup or non-symlink owner-executable file not writable by group/others).
- **Ingest vs emit**: Explicit `ingest:` (`upsert`, `snapshot`, `{mode, schema, search, allow_empty, rolling, max_drop_ratio}` targeting `memories/<loop>.jsonl`, or `false` to opt out of a group default) is mutually exclusive with `emit:` and `mode: daemon`.
- **Manual sources**: Declare `bf ingest`-only memory streams under top-level `sources:` (`{description?, schema?, search?: exclude}`), and do not list the same name in both `sources:` and `loops.<name>.ingest:`.

### Pools, groups, and daemons

- **Concurrency**: Accept integer `workers` (`1..32`) or `{pool: workers}` maps.
- **Groups**: Declare reusable `extends`, `pool`, `timeout`, `active_hours`, `debounce`, `run`, `ingest`, `window`, `view`, `env`, `env_from`, `require_network`, and `home` defaults under top-level `groups.<name>:`.
- **Inheritance**: Loops inherit group defaults via `group: <name>` and opt out of group `ingest:` with `false`.
- **Daemon inheritance**: Daemons inherit only `run`, `view`, `env`, `env_from`, and `home`.
- **Daemon limits**: `mode: daemon` runs under `bf watch` and forbids `when:`, `window:`, `timeout:`, `pool:`, `ingest:`, and `require_network:`.

### Views, isolation, and exit codes

- **Group and glob filters**: Use `group:` labels with `bf status --loops --group <G>` and `bf run --group <G> [--due|--failed]`, or globs/`--all` on `run`, `pause`, `resume`, and `state reset`.
- **Views**: Optional `view:` binds `BF_VIEW` fail-closed (`views.<name>.export` rules `exclude_attrs` and `source_filters` are export-only via `bf export <VIEW> <DEST>`).
- **Home isolation**: `home: isolated` confines `HOME` to `0700` `.bf/state/<loop>/home/`.
- **Network gating**: `require_network: true` holds loops while offline using `watch: {wake_settle}` and a built-in TCP dial probe.
- **Exit `3` (clean miss)**: Returned by `bf track seen|decide|cooldown --check` when state is valid and the key is absent or expired.
- **Exit `10` (`skipped`)**: Marks a cycle skipped and advances cursors without `last_change`.
- **Exit `75` (`EX_TEMPFAIL`)**: Marks a cycle or daemon deferred, holds watermarks, backs off exponentially without setting `failed`, and stays excluded from `bf logs --errors`.

### Triggers and secrets

- **Schedule triggers**: `cron:` and `every:` accept optional `name:` (exposed via `BF_SCHEDULE`), and `cron:` accepts optional `max_delay:` (`1s..7d`).
- **Event triggers**: `event:` accepts `debounce:` (`1s..1h`) and `cooldown:` (`1s..7d`).
- **Quiet hours**: Schedule and event triggers accept `active_hours: "HH:MM-HH:MM"` in brain `timezone:`.
- **Secret allowlists**: Allowlist host environment variables in per-loop `env_from:` or `groups.<name>.env_from:` (no `.env` file loading).
- **Blocked env keys**: Linker, proxy, TLS, git, `UV_*`, `PIP_*`, `PATH`, `HOME`, and `BF_*` keys are blocked.
- **Resource limits**: `bf.yaml`/`schemas/*.json` `1 MiB`, Markdown note `4 MiB`, ingest batch `16 MiB`, single JSONL `256 MiB` (`<= 20k` records sweet spot). Snapshot ingests block emptying or dropping >50% of 10+ records unless `--allow-removal` is passed.

## Streams and Environment

- **`stdin`**: Matched events as JSONL.
- **`stdout`**: Records (`ingest:`) or events (`emit:`) as JSON/JSONL.
- **`stderr`**: Redacted structured logs appended to `logs/<loop>.jsonl`.
- **Environment**: `BF_BRAIN`, `BF_LOOP`, `BF_STATE` (`.bf/state/<loop>/`), `BF_RUN`, `BF_TRIGGER`, `BF_START`, `BF_END`, `BF_VIEW`, `BF_SCHEDULE`, `BF_EVENTS_MISSED`, and JSON-array `BF_CHANGED_REFS` (bounded to 64 KiB).

## Operate

```bash
bf status --loops                                # Per-loop health, failures, lag
bf state show <loop>                             # Resolved loop config + checkpoint (.bf/state/loops/<loop>.json)
bf logs <loop> --errors                          # Inspect redacted stderr/run logs (excludes exit 10/75)
bf run <loop> --dry-run                          # Preview selected loop without executing
bf run --due                                     # Dispatch due event-driven and scheduled loops
bf run --failed --dry-run                        # Preview/rerun failed scheduled/manual loops
bf pause <loop> --for 2h && bf resume <loop>     # Mute without editing bf.yaml (accepts globs or --all)
bf emit loop.wake --data '{"id":"w1"}'           # Append deduplicated event
bf watch                                         # Read-only live TUI cockpit (TTY default)
bf watch --no-tui                                # Headless plain text snapshot stream (also default when piped)
bf watch --jsonl                                 # Headless streaming JSONL telemetry
```

## Recover

- **Observe `bf watch`**: Inspect with `bf status --every 2s` and never launch two supervisors.
- **Immediate sweep**: Send `SIGUSR1` to wake daemon backoffs and retry backed-off scheduled/event loops immediately.
- **Clear errors only**: Run `bf state reset <loop> --errors` to clear failure, backoff, and dead-letter state without wiping cursors.
- **Reset cursors**: Run `bf state reset <loop>` to reset cursors completely.
- **Prune orphans**: Run `bf state prune` to clean orphaned state files, dirs, logs, and unlocked lock files.
- **Loop dedup and cooldown state**: Manage `.bf/state/<loop>/` JSON state with `bf track seen|decide|cooldown <loop>` (`--until` accepts durations like `24h` or `7d` as well as RFC3339 timestamps, and clean `--check` misses exit `3`).
- **Rebuild cache**: Stop `bf watch`, delete only `.bf/cache/` (never `.bf/state/`), then run `bf build`.
- **Soft-delete records**: List IDs in `memories/<source>.forgotten`.
