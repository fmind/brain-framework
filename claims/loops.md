# Loops & State

Nested .bf/state/loops/&lt;name>.json state, isolated execution, exit 10/75 handling, pause/resume/reset/prune, and log filtering.

| Total | Implemented | Todo | Skipped | Broken |
| ----: | ----------: | ---: | ------: | -----: |
|     1 |           1 |    0 |       0 |      0 |

## Overview

| Status        | ID                                                                                                                               | Title                                                                                             | Source                                          |
| ------------- | -------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------- | ----------------------------------------------- |
| [implemented] | [LOOP-LIFECYCLE](#loop-lifecycle-bf-run-persists-nested-loop-state-redacts-secrets-and-excludes-exit-1075-from-bf-logs---errors) | bf run persists nested loop state, redacts secrets, and excludes exit 10/75 from bf logs --errors | [`claim_loops_test.go`](../claim_loops_test.go) |

## LOOP-LIFECYCLE: bf run persists nested loop state, redacts secrets, and excludes exit 10/75 from bf logs --errors

Loops run with per-loop locks and nested state files under .bf/state/loops/&lt;name>.json, redact stderr secrets, and keep skipped/deferred exits out of --errors.

Steps:

- [x] Run job, skipper (exit 10), and deferrer (exit 75)
- [x] Verify pause, resume, state show, state reset, and state prune
- [x] Verify bf run --due dispatches matching event-triggered loops
- [x] Verify bf track seen, decide, and cooldown subcommands

Status: [implemented] | Source: [`claim_loops_test.go`](../claim_loops_test.go) | Tags: `loops` `security`
