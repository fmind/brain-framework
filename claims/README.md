# Claims

Agreed defaults, non-goals, and operational budgets for Brain Framework (`bf` v0.45) that sit alongside the executable specs in README.md.

See [CONTEXT.md](CONTEXT.md) for background context and agreed assumptions.

| Total | Implemented | Todo | Skipped | Broken |
| ----: | ----------: | ---: | ------: | -----: |
|    16 |          16 |    0 |       0 |      0 |

## Modules

| Module                                   | Summary                                                                                                                                      | Total | Implemented | Todo | Skipped | Broken |
| ---------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------- | ----: | ----------: | ---: | ------: | -----: |
| [CLI](cli.md)                            | Plain text default output, global --json structured envelopes, command-scoped --jsonl and --raw, flag interleaving, color precedence, she... |     3 |           3 |    0 |       0 |      0 |
| [Configuration](config.md)               | Strict YAML 1.2 bf.yaml 0.45 validation, view discovery locks, group inheritance, and removed fields.                                        |     3 |           3 |    0 |       0 |      0 |
| [Loops & State](loops.md)                | Nested .bf/state/loops/&lt;name>.json state, isolated execution, exit 10/75 handling, pause/resume/reset/prune, and log filtering.           |     1 |           1 |    0 |       0 |      0 |
| [Notes Compilation](notes.md)            | Incremental Markdown compilation into memories/_notes.jsonl, reserved frontmatter guards, anchors, and schema checks.                        |     2 |           2 |    0 |       0 |      0 |
| [Records & Ingest](records.md)           | Upsert/snapshot ingestion, removal guards, forgotten tombstones, and duplicate rejection.                                                    |     1 |           1 |    0 |       0 |      0 |
| [Links & References](refs.md)            | Bidirectional link queries (--links-to and --links-from), anchor validation, and link-ID readouts.                                           |     1 |           1 |    0 |       0 |      0 |
| [Retrieval & Views](retrieval.md)        | FTS5 BM25 search with diacritic folding and section anchors, strict --budget batch read, live view isolation, and scrubbed view export.      |     1 |           1 |    0 |       0 |      0 |
| [Review & Staleness](review.md)          | Note staleness detection, due task reporting, and terminal status exclusion.                                                                 |     1 |           1 |    0 |       0 |      0 |
| [Storage & Trust Boundaries](storage.md) | Confinement via os.Root, symlink rejection, private 0700/0600 permissions, and read-only SQLite sidecar/WAL safety.                          |     2 |           2 |    0 |       0 |      0 |
| [Watch & Events](watch.md)               | Event bus emission, dedupe, default hiding of notes.built, and clean SIGTERM shutdown of headless bf watch.                                  |     1 |           1 |    0 |       0 |      0 |

## Tags

| Tag          | Total | Implemented | Todo | Skipped | Broken |
| ------------ | ----: | ----------: | ---: | ------: | -----: |
| `cli`        |     3 |           3 |    0 |       0 |      0 |
| `config`     |     3 |           3 |    0 |       0 |      0 |
| `contract`   |     1 |           1 |    0 |       0 |      0 |
| `events`     |     1 |           1 |    0 |       0 |      0 |
| `examples`   |     1 |           1 |    0 |       0 |      0 |
| `health`     |     1 |           1 |    0 |       0 |      0 |
| `loops`      |     2 |           2 |    0 |       0 |      0 |
| `notes`      |     1 |           1 |    0 |       0 |      0 |
| `records`    |     1 |           1 |    0 |       0 |      0 |
| `refs`       |     1 |           1 |    0 |       0 |      0 |
| `regression` |     1 |           1 |    0 |       0 |      0 |
| `retrieval`  |     3 |           3 |    0 |       0 |      0 |
| `review`     |     1 |           1 |    0 |       0 |      0 |
| `security`   |     6 |           6 |    0 |       0 |      0 |
| `storage`    |     2 |           2 |    0 |       0 |      0 |
| `watch`      |     1 |           1 |    0 |       0 |      0 |
