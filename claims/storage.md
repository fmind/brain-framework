# Storage & Trust Boundaries

Confinement via os.Root, symlink rejection, private 0700/0600 permissions, and read-only SQLite sidecar/WAL safety.

| Total | Implemented | Todo | Skipped | Broken |
| ----: | ----------: | ---: | ------: | -----: |
|     2 |           2 |    0 |       0 |      0 |

## Overview

| Status        | ID                                                                                                     | Title                                                            | Source                                              |
| ------------- | ------------------------------------------------------------------------------------------------------ | ---------------------------------------------------------------- | --------------------------------------------------- |
| [implemented] | [STOR-CONFINEMENT](#stor-confinement-symlinks-inside-note-folders-and-sqlite-wal-sidecars-fail-closed) | Symlinks inside note folders and SQLite WAL sidecars fail closed | [`claim_storage_test.go`](../claim_storage_test.go) |
| [implemented] | [STOR-V41-REGRESSIONS](#stor-v41-regressions-view-export-scrubbing-table-search-citations-and-logs--n) | View export scrubbing, table search, citations, and logs -n      | [`claim_storage_test.go`](../claim_storage_test.go) |

## STOR-CONFINEMENT: Symlinks inside note folders and SQLite WAL sidecars fail closed

bf refuses symlinks inside managed note folders during build/check and falls back safely off SQLite when a -wal sidecar appears.

Steps:

- [x] Inject -wal sidecar and confirm query falls back to scan with warning
- [x] Plant symlink inside concepts/ and verify bf build fails closed

Status: [implemented] | Source: [`claim_storage_test.go`](../claim_storage_test.go) | Tags: `security` `storage`

## STOR-V41-REGRESSIONS: View export scrubbing, table search, citations, and logs -n

Exporting a view scrubs private sections below ../ links, table cells stay searchable, underscore citations parse cleanly, concepts/index.md compiles, and logs -n respects its bound.

Steps:

- [x] Verify concepts/index.md compiled and table cells stay separated in FTS5
- [x] Verify bf export drops private section below ../ link
- [x] Verify bf logs -n 2 returns at most 2 entries

Status: [implemented] | Source: [`claim_storage_test.go`](../claim_storage_test.go) | Tags: `regression` `security` `storage`
