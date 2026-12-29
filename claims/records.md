# Records & Ingest

Upsert/snapshot ingestion, removal guards, forgotten tombstones, and duplicate rejection.

| Total | Implemented | Todo | Skipped | Broken |
| ----: | ----------: | ---: | ------: | -----: |
|     1 |           1 |    0 |       0 |      0 |

## Overview

| Status        | ID                                                                                            | Title                                                               | Source                                              |
| ------------- | --------------------------------------------------------------------------------------------- | ------------------------------------------------------------------- | --------------------------------------------------- |
| [implemented] | [REC-INGEST](#rec-ingest-bf-ingest-enforces-snapshot-removal-guards-and-forgotten-tombstones) | bf ingest enforces snapshot removal guards and forgotten tombstones | [`claim_records_test.go`](../claim_records_test.go) |

## REC-INGEST: bf ingest enforces snapshot removal guards and forgotten tombstones

Upsert adds/updates idempotently, snapshot refuses large removals without --allow-removal, and .forgotten tombstones block re-ingestion.

Steps:

- [x] Initial upsert inserts 12 records
- [x] Snapshot removing \>50% refuses without --allow-removal
- [x] Pure-append fast path does not bypass .forgotten tombstones

Status: [implemented] | Source: [`claim_records_test.go`](../claim_records_test.go) | Tags: `records`
