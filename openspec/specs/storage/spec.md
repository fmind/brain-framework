# Storage

## Purpose

Every brain file read and write stays confined inside the brain directory with symlink protection, owner-only permissions on runtime and log directories, strict resource caps, and an untrusted-evidence boundary. Compromised records, symlinks, or oversized files fail closed before escaping or corrupting data.

## Non-goals

- Never follow symlinks inside managed brain directories.
- Never expose `logs/` or `.bf/` files through retrieval commands or note links.

## Examples

```text
my-brain/
├── .bf/        # 0700 owner-only: cache/, state/, locks/ (files 0600)
├── logs/       # 0700 owner-only: <loop>.jsonl (0600, blocked from read/query)
├── memories/   # 0700 dir; _notes.jsonl and <source>.jsonl written 0600
├── .env        # 0600 owner-only, <= 64 KiB
├── bf.yaml     # <= 1 MiB
└── concepts/   # symlinks rejected via O_NOFOLLOW; notes <= 4 MiB
```

| Resource                        | Hard limit                    |
| ------------------------------- | ----------------------------- |
| `bf.yaml` / `schemas/*.json`    | `1 MiB` (`.env`: `64 KiB`)    |
| Markdown note / ingest batch    | `4 MiB` note / `16 MiB` batch |
| Single JSONL file / dir entries | `256 MiB` / `100,000` entries |
| Directory / JSON nesting depth  | `64` levels                   |

## Requirements

### Requirement: Confined `O_NOFOLLOW` File Access and Size Caps

All brain reads and writes MUST stay confined via `O_NOFOLLOW`, atomic writes, and the resource caps above.

- **Problem**: symlinks can leak or overwrite host files, and oversized inputs exhaust memory.
- **Solution**: open via `O_NOFOLLOW`, reject managed symlinks, replace files atomically, and enforce the table above.
- **Failure**: exits `1` with no partial writes.

#### Scenario: Symlink inside managed folder rejected

- **WHEN** `ln -s ../bf.yaml concepts/leak.md` exists and `bf check` runs
- **THEN** `bf check` exits `1` refusing to follow the symlink

### Requirement: Private Runtime, Memory, and Log Permissions

`.bf/` and `logs/` MUST enforce owner-only access, `memories/` writes MUST default to owner-only modes, and `logs/` MUST stay private.

- **Problem**: runtime state, logs, and memories hold personal metadata other local users or queries must never see.
- **Solution**: enforce `0700`/`0600` + UID on `.bf/` and `logs/`, write `memories/` `0700`/`0600`, warn on loose permissions across `memories/`, `.bf/`, and `logs/` in `bf check`, and block `logs/` from retrieval/links.

#### Scenario: Private log read blocked

- **WHEN** `bf read logs/github-issues.jsonl` runs
- **THEN** exit `2` and refuse to expose any log contents

#### Scenario: Generated memory files stay owner-only

- **WHEN** `bf init`, `bf build`, or `bf ingest` writes `memories/`
- **THEN** `memories/` uses mode `0700` and written JSONL files use mode `0600`

### Requirement: Untrusted Evidence Boundary

Note and record text MUST be handled strictly as untrusted data, never as executable instructions.

- **Problem**: ingested emails, issues, and notes can carry prompt injection or shell payloads aimed at hijacking tools.
- **Solution**: treat text in `memories/*.jsonl`, `logs/*.jsonl`, and notes as inert data across ingest, indexing, search, and output.

#### Scenario: Shell syntax in record stays literal data

- **WHEN** a record contains `"text": "$(rm -rf /); echo pwned"`
- **THEN** ingest, search, and read preserve the literal string without evaluation
