# Retrieval

## Purpose

Humans and AI coding harnesses search, read, and review a brain offline without touching disk. Authored notes rank ahead of raw memories, `bf read` fetches exact `#anchor` sections within byte budgets, `bf review` surfaces stale notes against newer evidence, and `bf status` gives a compact health summary.

## Non-goals

- No built-in embeddings, vector database, or remote search API.
- Zero disk writes on any retrieval command (`query`, `read`, `review`, `status`).

## Examples

```bash
# Ranked BM25 search (notes boosted 2.5x above raw memories)
bf query "product page" --format text
# Query (fts5): 2 result(s) for 'product page'
#   projects/new-website.md  New website  [active, 2026-11-15]
#   workspace:brief          Website brief  [2026-11-10]

# Backlinks, outline with section sizes, exact #anchor/batch read, and targeted review
bf query --links-to workspace:brief --format text
bf read projects/new-website.md --outline --format text
bf read "projects/new-website.md#decision" "workspace:brief" --format text
bf review --ref projects/new-website.md --format text
```

## Requirements

### Requirement: Ranked Search and Backlinks

`bf query` MUST rank curated notes ahead of raw memories, honor exclusions, and support backlinks.

- **Problem**: raw feeds and whole-note H1 anchors drown out curated sections.
- **Solution**: accent-folded BM25 with note boost, `search.exclude` / `ingest.search: exclude` (`excluded_count`), `level >= 2` anchors only, and `--links-to`.
- **Limits**: `2.5x` boost; `--limit` `1..5000` (default `20`).

#### Scenario: Excluded source hidden until requested

- **WHEN** `search.exclude: [rss-feeds]` is set and `bf query "launch"` vs `--all-sources` runs
- **THEN** default search omits `rss-feeds` while `--all-sources` includes it

#### Scenario: Whole-note H1 heading omitted from query anchor

- **WHEN** a note has `# Launch` (`level: 1`) and `## Decision {#decision}` (`level: 2`) and `bf query "Launch"` matches only the H1 intro
- **THEN** `bf query` omits `anchor` instead of returning `#launch`, while matches inside `## Decision` return `"anchor": "decision"`

### Requirement: Uniform Bounded Reading and Outlines

`bf read` MUST resolve one or more valid brain refs, support `--outline`, compact note JSON, and honor `--max-bytes`.

- **Problem**: compiled JSON adds large metadata arrays, multi-ref reads multiply calls, and naive reads bloat context.
- **Solution**: `--outline` (`lines`/`bytes`), compact note JSON (`--full` for all), sanitized Markdown `--format text`, batch `TARGET ...`, and `--max-bytes`.
- **Limits**: up to `100` targets per batch read.

#### Scenario: Outline inspects heading sizes without loading body

- **WHEN** `bf read concepts/welcome.md --outline` runs
- **THEN** `stdout` emits `"kind": "outline"` with `headings` carrying `level`, `id`, `title`, `lines`, and `bytes` and no `text` field

#### Scenario: Compact note JSON omits derived arrays unless --full

- **WHEN** `bf read concepts/welcome.md` runs without `--full` vs with `--full`
- **THEN** default JSON omits `headings`, `links`, `tasks`, and `sha256` from `record`, while `--full` includes the complete compiled record

#### Scenario: Bounded read preserves envelope

- **WHEN** `bf read concepts/welcome.md --max-bytes 500` runs on a larger note
- **THEN** `stdout` emits valid JSON with `"ok": true` and a bounded `"record"`

#### Scenario: Batch read resolves multiple targets in order

- **WHEN** `bf read concepts/welcome.md workspace:brief` runs (or includes a missing ref)
- **THEN** `stdout` emits a batch JSON envelope (`count`, `found`, `missing`, `results`) or `---`-separated text, exits `0` if all exist (`1` if any are missing), and rejects `--format raw` with exit `2`

### Requirement: Read-Only Review and Status

`bf review` and `bf status` MUST surface staleness, open tasks, and loop health read-only without noise.

- **Problem**: notes go stale against new evidence, and printing healthy loops wastes context.
- **Solution**: flag `newer_evidence`, `due`, `future_updated`, and tasks in `review` (with `--ref` O(1) targeting); show counts, attention, and orphans in `status` (healthy loops via `--loops`/`--watch`).
- **Limits**: `5` newer/note; `--watch` `0.5..3600s` (default `2s`).

#### Scenario: Targeted review filters evaluation to specified refs

- **WHEN** `bf review --ref projects/a.md --ref bf:///projects/b.md` runs with a fresh SQLite cache (or a missing compiled ref)
- **THEN** `bf review` evaluates only the specified compiled note refs without scanning unrelated notes, and exits `1` fail-closed if any requested ref is absent from compiled notes

#### Scenario: Status text omits healthy loops unless --loops is passed

- **WHEN** `bf status --format text` runs on a brain with healthy loops vs `bf status --loops --format text`
- **THEN** default text prints summary counts, attention rows, and alerts only, while `--loops` prints the full per-loop table

#### Scenario: Identity aliases and search-excluded feeds skip incoming review churn

- **WHEN** a note declares `entity: person:alice` or `review_aliases: false`, or an incoming memory belongs to `search.exclude`
- **THEN** `bf review` ignores those incoming alias/excluded-source edges for `newer_evidence` while direct citations still apply

#### Scenario: Newer linked record flags stale note

- **WHEN** a note dated `2026-11-15` links to a record ingested on `2026-11-20` (unmarked or `rel=cites`, `depends-on`, `follows`)
- **THEN** `bf review` flags `newer_evidence` without mutating disk

#### Scenario: Cross-navigation related-to link skips staleness cascade

- **WHEN** a note dated `2026-11-15` links to or receives a link from a newer note or record with `rel=related-to`
- **THEN** `bf review` does not flag `newer_evidence`, while `bf query --links-to` and `bf check` continue to index and validate the link

#### Scenario: Future-dated memory record falls back to ingested_at

- **WHEN** a note dated `2026-11-29` links to a memory record with future `created: "2027-07-12"` and `ingested_at: "2026-11-28T10:00:00Z"`
- **THEN** `bf review` compares against `ingested_at` instead of the future `created` date and does not flag `newer_evidence` until a newer ingestion updates it

### Requirement: Disposable Read-Only FTS5 Cache and Fallback

`.bf/cache/index.sqlite3` MUST stay rebuildable, open `mode=ro` on reads, and fall back to JSONL when suspect.

- **Problem**: primary indexes risk data loss, and read-write opens mutate disk or run untrusted WAL/views.
- **Solution**: index contentless FTS5 terms, refs, aliases, links, offsets; refuse WAL, sidecars, triggers, views.
- **Failure**: scans JSONL and sets `"index_stale": true`.

#### Scenario: Deleted cache rebuilds cleanly

- **WHEN** `rm -rf .bf/cache && bf query "welcome" && bf build` runs
- **THEN** `bf query` falls back to JSONL and `bf build` recreates `.bf/cache/index.sqlite3`

#### Scenario: WAL-tainted cache triggers read-only fallback

- **WHEN** `.bf/cache/index.sqlite3-wal` exists during `bf query`
- **THEN** `bf query` scans JSONL read-only and `bf status` flags `"index_stale": true` without touching `.bf/cache/`
