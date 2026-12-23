---
icon: lucide/activity
description: Supervise loops 24/7 with bf watch, pause or inspect live runs, forget records cleanly, upgrade versions, and recover stuck state or stale caches.
---

# Operations

Once your [loops](loops.md) work with `bf run`, hand them to `bf watch` for continuous 24/7 supervision. You can control live loops, inspect checkpoints, upgrade versions, and recover from failures without editing `bf.yaml` or disturbing unrelated state.

## 1. Supervise continuously (`bf watch`)

`bf watch` supervises note rebuilds, schedules, events, and always-on daemons in one process:

```bash
# Live dashboard on a TTY (switches to structured JSONL under systemd or launchd)
bf watch

# Attach a read-only live view from another terminal at any time
bf status --watch
```

On an interactive terminal, `bf watch` opens a lightweight, read-only cockpit (`Loops`, `Events`, `Logs`, `Health`) styled with your native terminal ANSI palette (`--theme auto|light|dark`, detecting terminal background via OSC 11 and `COLORFGBG`) and adaptive refresh (`0.5s` when running or changing, `1.5s` under attention, `3.0s` when idle). Press `/` to search, `f`/`g`/`m` to filter, `s`/`o` to sort, `Enter` to zoom the full detail pane, `d` to toggle the detail pane, `[`/`]` to scroll details, `h`/`l` to pan columns, `t` to toggle light/dark, `p` to pause refresh, `1`-`4` to switch tabs, and `q` to stop.

For 24/7 operation, run `bf watch --brain /path/to/brain` under `systemd --user` or `launchd`. After sleep or offline drops, `bf watch` recovers via wake-jump detection (`>= 30s`), success-triggered recovery sweeps (`300s` cooldown), or `SIGUSR1` (POSIX); use `bf run --failed` to retry on demand.

## 2. Control live loops and forgotten records

Operate live loops without editing `bf.yaml`:

```bash
bf pause github-issues --for 2h             # Mute a flaky loop temporarily
bf resume github-issues                     # Resume early
bf state show github-issues --format text   # Inspect a loop's checkpoint safely mid-run
bf logs github-issues --errors --since 24h -f text # Inspect recent redacted loop error logs (ignores exit 10/75)
bf state kv set --loop github-issues tok val --ttl 1h # Private 0600 per-loop KV state with optional TTL
bf state kv get --loop github-issues cursor    # Read private 0600 per-loop KV state (or use BF_LOOP)
bf timers list -f text                      # Inspect pending one-shot timers scheduled via bf emit --at/--in
bf intent list -f text                      # Review pending SHA-256-sealed action intents
bf state reset github-issues --errors       # Clear error/backoff/degraded/dead-letter state without wiping cursors
```

If an ingested record should stay removed on future syncs, list its ID (one per line, bare `<id>` or `<source>:<id>`) in `memories/<source>.forgotten` instead of overriding snapshot safety checks.

## 3. Upgrading {#upgrade-and-pinned-runtimes}

Upgrade the CLI with `uv tool upgrade brain-framework`.

Before crossing a major version, back up your brain and check `Breaking changes` on [GitHub Releases](https://github.com/fmind/brain-framework/releases). Preview state cleanup with `bf state prune --dry-run`, then run `bf state prune && bf build && bf check`.

## 4. Maintenance runbook

**Reset loop errors, dead letters, or a stuck cursor**

1. Check `bf status --format text` and `bf logs <loop> --errors --format text`, and back up `.bf/state/<loop>.json` if you want a rollback copy.
2. To clear only `error`, `status`, `first_failed_at`, backoff counters, `dead_lettered`, `last_dead_letter_seq`, `pending_events_missed`, and degraded `incomplete` flags while preserving `event_seq`, `schedule_last`, `last_success`, `runs`/`failures`, and `paused`, run `bf state reset <loop> --errors --dry-run` then `bf state reset <loop> --errors`.
3. For a full reset (clearing schedule anchors so the next run re-backfills `window.backfill`, wiping run history and watermarks, clearing `paused`, and anchoring `event_seq` at the latest event), preview with `bf state reset <loop> --dry-run` then run `bf state reset <loop>`. Verify with `bf status --format text`.

**Prune removed loop and lock artifacts**

1. Preview with `bf state prune --dry-run` and copy any `.bf/state/<loop>.json`, `.bf/state/<loop>/`, or `logs/<loop>.jsonl` files you want to keep.
2. Run `bf state prune`.
3. Blast radius: deletes orphaned state files, state dirs, unlocked `loop-*.lock`/`log-*.lock`/`source-*.lock`/`view-*.lock` files, and logs for removed loops (active locked loops/sources are skipped). Verify `orphans` clears in `bf status --format text`.

**Rebuild a corrupt or stale search cache**

1. Confirm `index: stale` in `bf status --format text`, and stop `bf watch` if running so no writer races the rebuild.
2. Remove only `.bf/cache/` (`rm -rf .bf/cache`, never `.bf/state/`). Blast radius: `.bf/cache/` is strictly disposable and rebuilt from `memories/*.jsonl`; concurrent reads fall back to JSONL scans until `bf build` finishes.
3. Run `bf build` and confirm `index: stale` disappears in `bf status --format text`.

See [Security](security.md) for secret isolation, filesystem confinement, and resource limits, and [Reference](reference.md#cli-commands) for every command and exit code.
