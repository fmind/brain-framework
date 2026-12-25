# Operations

Once your [loops](loops.md) work with `bf run`, hand them to `bf watch` for continuous 24/7 supervision. Control live loops, inspect checkpoints, upgrade versions, and recover from failures without editing `bf.yaml` or disturbing unrelated state.

## 1. Supervise continuously (`bf watch`)

`bf watch` uses event-driven filesystem watching (`fsnotify` with a `150ms` debounce and `30s` reconciliation sweep) to supervise note rebuilds, schedules, events, and always-on daemons in one process:

```bash
# Read-only live TUI cockpit on a TTY (plain text when piped or --no-tui)
bf watch

# Headless structured telemetry for systemd or launchd
bf watch --jsonl

# Attach the same read-only live cockpit from another terminal
bf status --watch 2
```

On an interactive terminal, `bf watch` opens a read-only **Bubble Tea v2** cockpit (`Loops`, `Events`, `Logs`, `Health`) with an adaptive light/dark theme, live pool gauges, wrapped error details, recent-run history indicators, automatic side-by-side layout on wide terminals (`>= 150` cols), and multi-column source counts. Navigate with `1`-`4` or `Tab`/`Shift+Tab`, `j`/`k` (or arrows), `/` to search, `a` to toggle attention loops, `L`/`E` to jump from a loop to its logs or events, `f`/`g`/`m` to filter (`group`/`source`/`loop`), `s`/`o` to sort, `Enter` to zoom the detail card, `d` to toggle details, `[`/`]` (or `PgUp`/`PgDn`) to scroll details, `r` to refresh, `p` to pause refresh, `t` to toggle theme, `?` for help, and `q` to quit. Control mutations stay explicit on the CLI (`bf pause`, `bf resume`, `bf run`, `bf state reset`).

`bf status --watch N` attaches the same strictly read-only cockpit on an interactive TTY (plain text when piped, `TERM=dumb`, or `--json`).

For 24/7 operation, run `bf watch --jsonl --brain /path/to/brain` under `systemd --user` or `launchd`. After sleep or offline drops, `bf watch` detects wall-clock wake jumps, applies `watch.wake_settle`, runs periodic recovery sweeps, and responds to `SIGUSR1` (POSIX).

## 2. Control live loops and forgotten records

Operate live loops without editing `bf.yaml` (`run`, `pause`, `resume`, and `state reset` accept `path.Match` globs and `--all`):

```bash
bf pause github-issues --for 2h                  # Mute a flaky loop temporarily
bf resume github-issues                          # Resume early
bf state show github-issues                      # Inspect resolved loop config and checkpoint in .bf/state/loops/
bf logs github-issues --errors --since 24h       # Inspect recent redacted error logs (ignores exit 10/75)
bf state reset github-issues --errors            # Clear error/backoff/dead-letter state without wiping cursors
bf state prune --dry-run                         # Preview orphaned loop state, dirs, logs, and locks
```

If an ingested record should stay removed on future syncs, list its ID (one per line, bare `<id>` or `<source>:<id>`) in `memories/<source>.forgotten` instead of overriding snapshot safety checks.

## 3. Upgrading {#upgrade-and-pinned-runtimes}

Upgrade the CLI with `brew upgrade fmind/tap/bf` (or install the latest package/archive from [GitHub Releases](https://github.com/fmind/brain-framework/releases)).

Before crossing a major version, back up your brain, stop any running `bf watch` daemon, and check `Breaking changes` on GitHub Releases. For `v40 -> v41`, stop any running v40 supervisor before starting v41 on `.bf/locks/watch.lock`, bump `bf.yaml` to `version: 24`, remove retired keys (`gate`, `gate_timeout`, `allow_intents`, `watch.network_probe`) and workflows relying on removed primitives (`timers`, `intents`, `state kv`, `BF_EVENT`, `BF_BRAIN_NAME`, `--format`, `--input`, `--all-kinds`, `auto`, `live`, `urn:` alias doubling, URL-alias lookup, and dropped OKF provenance fields `generated`, `verified`, `sources`, `license`, `resource`, `trust`, though `record.schema.json` keeps `additionalProperties: true`), ensure no source name appears in both `sources:` and `loops.<name>.ingest:`, ensure scripts omitting `run:` are `+x` with a `#!` shebang, copy (do not move) any `.bf/state/<loop>.json` to `.bf/state/loops/<loop>.json` for clean rollback, then run `bf state prune --dry-run`, `bf build`, and `bf check`. Note that `v41.2.0` removed the temporary legacy v40 startup guard for `.bf/watch.lock` and `.bf/state/<loop>.json`.

## 4. Maintenance runbook

**Reset loop errors, dead letters, or a stuck cursor**

1. Check `bf status` and `bf logs <loop> --errors`, and back up `.bf/state/loops/<loop>.json` if you want a rollback copy.
2. Clear only error/backoff/dead-letter flags while preserving cursors and watermarks with `bf state reset <loop> --errors`.
3. For a full reset (clearing schedule anchors, run history, watermarks, and pause, and anchoring `event_seq` at the latest event), run `bf state reset <loop>`. Verify with `bf status`.

**Prune removed loop and lock artifacts**

1. Preview with `bf state prune --dry-run` and back up any `.bf/state/loops/<loop>.json`, `.bf/state/<loop>/`, or `logs/<loop>.jsonl` files you want to keep.
2. Run `bf state prune`. Active locked loops and sources are skipped. Verify `orphans` clears in `bf status`.

**Rebuild a corrupt or stale search cache**

1. Confirm `index: stale` in `bf status`, and stop `bf watch` if running.
2. Remove only `.bf/cache/` (`rm -rf .bf/cache`, never `.bf/state/`). Concurrent reads fall back to streaming JSONL scans until `bf build` finishes.
3. Run `bf build` and confirm the index warning clears in `bf status`.

See [Security](security.md) for secret isolation, filesystem confinement, and resource limits, and [Reference](reference.md#cli-commands) for every command and exit code.
