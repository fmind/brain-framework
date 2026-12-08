# Config

## Purpose

A single `bf.yaml` file at the brain root declares note folders, sibling brains, search exclusions, external `bf ingest` memory sources, concurrency pools, and automation loops. Strict YAML 1.2 parsing, explicit duration units, and least-privilege `.env` precedence keep configuration readable and safe to track in Git.

## Non-goals

- No YAML anchors, aliases, or macro/templating DSL inside `bf.yaml`.
- No implicit top-level secret fan-out from `.env` to every loop.

## Examples

```yaml
# yaml-language-server: $schema=https://fmind.github.io/brain-framework/bf.schema.json
version: 20
name: my-brain
timezone: UTC
concurrency: { default: 4, agents: 2 }
search: { exclude: [rss-feeds] }
loops:
  github-issues:
    run: [python3, sensors/github-issues.py, owner/repo]
    env_from: [GH_TOKEN]
    ingest: upsert
    window: { backfill: 7d, overlap: 5m }
    when: ["30m", { every: 1d, overlap: 1d }]
```

| Priority    | Environment source                                           |
| ----------- | ------------------------------------------------------------ |
| 1 (lowest)  | Minimal host allowlist (PATH/HOME/SHELL/TZ, TLS/proxy, XDG)  |
| 2           | Top-level `bf.yaml` `env:`                                   |
| 3           | Per-loop `loops.<name>.env:`                                 |
| 4           | Per-loop `env_from:` (host env, overridden by `0600` `.env`) |
| 5 (highest) | Protected `BF_*` runtime variables and `C.UTF-8` locale      |

Full config keys live in [bf.schema.json](../../../docs/bf.schema.json) and [reference.md](../../../docs/reference.md); file size caps live in [storage/spec.md](../storage/spec.md).

## Requirements

### Requirement: Safe YAML 1.2 Parsing

`bf.yaml` MUST parse strictly as YAML 1.2 without anchors or aliases and validate against [bf.schema.json](../../../docs/bf.schema.json).

- **Problem**: YAML 1.1 turns `on`/`off`/`no` into booleans; anchors enable expansion attacks.
- **Solution**: use a safe YAML 1.2 loader that rejects anchors/aliases and enforces [storage](../storage/spec.md) size caps.

#### Scenario: YAML alias rejected

- **WHEN** `bf.yaml` defines `&base` and references `*base`
- **THEN** `bf check` exits `1` with a YAML error

### Requirement: Explicit Environment Precedence

Loop environments MUST merge in the 5-tier order above with owner-only `.env` protection.

- **Problem**: global `.env` loading silently leaks credentials across unrelated loops.
- **Solution**: load `.env` (`0600`, cap in [storage](../storage/spec.md)) only for `env_from:` keys while protecting `BF_*`, `C.UTF-8`, and blocking `UV_*`/`PIP_*` and loader/proxy overrides. Set `env:` keys to `""` to unset inherited host variables.

#### Scenario: Unallowlisted `.env` secret withheld

- **WHEN** `.env` sets `MODE=dev` and `SECRET=xyz` while a loop lists only `env_from: [MODE]`
- **THEN** the loop receives `MODE=dev` and never receives `SECRET`

### Requirement: Explicit Duration Units and 5-Field Cron

Durations MUST carry explicit units and cron schedules MUST use 5-field syntax or `@macro` aliases.

- **Problem**: bare numbers like `timeout: 300` are ambiguous between seconds and milliseconds.
- **Solution**: require units (`s`, `m`, `h`, `d`, `w`, `y`); evaluate 5-field cron and `@macro` in `timezone:`.
- **Limit**: `0`/`0s` allowed only on `overlap:`.

#### Scenario: Bare integer duration rejected

- **WHEN** `bf.yaml` sets `timeout: 300` without a unit
- **THEN** `bf check` exits `1` requiring a unit such as `5m`

### Requirement: Declarative External Sources

`bf.yaml` MUST allow declaring external `bf ingest` sources under `sources:` with optional `schema:` and `search: exclude`.

- **Problem**: gitignored `memories/` and external `--schema` ingests trigger false `unused schema`/`unused source` warnings in `bf check --strict`.
- **Solution**: merge `sources:` into `source_schemas` and `search_exclude`, validate `bf ingest` and `bf check` against `sources.<name>.schema`, and reject schema conflicts or missing schema files.

#### Scenario: Declared external source passes strict check with empty memories

- **WHEN** `bf.yaml` declares `sources: { claude-usage: { schema: usages, search: exclude } }` with `schemas/usages.json` and no `memories/claude-usage.jsonl` yet
- **THEN** `bf check --strict` exits `0` with zero warnings and `bf ingest claude-usage` validates against `schemas/usages.json` automatically
