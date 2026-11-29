# Notes

## Purpose

Humans and agents author durable knowledge as plain CommonMark Markdown files with YAML 1.2 frontmatter across three clear folders (`concepts/`, `projects/`, `actions/`). `bf build` compiles them incrementally into canonical `memories/_notes.jsonl` so authored prose and external memories share one uniform record model.

## Non-goals

- No proprietary Markdown extensions beyond standard `attr_list` and checklist tasks.
- Never silently mutate or delete user-authored Markdown files during build.

## Examples

```markdown
---
type: project
status: active
created: 2026-11-15
updated: 2026-11-15
tags: [launch]
description: Launch a single-page product site.
---

# New website

## Decision {#decision owner=product}

Ship one product page first. See [Workspace brief](workspace:brief){rel=cites}.

- [ ] Draft hero copy.
```

```bash
bf build
# {"ok":true,"notes":2,"written":1,"reused":1,...}
```

## Requirements

### Requirement: Flat Notes and `index.md` Bundles

Authored notes MUST live in configured `notes:` folders as flat `.md` files or `<slug>/index.md` bundles.

- **Problem**: projects and actions need sibling attachments without confusing the compiler or cluttering note slugs.
- **Solution**: compile `<slug>.md` and `<slug>/index.md` inside `notes:` folders, ignore bundle siblings, and reserve `clients/` and `prompts/`.

#### Scenario: Bundle ignores sibling attachments

- **WHEN** `actions/audit/index.md` sits beside `actions/audit/inputs/raw.csv`
- **THEN** `bf build` compiles `index.md` and leaves `inputs/raw.csv` untouched

### Requirement: Safe Frontmatter and Reserved Computed Keys

Note frontmatter MUST parse as safe YAML 1.2 and reject reserved computed keys.

- **Problem**: overwriting computed fields like `sha256` or `kind` spoofs provenance and breaks integrity.
- **Solution**: parse YAML 1.2 without anchors/aliases, keep custom keys, and reject computed keys (`id`, `ref`, `source`, `kind`, `text`, `headings`, `tasks`, `sha256`, `ingested_at`).

#### Scenario: Reserved key in frontmatter rejected

- **WHEN** a note frontmatter sets `kind: note` or `sha256: abc`
- **THEN** `bf build` and `bf check` exit `1`

### Requirement: Incremental Build With Failure Preservation

`bf build` MUST compile notes incrementally and preserve prior compiled entries for failing notes.

- **Problem**: full rebuilds slow large brains, and one broken edit must never erase search entries.
- **Solution**: reuse unchanged records, extract headings/tasks, and write valid updates atomically.
- **Failure**: exits `1`, keeps prior entries in `memories/_notes.jsonl`, flags folders unbuilt.

#### Scenario: Broken note preserves its prior compiled entry

- **WHEN** one edited note has invalid YAML frontmatter during `bf build`
- **THEN** `bf build` exits `1`, keeps its prior entry in `memories/_notes.jsonl`, and flags the folder unbuilt
