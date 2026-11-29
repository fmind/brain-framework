# Schemas

## Purpose

Two package-owned Draft 2020-12 JSON Schemas (`bf` and `record`) validate every brain config, compiled note, and ingested memory out of the box. Users can layer optional per-source domain schemas under `schemas/` whenever domain fields matter, without boilerplate stubs or breaking minor upgrades.

## Non-goals

- Never allow a user file to replace or weaken the core `record` schema.
- Never ship a compatibility layer across major format versions.

## Examples

```bash
# Inspect bundled Draft 2020-12 schemas anytime (no brain required)
bf schema bf
bf schema record

# Layer schemas/usages.json onto memories/claude.jsonl
bf ingest claude --schema usages < sessions.jsonl
```

```jsonc
// Optional schemas/projects.json layered on top of core record validation
{
  "type": "object",
  "properties": { "status": { "enum": ["active", "paused", "done", "archived"] } },
  "required": ["status"]
}
```

## Requirements

### Requirement: Unconditional Core Validation

Every brain config, compiled note, and ingested memory MUST validate against the bundled `bf` or `record` schema.

- **Problem**: unvalidated records break search, review, and DuckDB queries.
- **Solution**: validate `bf.yaml` against [bf.schema.json](../../../docs/bf.schema.json) and records against [record.schema.json](../../../docs/record.schema.json) plus strict date/URL checks.

#### Scenario: Malformed record rejected without domain schema

- **WHEN** `printf '{"title":"no id"}\n' | bf ingest scratch` runs with no `schemas/scratch.json`
- **THEN** exit `1` and write nothing to `memories/scratch.jsonl`

### Requirement: Optional Domain Schema Layering

Users MUST be able to tighten per-source validation without overriding the bundled core `record` schema.

- **Problem**: mandatory schemas add boilerplate, while overriding `record` weakens core invariants.
- **Solution**: reject `schemas/record.json`, layer optional `schemas/<source>.json` (or `--schema`) over core validation, and enforce [storage](../storage/spec.md) size caps.

#### Scenario: Reserved `schemas/record.json` rejected

- **WHEN** a brain contains `schemas/record.json` and `bf check` runs
- **THEN** exit `1` refusing to override the bundled core schema

### Requirement: Writer-Side Minor Compatibility

Minor and patch releases MUST keep existing valid brains valid; breaking contract changes MUST wait for a major release.

- **Problem**: breaking config or record formats on minor upgrades forces unexpected migration churn on daily users.
- **Solution**: check writer-side schema compatibility against the major snapshot each release; ship breaking changes only in majors.

#### Scenario: Minor schema keeps prior documents valid

- **WHEN** contract checks compare generated `docs/*.schema.json` against the major snapshot
- **THEN** every document valid under the current major release remains valid
