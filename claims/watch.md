# Watch & Events

Event bus emission, dedupe, default hiding of notes.built, and clean SIGTERM shutdown of headless bf watch.

| Total | Implemented | Todo | Skipped | Broken |
| ----: | ----------: | ---: | ------: | -----: |
|     1 |           1 |    0 |       0 |      0 |

## Overview

| Status        | ID                                                                                                                                      | Title                                                                                        | Source                                          |
| ------------- | --------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------- | ----------------------------------------------- |
| [implemented] | [WATCH-EVENTS-SIGTERM](#watch-events-sigterm-bf-emit-deduplicates-events-hides-notesbuilt-by-default-and-bf-watch-exits-143-on-sigterm) | bf emit deduplicates events, hides notes.built by default, and bf watch exits 143 on SIGTERM | [`claim_watch_test.go`](../claim_watch_test.go) |

## WATCH-EVENTS-SIGTERM: bf emit deduplicates events, hides notes.built by default, and bf watch exits 143 on SIGTERM

bf emit persists monotonic deduplicated events, bf events hides notes.built unless requested, and headless bf watch emits JSONL telemetry and exits cleanly on SIGTERM.

Steps:

- [x] Emit duplicate event and confirm dedupe plus internal event hiding
- [x] Start headless bf watch --jsonl and stop via SIGTERM

Status: [implemented] | Source: [`claim_watch_test.go`](../claim_watch_test.go) | Tags: `events` `watch`
