# CLI

## Purpose

Brain Framework gives humans and AI coding harnesses one predictable, offline command-line interface to manage a local brain. Every command either reads safely without touching disk or mutates files explicitly, returning structured JSON for automation or plain text for humans.

## Non-goals

- No built-in LLM calls, provider SDKs, or MCP server.
- No global config file or machine-wide brain registry.
- No external `rg`/`jq` runtime dependency, native filesystem watcher, or raw-TTY interactive TUI.

## Examples

```bash
# Machine-readable JSON envelope on stdout (default)
bf status
# {"ok":true,"inside_brain":true,"counts":{"notes":1,"memories":0,"sources":0,"loops":0},...}

# Human-readable view with explicit brain selection
bf --brain ~/brain status --format text
# Brain: brain  [HEALTHY]
#   notes=1  memories=0  loops=0  events=1
```

| Mode      | Commands                                                                                           |
| --------- | -------------------------------------------------------------------------------------------------- |
| Read-only | `status`, `events`, `state show`, `review`, `read`, `query`, `check`, `schema`                     |
| Write     | `init`, `build`, `ingest`, `run`, `pause`, `resume`, `state reset`, `state prune`, `emit`, `watch` |

| Exit code     | Meaning                                                                                                          |
| ------------- | ---------------------------------------------------------------------------------------------------------------- |
| `0`           | Success (or readable `bf status` without `--check`)                                                              |
| `1`           | Validation, schema, runtime, lock, or `bf status --check` failure                                                |
| `2`           | Invalid flags, unknown/conflicting selectors, disallowed read ref, TTY stdin on pipe, or undeclared `bf://` host |
| `130` / `143` | Interrupted by `SIGINT` (`130`) or `SIGTERM` (`143`)                                                             |

Full flags and command schemas live in [reference.md](../../../docs/reference.md).

## Requirements

### Requirement: Strict Read/Write Command Separation

Read commands and `--dry-run` invocations MUST never create, modify, or delete any file on disk.

- **Problem**: status, search, state inspection, and dry-run previews should never cause surprise writes, locks, or dirty checkouts.
- **Solution**: keep every read-only command in the table above and every `--dry-run` write preview strictly free of disk mutations.

#### Scenario: Read-only query on missing cache

- **WHEN** `.bf/cache/` is absent and `bf query "welcome"` runs
- **THEN** results return via JSONL fallback and `.bf/cache/` stays absent

#### Scenario: Read-only state show on missing state directory

- **WHEN** `.bf/state/` is absent and `bf state show github-issues` runs
- **THEN** exit `0` with `"exists": false` defaults and `.bf/state/` stays absent

#### Scenario: Dry-run write command leaves disk untouched

- **WHEN** `bf build --dry-run` runs on a brain with edited notes
- **THEN** exit `0` with preview counts while `memories/_notes.jsonl` and `.bf/cache/` stay untouched

### Requirement: Predictable Streams and Exit Codes

Default JSON commands MUST emit compact UTF-8 JSON with `"ok"` on `stdout`, sanitized `bf:` lines on `stderr`, and standard exit codes.

- **Problem**: mixing logs with data or inconsistent exit codes breaks pipelines and harnesses.
- **Solution**: emit compact JSON by default (except `watch`, `schema`, `--version`, and text/jsonl/raw modes), single-line `stderr`, and the codes above.

#### Scenario: Unhealthy status check

- **WHEN** `bf status --check --loops` runs with a failing loop
- **THEN** exit `1` and emit `{"ok":false,"attention":[...],"loops":{...,"reasons":["failed"]}}`

#### Scenario: Scoped check skips unrelated checks

- **WHEN** `bf check --only notes` runs on a brain with corrupt `memories/feed.jsonl`
- **THEN** exit `0` with `"scope": "notes"` and `"memories": null` in `counts`

### Requirement: Deterministic Brain Resolution

Brain selection MUST resolve locally with zero global config or registry.

- **Problem**: global config files cause hidden state and accidental reads/writes against the wrong brain across projects.
- **Solution**: resolve strictly in order: `--brain` -> `BF_BRAIN` -> nearest enclosing `bf.yaml` -> `~/brain`.

#### Scenario: Flag beats environment

- **WHEN** `BF_BRAIN=/tmp/a bf --brain /tmp/b status` runs
- **THEN** `/tmp/b` is inspected with no global registry read

### Requirement: Lean Offline Runtime

The package MUST run offline with minimal dependencies and no external binaries.

- **Problem**: heavy dependency trees and external tool requirements break portable installs.
- **Solution**: depend only on Python 3.12+ stdlib plus `jsonschema-rs`, `markdown-it-py`, and `pyyaml`.
- **Limits**: `3` runtime dependencies max; Python `>= 3.12`.

#### Scenario: Isolated offline run

- **WHEN** `bf init`, `bf build`, `bf check`, and `bf query` run offline without `rg`/`jq`
- **THEN** every command exits `0`

### Requirement: Ready-to-Use 3x3 Brain Scaffold

`bf init PATH` MUST scaffold and compile a valid brain without overwriting any non-empty directory.

- **Problem**: manual setup slows onboarding, and re-running init risks clobbering existing files.
- **Solution**: create `bf.yaml` (`version: 20`), 3x3 folders, starter note, schemas, eval smoke test, and initial cache.
- **Failure**: exits `1` untouched if `PATH` is non-empty.

#### Scenario: Fresh brain passes immediately

- **WHEN** `bf init ~/brain && cd ~/brain && bf check && bf status` runs
- **THEN** `bf check` exits `0` and `bf status` shows `notes=1`, `memories=0`

#### Scenario: Non-empty directory protected

- **WHEN** `bf init ~/brain` runs against a non-empty directory
- **THEN** exit `1` and leave every existing file untouched
