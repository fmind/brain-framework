# Context & Operational Budgets

Agreed defaults, non-goals, and operational budgets for Brain Framework (`bf` v42) that sit alongside the executable specs in [README.md](README.md).

## Operational Budgets & Defaults

| Setting                     | Value                                                                                                             | Where verified                                     |
| --------------------------- | ----------------------------------------------------------------------------------------------------------------- | -------------------------------------------------- |
| Runtime platform            | Linux and macOS (POSIX confinement, `CGO_ENABLED=0`, Go 1.27+)                                                    | Module metadata (`go.mod`, `.goreleaser.yaml`)     |
| Config format               | `bf.yaml` `version: 25` (strict YAML 1.2, no anchors or aliases)                                                  | Claims (`CFG-*`), `internal/config`                |
| State layout                | `.bf/state/loops/<name>.json`, `.bf/state/events.jsonl`, per-subsystem locks                                      | Claims (`LOOP-*`, `WATCH-*`), `internal/state`     |
| Search cache                | Disposable `.bf/cache/index.sqlite3` v7 (`?mode=ro`, rollback journal only)                                       | Claims (`RET-*`), `internal/index`                 |
| Limits                      | `256 MiB` JSONL, `16 MiB` batch, `4 MiB` note, `1 MiB` YAML/schema                                                | Claims (`REC-*`, `STOR-*`), `internal/model`       |
| CLI output & error contract | Plain text default stdout (`--json` / `--jsonl` opt-in); stderr JSON error envelope on pre-report errors in JSON mode | Claims (`CLI-*`), `internal/cli`                   |
| Exit codes                  | `0` ok, `1` fail, `2` usage, `10` skipped, `75` deferred, `130` SIGINT, `143` SIGTERM                             | Claims (`CLI-*`, `LOOP-*`), `cmd/bf/main_test.go`  |
| Merged coverage floors      | `>= 80%` total, `>= 70%` per production package (`GOCOVERDIR`)                                                    | `mise run coverage` (`internal/covcheck`)          |

## Scope & Non-Goals

- **Plain files, zero lock-in**: Authored Markdown notes and flat JSONL files stay canonical and directly queryable with `rg`, `jq`, and DuckDB.
- **Zero-LLM core**: No built-in inference calls, provider SDKs, MCP/protocol servers, or global user config.
- **Cut speculative v40 primitives**: `timers`, `intents`, `state kv`, and `gate` are intentionally absent from v42.
- **POSIX confinement only**: Native Windows ACL/JobObject execution is out of scope for v42.
