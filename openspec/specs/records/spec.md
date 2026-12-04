# Records

## Purpose

External facts, messages, issues, and telemetry land as plain flat JSONL files under `memories/<source>.jsonl` so any UNIX tool (`rg`, `jq`, DuckDB) can inspect them directly. Atomic rewrites, `.forgotten` suppression, incomplete watermark holds, and snapshot removal guards prevent broken sensors from wiping history.

## Non-goals

- No binary database format as the primary record store.
- Never silently wipe an existing memory source when a snapshot collector fails or returns partial data.

## Examples

```bash
# Upsert a record into memories/workspace.jsonl
printf '%s\n' '{"id":"brief","title":"Website brief","type":"doc","text":"Start with one product page.","created":"2026-09-20T09:00:00Z"}' \
  | bf ingest workspace
# {"ok":true,"source":"workspace","mode":"upsert","added":1,"updated":0,"records":1,...}

# Query canonical JSONL directly with UNIX tools
jq -c '{ref, title, type}' memories/workspace.jsonl
# {"ref":"workspace:brief","title":"Website brief","type":"doc"}
```

| Bound                            | Scope                            | Enforcement                                                   |
| -------------------------------- | -------------------------------- | ------------------------------------------------------------- |
| `> 20,000` records or `> 64 MiB` | Single `memories/<source>.jsonl` | Soft warning in `bf check` and `bf status`                    |
| `1,000,000` records              | Total scanned across `memories/` | Hard scan cap in `check`, `status`, `query`, `review`, `read` |

Hard ingest batch and JSONL byte caps live in [storage/spec.md](../storage/spec.md).

## Requirements

### Requirement: Atomic Canonical Flat JSONL Storage

`bf ingest` MUST validate records and rewrite `memories/<source>.jsonl` atomically as private files within scale bounds.

- **Problem**: partial writes corrupt JSONL, empty files break DuckDB globs, and broad modes leak data.
- **Solution**: write `0600` files in `0700` `memories/` atomically, delete empty sources, enforce the caps above and in [storage](../storage/spec.md).

#### Scenario: Empty allowed snapshot removes file

- **WHEN** `printf '[]\n' | bf ingest workspace --mode snapshot --allow-removal` runs
- **THEN** exit `0` and `memories/workspace.jsonl` is deleted instead of zero-byte

### Requirement: Forgotten Suppression and Incomplete Holds

`bf ingest` MUST honor `.forgotten` exclusions and hold watermarks on incomplete batches.

- **Problem**: deleted records reappear on reruns, and advancing cursors on partial failures silently skips missing windows.
- **Solution**: drop IDs listed in `memories/<source>.forgotten`, accept `incomplete` (`bool` or `{"missed": N}`) in batch envelopes or trailing JSONL control lines, preserve `incomplete_missed` when `> 0`, and hold watermarks as `degraded`.

#### Scenario: Forgotten record stays suppressed

- **WHEN** `42` (or `github-issues:42`) is in `memories/github-issues.forgotten` and record `42` is re-emitted
- **THEN** `github-issues:42` stays absent from `memories/github-issues.jsonl`

### Requirement: Snapshot Removal Safety Guard

Snapshot ingests MUST fail closed before wiping or halving a source without opt-in.

- **Problem**: an auth glitch or empty `--mode snapshot` output can wipe a source.
- **Solution**: block snapshots that empty a source or drop over half without `--allow-removal`.
- **Limits**: `> 50%` drop on `>= 10` records, or drop to `0`.
- **Failure**: exits `1`, preserving `memories/<source>.jsonl`.

#### Scenario: Large snapshot drop blocked

- **WHEN** a 20-record source receives a 5-record snapshot without `--allow-removal`
- **THEN** exit `1` and all 20 existing records remain intact
