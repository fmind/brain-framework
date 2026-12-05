# Watch

## Purpose

`bf watch` is the single local supervisor for daemons, delayed timers, note rebuilds, and scheduled or event-driven loops. It renders a failure-first live table in terminals and structured JSONL streams under `systemd` or `launchd`.

## Non-goals

- No native filesystem watcher wheels (`watchfiles`) or raw-TTY `termios` keybinding loops.
- Never allow two `bf watch` supervisors to run concurrently on the same brain.

## Examples

```bash
# Interactive terminal: failure-first live table
bf watch

# Headless service or piped output: structured JSONL
bf watch | jq -c '{message, loop, ok}'

# Pause/resume live without editing bf.yaml, or attach read-only view
bf pause github-issues --for 1h
bf resume github-issues
bf status --watch
```

| `--format`                | Behavior                                                                         |
| ------------------------- | -------------------------------------------------------------------------------- |
| `auto` (default)          | Failure-first live ANSI table on non-dumb TTY; `jsonl` when piped or `TERM=dumb` |
| `live` / `text` / `jsonl` | Explicit live table, scrolling event lines, or structured JSONL                  |

## Requirements

### Requirement: Single-Supervisor Stdlib Polling

Only one `bf watch` process MUST supervise a brain at a time using stdlib polling.

- **Problem**: duplicate supervisors race on timers, native watchers add bloat, and runaway loops peg CPU.
- **Solution**: hold `.bf/watch.lock`, poll allowlisted files via `O_NOFOLLOW`, promote timers, and prioritize events over schedules.
- **Limits**: `2s` poll interval; `10` event dispatches/min per loop.

#### Scenario: Duplicate supervisor rejected

- **WHEN** a second `bf watch` starts while `.bf/watch.lock` is held
- **THEN** the second process exits `1` without disrupting the active supervisor

### Requirement: Live Pause, Reload, and Daemon Lifecycle

`bf watch` MUST support live pause/resume, config hot-reload, daemon backoff, recovery sweeps, and `SIGTERM` drain.

- **Problem**: editing `bf.yaml` pollutes Git, crash loops thrash CPU, abrupt kills orphan daemons.
- **Solution**: honor `pause`/`resume`, hot-reload config/scripts, back off daemons, sweep failed loops on wake, loop recovery (`watch.recover`), or `SIGUSR1`, and drain on `SIGTERM` (`143`).
- **Limits**: backoff `1s..300s` (`30s` healthy reset); sweep cooldown `300s`.

#### Scenario: Suspend/wake wakes daemon backoff and retries failed scheduled loops

- **WHEN** a suspend/wake clock jump (`>= 30s`) occurs while daemons are in backoff and scheduled loops are failed
- **THEN** `bf watch` wakes daemon retry backoffs immediately, retries failed scheduled loops with `trigger="schedule"`, and preserves `wake_retry` across tick errors

#### Scenario: Recovered cycle loop sweeps remaining failed scheduled loops

- **WHEN** a previously failing cycle loop (`consecutive_failures >= 1`) succeeds (`status="ok"`) while other enabled unpaused scheduled loops remain failed
- **THEN** `bf watch` emits `watch.recover` (`reason="loop_recovered"`), wakes daemon backoffs, and queues remaining failed scheduled loops at most once per `300s` cooldown while healthy runs never trigger sweeps

#### Scenario: SIGUSR1 triggers immediate deadlock-free recovery

- **WHEN** `SIGUSR1` arrives on a POSIX host while `bf watch` supervises daemons and failed scheduled loops
- **THEN** the signal handler only flips an async-signal-safe boolean flag, and the supervisor clears busy cooldowns, wakes sleeping daemon backoffs, emits `watch.recover` (`reason="signal"`), and retries failed scheduled loops without exiting or deadlocking

#### Scenario: Clean shutdown on `SIGTERM`

- **WHEN** `SIGTERM` arrives while `bf watch` supervises a daemon loop
- **THEN** the daemon process group terminates cleanly and `bf watch` exits `143`

#### Scenario: Config edit reconciles daemon live

- **WHEN** a daemon's config or script changes while `bf watch` is running
- **THEN** `bf watch` restarts that daemon's process group cleanly without exiting

### Requirement: Adaptive Output Modes

`bf watch` MUST adapt output cleanly between interactive terminals and headless services without raw-TTY input loops.

- **Problem**: ANSI escape codes break `systemd`/`launchd` logs, while raw-TTY `termios` loops trap terminals on crashes.
- **Solution**: honor the `--format` table above with zero `termios` raw-TTY loops.

#### Scenario: Piped watch emits JSONL only

- **WHEN** `bf watch | head -n 1` runs with non-TTY `stdout` under `--format auto`
- **THEN** `stdout` emits a valid JSON line with no ANSI escape codes
