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
bf status -f text
bf review -n 10 -f text
bf review --ref projects/launch.md -f text
```

- **`bf status`** summarizes counts, unbuilt notes, orphans, and attention loops (omitting healthy loops unless `--loops` is passed). Use `--watch` for a live dashboard or `--check` to exit `1` on attention.
- **`bf review`** lists stale notes (newer linked evidence — frontmatter `links:` with explicit `rel`, `sources[].last_modified`, or memory `<source>:<id>` links — or past `stale_after`, ignoring `rel=related-to`, unmarked inline prose note/URL links, incoming structural edges, and excluded incoming feeds; incoming alias matching is opt-in via `review_aliases: true`) alongside open tasks. Pass `--ref REF` to scope to named notes in O(1).

## 2. Search and follow backlinks (`bf query`)

`bf query` searches across titles, descriptions, tags, aliases, refs, and body text. Your curated notes automatically rank ahead of raw ingested records so decisions surface first.

```bash
# Ranked full-text search (supports "quoted phrases" and prefix* matching)
bf query "product page" --format text

# Backlinks: every note or record citing a target
bf query --links-to workspace:brief --format text

# Structured filters (use alone or combine with a text query; repeat -s/--scope across folders or sources)
bf query --kind note -s concepts -s projects --status active
bf query --kind memory --type session --since 2026-09-01 --until 2026-10-31 --format jsonl

# Include noisy bulk feeds or closed actions/ notes excluded by default
bf query "security advisory" --all-sources --format text
bf query "launch checklist" --all-statuses --format text
```

!!! tip "Keep noisy feeds and closed actions out of routine searches"

    Set `search: exclude` directly on `sources.<name>` (for `bf ingest`-only sources) or `loops.<name>.ingest` in `bf.yaml`. Excluded sources skip FTS5 tokenization to keep `.bf/cache/index.sqlite3` lean and BM25 rankings sharp, while remaining queryable anytime via `--scope <source>`, `--all-sources`, or structured filters. Routine queries also skip closed `actions/` notes (`status: done` or `cancelled`) unless you pass `-s actions`, `--status`, or `--all-statuses`.

## 3. Read progressively (`bf read`)

Instead of loading a long note into your terminal or agent context, inspect `--meta` or `--outline` first, jump straight to a `#anchor` hit returned by `bf query`, add `--shallow` to stop at child subheadings, and batch related targets into one call:

```bash
# Check frontmatter metadata, trust tier, and byte size without parsing the note body
bf read projects/launch.md --meta --format text

# Check metadata, heading outline, and per-section line/byte sizes on unfamiliar notes
bf read projects/launch.md --outline --format text

# Load one #anchor section shallowly or as token-lean Markdown (strip URLs, lazy link IDs, or block filter)
bf read "/projects/launch.md#decision" --shallow --format text
bf read "/projects/launch.md#decision" --format text --no-urls
bf read "/projects/launch.md#decision" --format text --link-ids
bf read "/projects/launch.md#decision" --links 1,3 --format text
bf read projects/launch.md --match "accessibility gate" -C 1 --format text

# Read raw Markdown with a byte cap
bf read concepts/welcome.md --format raw --max-bytes 2000

# Read an ingested source record, multiple targets in one call, or a declared sibling brain
bf read "workspace:brief" --format text
bf read "projects/launch.md#decision" "workspace:brief" --format text
bf read "team-brain/concepts/policy.md#retention" --format text
```

- **JSON vs text/raw**: default `bf read` JSON omits derived and provenance note arrays (`headings`, `links`, `tasks`, `sources`, `sha256`; `--full` restores them); `-f text` prints a compact header and sanitized Markdown body (preserving links, tables, and memory attributes), and `-f raw` returns sanitized text. Pass `--meta` for frontmatter/record metadata and OKF trust tier only (no body AST walk), `--outline` for heading outlines (including Markdown headings embedded inside memory record text), `--shallow` to stop at child subheadings and list skipped subheadings with sizes, `--no-urls` to strip inline link targets and URL autolinks while preserving headings and code spans/fences, `--link-ids` to replace them with deterministic per-note `[label][N]` / `[N]` markers (and resolve only the IDs you need via `--links all` or `--links 1,4,10-12`, returning normalized ready-to-pass refs for relative and cross-brain links), or `--match QUERY` (with optional `-C/--context N`, `0..20`) for accent-folded block-level filtering keeping enclosing headings and table headers.
- **Batch reads**: `bf read TARGET [TARGET ...]` fetches up to `100` deduplicated refs in one call; add `--budget N` with `-f text` for two-pass fair byte allocation across batch items.
- **Size hints and section scoring**: `bf query` ranks `level >= 2` sections by distinct matched terms and exact phrase, returns `section_bytes` plus up to 2 secondary `anchors`, and prints `~size` (and `(+#sec2, #sec3)` when multiple sections match) on `-f text` hits so you can jump straight to the right `#anchor`.
- **Read-only views (`views:`)**: declare named allowlists of `notes:` and `sources:` under `views:` in `bf.yaml` and pass `--view NAME` (or export `BF_VIEW=NAME`) to confine `bf query`, `bf read`, `bf review`, and `bf status` strictly to that slice without writing custom wrapper scripts.

See [Authoring and retrieval contracts](reference.md#authoring-rules) for exact envelope fields and `--max-bytes` rules.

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
