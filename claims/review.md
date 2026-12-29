# Review & Staleness

Note staleness detection, due task reporting, and terminal status exclusion.

| Total | Implemented | Todo | Skipped | Broken |
| ----: | ----------: | ---: | ------: | -----: |
|     1 |           1 |    0 |       0 |      0 |

## Overview

| Status        | ID                                                                                                                     | Title                                                                                  | Source                                            |
| ------------- | ---------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------- | ------------------------------------------------- |
| [implemented] | [REV-STALE-DUE](#rev-stale-due-bf-review-flags-past-stale_after-notes-and-overdue-tasks-while-ignoring-terminal-notes) | bf review flags past stale_after notes and overdue tasks while ignoring terminal notes | [`claim_review_test.go`](../claim_review_test.go) |

## REV-STALE-DUE: bf review flags past stale_after notes and overdue tasks while ignoring terminal notes

Active notes past stale_after appear in stale; open tasks carrying {: due=YYYY-MM-DD} appear in --due output; done/archived notes are excluded.

Status: [implemented] | Source: [`claim_review_test.go`](../claim_review_test.go) | Tags: `review`
