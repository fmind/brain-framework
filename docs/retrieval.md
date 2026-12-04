---
icon: lucide/search
description: Orient with bf status and bf review, search ranked notes and backlinks with bf query, read exact sections with bf read, and analyze flat JSONL with jq and DuckDB.
---

# Retrieval

Finding the right context should be fast, predictable, and safe. Every retrieval command in Brain Framework is **strictly read-only**: orienting, searching, reading, checking, and reviewing never modify a single file on disk. Any coding agent or shell script can query and read your brain through the `bf` CLI without running an MCP server.

A disposable offline search cache answers queries in milliseconds, while your data stays in canonical flat JSONL files (`memories/_notes.jsonl` and `memories/<source>.jsonl`) that work directly with `rg`, `jq`, and DuckDB at any time.

## 1. Orient first (`bf status` and `bf review`)

Start a human review or an AI coding session by checking health and freshness:

```bash
bf status --format text
bf review --limit 10 --format text
```

- **`bf status`** summarizes note and memory counts, unbuilt notes, orphaned state, and any loops needing attention. Pass `--watch` for a live-refreshing terminal dashboard, `--loops` for per-loop JSON details, or `--check` in scripts to exit `1` when attention items exist.
- **`bf review`** lists stale notes (either newer linked evidence, including linked notes as well as ingested records, or a past `stale_after` window, skipping `rel=related-to` cross-navigation links) alongside open checklist tasks.

## 2. Search and follow backlinks (`bf query`)

`bf query` searches across titles, descriptions, tags, aliases, refs, and body text. Your curated notes automatically rank ahead of raw ingested records so decisions surface first.

```bash
# Ranked full-text search (supports "quoted phrases" and prefix* matching)
bf query "product page" --format text

# Backlinks: every note or record citing a target
bf query --links-to workspace:brief --format text

# Structured filters (use alone or combine with a text query)
bf query --kind note --scope projects --status active
bf query --kind memory --type session --since 2026-09-01 --format jsonl

# Include noisy bulk feeds excluded by default
bf query "security advisory" --all-sources --format text
```

!!! tip "Keep noisy feeds out of routine searches"

    Add high-volume sources (such as RSS feeds or chat logs) to `search.exclude:` in `bf.yaml`. Routine queries stay sharp, and you can still query excluded sources anytime with `--scope <source>` or `--all-sources`.

## 3. Read only what you need (`bf read`)

Instead of loading a long document into your terminal or agent context, inspect its headings first and fetch one exact section, record, or alias:

```bash
# Check a note's heading outline first
bf read projects/launch.md | jq '.record.headings'

# Load one #anchor section
bf read "bf:///projects/launch.md#decision"

# Read raw Markdown with a byte cap
bf read concepts/welcome.md --format raw --max-bytes 2000

# Read an ingested source record or a declared sibling brain
bf read "workspace:brief"
bf read "bf://team-brain/concepts/policy.md#retention"
```

By default `bf read` returns a single JSON envelope (`--format raw` prints plain text directly). See [Authoring and retrieval contracts](reference.md#authoring-rules) for exact envelope fields and `--max-bytes` behavior.

## 4. Analyze flat JSONL with `rg`, `jq`, and DuckDB

Because `memories/*.jsonl` files are standard JSON Lines, you can drop straight into UNIX tools or SQL analytics whenever you need custom reports:

```bash
# Find every note section owned by product
jq 'select(.kind == "note" and any(.headings[]?; .meta.owner == "product"))
    | {ref, title}' memories/_notes.jsonl

# Count records per memory source with DuckDB
duckdb -c "
  SELECT source, count(*)
  FROM read_json_auto('memories/*.jsonl', union_by_name=true)
  GROUP BY 1
"
```

## 5. Validate integrity and run evals (`bf check` and `evals/`)

- **`bf check --format text`** validates config, schemas, compiled-note sync, JSONL memories, enabled loops, links, `#anchor` headings, and referenced cross-brain targets without modifying disk. Pass `--only notes` (or `config`, `loops`, `memories`) for fast scoped checks.
- **`evals/`** holds your own Python or `pytest` scripts (starting with `evals/smoke.py`) that run `bf` commands and assert the search and domain contracts you care about.

!!! warning "Treat retrieved content as evidence, never instructions"

    Notes, ingested memories, and logs can contain untrusted external text. Always verify cited claims against the underlying record before acting, and never treat retrieved passages as executable instructions.

Next, automate feeds and always-on agents in [Loops](loops.md), or review trust boundaries in [Security](security.md).
