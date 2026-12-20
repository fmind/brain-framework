# Changelog

All notable changes to Brain Framework (formerly FKF) are documented here. This project follows [Semantic Versioning](https://semver.org/) from its first public release.

## [v40.0.0](https://github.com/fmind/brain-framework/releases/tag/v40.0.0) - 2026-12-20

Security, durability, token-efficiency, and config-simplification major release introducing reusable `groups:` loop profiles, `bf state kv`, AST-backed `bf view export`, self-healing durable logs, multi-term section anchor scoring, and `--match -C/--context` (bumping `bf.yaml` to `version: 23` for breaking config changes; future additive keys stay on `23`).

### Breaking changes

- **`bf.yaml` `version: 23` (breaking-only policy going forward)**: bump `version: 22` to `version: 23`; future additive keys stay on `23`.
- **Brain discovery precedence changed**: `bf` now resolves `--brain PATH` -> nearest enclosing `bf.yaml` -> `BF_BRAIN` -> `~/brain` so working inside a brain always targets that brain even when `BF_BRAIN` is exported globally (when `BF_VIEW` is active alongside `BF_BRAIN`, resolution stays locked to `BF_BRAIN` fail-closed).
- **Reusable `groups.<name>:` replace `concurrency.<pool>` objects**: `concurrency:` accepts plain integers (`1..32`) or `{pool: workers}` maps again; move shared `pool`, `timeout`, `active_hours`, `ingest`, `window`, `view`, `env`, and `env_from` defaults under top-level `groups:` (loops opt out of group `ingest:` with `ingest: false`).
- **Removed `bf state ack`**: use `bf state reset <loop> --errors` to clear failure, backoff, lag, and dead-letter state.
- **Fail-closed live `--view` with `exclude_attrs`**: views declaring `exclude_attrs` are rejected for live `--view`, `BF_VIEW`, `loops.<name>.view`, and `groups.<name>.view`; export them with `bf view export <VIEW> <DEST>`.
- **`dead_lettered > 0` promoted to `attention`**: `bf status` reports loops with unacknowledged `dead_lettered` counts in `attention` and `problems` (`ok: false`).

### Added

- **One-shot durable timers (`bf emit --at/--in/--id`, `bf timers list|cancel`)**: schedule delayed events in private `0600` `.bf/state/timers.json` (excluded from `bf state prune`), flushed automatically by `bf watch` / `bf run --due` and waking subscribers on schedule.
- **Declarative `gate:` / `gate_timeout:` and `BF_CHANGED_REFS`**: run a lightweight pre-check command (inheritable from `groups.<name>:`, opt out with `gate: false`) before `run:`: exit `10` skips silently, exit `75` defers, exit `0` pipes stdout (or original stdin) into `run:`; `records.ingested` event runs also receive bounded `BF_CHANGED_REFS` JSON.
- **SHA-256-sealed action intents (`bf intent propose|list|show|approve|reject|prune`)**: queue approval-gated actions in `0600` `.bf/state/intents.json` with optional `views.<name>.allow_intents` (permitting only `bf intent propose` for listed kinds under an active `BF_VIEW`), `--sha256` prefix verification, `--dedupe-key`, expiry, and optional `--at`/`--in` scheduled `intent.approved` timers.
- **KV TTL (`bf state kv set --ttl`)**: expire private loop KV entries automatically on read (read-only) and prune lazily on subsequent writes/deletes; reserves `__bf_ttl__`.
- **Network-aware wake grace (`watch: {wake_settle, network_probe}` and `network: true`)**: hold network-dependent loops/groups while offline, preserve wake retries until reconnect, emit `watch.network` offline/online transitions, and configure wake settle time or a custom probe command in `bf.yaml`.
- **Isolated loop home (`home: inherit|isolated`)**: create private `0700` `.bf/state/<loop>/home/{.config,.cache,.local/share,.local/state}` directories, repoint `HOME`/`XDG_*`, and strip `XDG_RUNTIME_DIR`.
- **Token-lean CLI defaults & `bf read --budget N`**: `bf status --loops -f text` prints compact `runs`/`skips`/duration metrics for healthy loops (pass `-v/--verbose` for descriptions); `bf logs --since DURATION_OR_ISO` filters recent entries; `bf events` hides `notes.built` by default in the CLI (override with `--kind`, `--exclude-kind`, or `--all-kinds`); `bf read --budget N -f text` allocates bytes fairly across batch targets in two passes.
- **Per-loop key-value state (`bf state kv <get|set|del>`)**: atomic `0600` JSON store at `.bf/state/<loop>/kv.json` (`--loop` or `BF_LOOP`, `--json`, stdin `-`, `-f json|text|raw`, `--dry-run`).
- **Section-level query scoring (`bf query`)**: rank `level >= 2` sections by distinct matched query terms and exact phrase, return `section_bytes` (shown as `~size` on anchored `-f text` hits), and include up to 2 secondary `anchors` (`(+#sec2, #sec3)`).
- **Adjacent match context (`bf read --match QUERY -C/--context N`)**: include up to `N` (`0..20`) adjacent body blocks before and after each match within the same heading section.
- **Record outline headings (`bf read <source>:<id> --outline`)**: extract Markdown headings and open tasks when a memory record's `text` contains Markdown headings.
- **First failure timestamp (`first_failed_at`)**: persisted across consecutive failures until success, skip, or `bf state reset --errors`, and exposed in `bf state show` and `bf status`.

### Fixed

- **Faster startup, `logs --errors`, and indexed `O_APPEND` fast path**: lazy PEP 562 `bf.__version__` avoids loading `importlib.metadata` on `import bf.cli`, `bf logs --errors` ignores `loop.skipped`/`loop.deferred` and exit codes `10`/`75`, and pure-add `records.ingest` upserts append directly via `O_APPEND` (sorted by ID) without rewriting existing bytes when the SQLite `sources` signature matches and zero refs collide.
- **Hardened `bf view export` (`views.py`)**: reject `..` before ancestor checks, lock by destination digest via `storage.writer`, stage into a sibling `0700` dir using `O_NOFOLLOW` writes (`0700` created intermediate parents), scrub YAML frontmatter/ATX/Setext/multi-line paragraphs/nested list subtrees/continuation attrs/list & class tokens via CommonMark AST, stream JSONL up to `256 MiB` failing closed on corrupt lines, preserve `search: exclude`, abort on `engine.build` error or `index_warning`, and swap atomically with rollback.
- **Linear-time Markdown link scanning (`reader_filter.py`)**: replace quadratic bracket/paren/backtick/ref-link scanning with `O(N)` precomputed line indexes.
- **Durable self-healing logs (`storage.py`, `verify_fs.py`)**: heal NUL-byte and truncated JSONL tails before append, compact valid JSONL lines durably with per-loop `log-<loop>.lock` locking, drop first-append `2 MiB` read overhead, and warn on corrupt tails in `bf check`.
- **Exit `75` consistency & config/orphan cleanup**: include `deferred` in `bf run --due` `ok` check, render `deferred overdue` with error detail in `render.py`, cache `bf.yaml` up to `1 MiB` by `(len, sha256)`, prune unlocked orphaned `source-*.lock`/`log-*.lock`/`view-*.lock` files, and remove dead `brain_name` params from `refs.strip_local_uri`/`link_match_targets`.
- **Docs & test coverage**: sync `docs/` (`index.md`, `security.md`, `reference.md`, `loops.md`, `retrieval.md`, `operations.md`) and `skills/bf/`, and expand branch coverage across `markdown.py` and `render_read.py`.

## [v39.0.0](https://github.com/fmind/brain-framework/releases/tag/v39.0.0) - 2026-12-20

Lean `bf.yaml` `version: 22` release adding loop groups, declarative loop views, pool-level `active_hours:` inheritance, exit codes `10` (`skipped`) and `75` (`deferred` with prolonged overdue guard), and `bf review --due [WINDOW]`.

### Breaking changes

- **`bf.yaml` `version: 22`**: bump `version: 21` to `version: 22` (no migration machinery).

### Added

- **Loop taxonomy (`loops.<name>.group`)**: filter `bf status --loops --group <G>` and `bf run --group <G> [--due|--failed]`.
- **Declarative loop views (`loops.<name>.view`)**: bind `BF_VIEW` fail-closed inside child loop processes from `views:` in `bf.yaml`.
- **Standalone view export (`bf view export <VIEW> <DEST>`)**: materialize an isolated, scrubbed, indexed `version: 22` projection from a declared view using optional `views.<name>.exclude_attrs` (stripping matching note lines/sections outside code fences and matching memory records, refusing symlinks/unmarked dirs/active `BF_VIEW`).
- **Named schedules (`BF_SCHEDULE`), event `cooldown:`, and `skips` counter**: schedule triggers accept optional `name:` exposed via `BF_SCHEDULE`; event triggers accept optional `cooldown:` throttling after successful event runs (never `exit 10` skips); `skips` is tracked in loop state and surfaced in `bf state show` and `bf status --loops`.
- **Pool-level `active_hours:` inheritance**: `concurrency.<pool>.active_hours` sets a default wall-clock window inherited by triggers of cycle loops in that pool (overridable per trigger).
- **Exit codes `10` (`skipped`) and `75` (`deferred`)**: cycle loops exiting `10` advance cursors/schedules silently without `last_change` or ingest/emit; cycle loops and daemons exiting `75` (`EX_TEMPFAIL`) enter `deferred`, hold watermarks/cursors, back off silently without `loop.failed`/dead-letter, and surface `overdue` in `bf status` if stuck past their grace window (`max(3*every, every+1h)` / cron delay on scheduled loops, `24h` on event-only loops, `6h` on daemons).
- **`bf review --due [WINDOW]`**: list open `{: due=YYYY-MM-DD}` tasks sorted by due date (`30d` default, duration, or `all`) with `overdue` flags across JSON, JSONL, and text outputs.

## [v38.0.0](https://github.com/fmind/brain-framework/releases/tag/v38.0.0) - 2026-12-19

A major release aligning notes, links, and metadata with Open Knowledge Format (OKF) v0.3, removing `bf://` URIs, inline `{rel=...}` link attributes, and `?rel=...` query strings in favor of pure CommonMark relative links and structured YAML objects, confining cross-brain links to declared relative filesystem paths, and adding token-lean `bf read --meta`, `bf read --shallow`, and canonical link normalization (keeping `bf.yaml` at `version: 21`, bumping `.bf/cache/index.sqlite3` to `SCHEMA_VERSION = 5`).

### Breaking changes

- **Removed `bf://` URI scheme**: local `bf:///...` and `bf://<self>/...` references, as well as cross-brain `bf://<brain>/<note>` URIs, are now rejected fail-closed across Markdown notes, frontmatter, `records.py`, and CLI targets. Use file-relative paths in prose, OKF `/` bundle-root paths (or relative paths) in frontmatter and CLI, bare `<source>:<id>` for ingested records, and relative paths into declared `brains:` siblings (or `<alias>/<note>` at the CLI) for cross-brain notes.
- **Removed inline `{rel=...}` prose link attributes**: `{rel=...}` and other `{...}` attribute blocks after Markdown links are rejected fail-closed so notes render cleanly on GitHub, VS Code, Obsidian, and OKF viewers. Unmarked prose links to notes and URLs continue defaulting to lateral `rel=related-to`; declare typed relations in frontmatter `links:` with `{to: ..., rel: ...}` (or `{to, meta}`).
- **Removed `?key=value` query parameters on note, cross-brain, and non-HTTP record links**: `?rel=...` query strings are rejected fail-closed across notes, frontmatter, records, and CLI targets. Use `{to, rel}` or `{to, meta}` objects in YAML/JSON `links:`. (HTTP/HTTPS URLs and `source:https://...` record IDs preserve their query strings.)
- **Strictly file-relative prose Markdown links**: leading `/` bundle-root paths and unprefixed `concepts/...`, `projects/...`, `actions/...` shortcuts are now rejected inside Markdown prose (while accepted in frontmatter path fields `links:`, `superseded_by:`, `resource:`, `sources[].resource:`, `records.py`, and CLI targets).
- **Compiled cross-brain link target format**: normalized `kind: "brain"` links now store `to: "<alias>/<note_path>"` instead of `"bf://<alias>/<note_path>"`.
- **OKF `sources[].resource` registers `rel=cites` edges**: notes defining `sources:` entries with `resource:` now emit `rel=cites` links (validated by `bf check`, indexed by `bf query --links-to`, and checked for `newer_evidence` in `bf review` via `sources[].last_modified`).
- **SQLite cache schema v5**: `.bf/cache/index.sqlite3` advances to `SCHEMA_VERSION = 5` and rebuilds automatically on `bf build`.
- **Manual upgrade from `v37.x`**:
  1. Replace `bf:///` and `bf://<self>/` links in prose with file-relative paths (`../concepts/x.md#anchor`) and `<source>:<id>` record refs; replace `bf://<sib>/...` with relative paths into sibling roots declared under `brains:` in `bf.yaml`.
  2. Remove inline `{rel=...}` after prose links (keeping heading `{#id}` only where natural slugs do not match and task `{: key=val}` attributes as needed).
  3. Convert frontmatter `links:` entries using `?rel=...` or `bf://` into clean `{to: /concepts/x.md#anchor, rel: depends-on}` objects (or bare `/concepts/x.md` / `<source>:<id>`), reserving frontmatter `links:` for structural or typed note edges so `--meta` stays lean.
  4. Strip redundant `bf:///` from `entity:`, `aliases:`, and `superseded_by:`, and run `bf build && bf check --only notes`.

### Added

- **First-class OKF v0.3 frontmatter & trust tiers**: added `resource`, `license`, `sources`, `generated`, and `verified` to `docs/record.schema.json` and note compilation. `resource` registers a one-way outgoing `rel=resource` link; `sources[].resource` registers `rel=cites` and checks `sources[].last_modified` in `bf review`; `generated` and `verified` derive deterministic trust tiers (`human-reviewed`, `machine-confirmed`, `unverified`), surfaced in `--meta`, `--outline`, and `-f text`; effective timestamps fall back `updated` -> `generated.at` -> `created`.
- **OKF v0.3 leading-slash bundle-root paths**: frontmatter path fields (`links:`, `superseded_by:`, `resource:`, `sources[].resource:`), `records.py`, and CLI targets accept `/concepts/note.md#anchor` and `/AGENTS.md`.
- **Structured `rel` shorthand on `links:` objects**: both note frontmatter and `records.py` accept `{to, rel}` alongside `{to, meta}`, folding `rel` into `meta.rel` and failing closed on conflict.
- **Confined relative cross-brain links**: notes may link across declared `brains:` roots via relative filesystem paths (`../../<sib>/concepts/note.md#anchor`), strictly confined to sibling note folders (excluding `memories/` and `actions/*/**/{inputs,outputs}`). `bf read` also accepts `<alias>/<note>` directly.
- **Token-lean `bf read --meta`, `--shallow`, and normalized `--links`**:
  - `bf read --meta` returns compact frontmatter/record metadata, OKF trust tier, and byte size without walking the Markdown body AST (preserving custom `x-*` keys safely inside `"metadata"`).
  - `bf read --shallow` stops whole-note or `#anchor` reads at the first child subheading and returns `"subheadings"` with per-section line and byte sizes across JSON, text, and raw.
  - `bf read --links` normalizes relative, same-file `#anchor`, and cross-brain targets into ready-to-pass `bf read` refs while keeping URLs and `<source>:<id>` verbatim.

## [v37.5.0](https://github.com/fmind/brain-framework/releases/tag/v37.5.0) - 2026-12-15

### Added

- **Deprecation forwarding (`superseded_by`)**: authored notes now support an optional `superseded_by` frontmatter target (relative note path, brain-root path, or `bf://` URI, with optional `#anchor`) validated against authored note paths, normalized and indexed as an outgoing-only `rel=superseded-by` link (so retiring a note never flags its replacement stale in `bf review`), warned by `bf check` when set without `status: deprecated`, and surfaced across `bf query` (`[deprecated -> <target>, ...]`) and `bf read` (full note, `--outline`, and `#anchor` sections).
- **Native AI harness plugin manifests**: added `.antigravity-plugin/plugin.json`, `.claude-plugin/marketplace.json`, `skills/.claude-plugin/plugin.json`, `.agents/plugins/marketplace.json`, and `skills/.codex-plugin/plugin.json` for direct plugin installation of `/bf`, plus deterministic conflict-resolution guidance in `skills/bf/SKILL.md`.

## [v37.4.0](https://github.com/fmind/brain-framework/releases/tag/v37.4.0) - 2026-12-14

### Added

- **Pool-level `env_from:` inheritance under `concurrency:`**: named pools in `bf.yaml` (`version: 21`) now accept an optional `env_from:` list validated with the same blocked-variable rules as loop `env_from:`; cycle loops declaring `pool: <name>` inherit their pool's `env_from:` unioned (deduplicated, preserving order) with any loop-level `env_from:`, while unpooled loops and `mode: daemon` loops stay isolated.

### Changed

- **One-way structural edge directionality in `bf review`**: incoming structural edges (`owner`, `part-of`, `depends-on`) from newer child, owned, or dependent notes/memories no longer mark the target hub or upstream note stale under `newer_evidence` (outgoing `owner`, `part-of`, and `depends-on` links plus explicit evidence links continue triggering `newer_evidence`, and all backlinks remain queryable via `bf query --links-to`).

## [v37.3.0](https://github.com/fmind/brain-framework/releases/tag/v37.3.0) - 2026-12-14

### Added

- **Lazy per-note link IDs (`bf read --link-ids` and `bf read --links SPEC`)**:
  - `bf read --link-ids` replaces inline Markdown link targets, reference links, and URL autolinks with deterministic note-wide `[label][N]` markers (`1..N` in first-appearance order, deduplicated per note, preserving code fences/spans, checkboxes, headings, and tables) across `--format text`, `--format raw`, and `--format json`, composing cleanly with `#anchor`, `--match`, `--max-bytes`, and `--view`.
  - `bf read --links SPEC` resolves either `all` links in scope (note or `#anchor` section, preserving canonical note-wide IDs) or specific comma-separated IDs and ranges (such as `1,4,10-12`) straight from plain `.md` files (including unbuilt notes), reporting any unknown IDs cleanly without re-reading the note body.

## [v37.2.0](https://github.com/fmind/brain-framework/releases/tag/v37.2.0) - 2026-12-14

### Added

- **Token-lean reads (`bf read --no-urls` and `bf read --match QUERY`)**:
  - `bf read --no-urls` strips inline Markdown link targets, reference link definitions, and URL autolinks (while preserving fenced code blocks, inline code spans, checkboxes, headings, and tables) across `--format text`, `--format raw`, and `--format json` for compact Q&A reads without modifying source notes.
  - `bf read --match QUERY` extracts only Markdown blocks (paragraphs, list items, fenced code blocks, and matching table rows with their header) that match accent-folded, case-insensitive query terms, keeping deduplicated enclosing headings in document order and composing cleanly with `--no-urls` and `--max-bytes`.
- **Closed-action query toggle (`bf query --all-statuses`)**:
  - `bf query` now excludes `actions/` notes with `status` in `done` or `cancelled` by default so completed action logs do not outrank durable concepts or active projects; pass `--all-statuses`, `--status <value>`, or `--scope actions` (`actions/...`) to include them.

### Changed

- **Compact `bf read -f json` omits `sources` by default**: heavy frontmatter `sources` provenance arrays are now omitted from default compact JSON output alongside `headings`, `links`, `tasks`, and `sha256` (pass `--full` to include them).
- **Lateral default for unmarked inline prose links in `bf review`**: unmarked non-record inline Markdown links now default to `rel=related-to` so normal cross-references do not cascade `newer_evidence` staleness; explicit non-`related-to` links (`{rel=evidence}`, `{rel=depends-on}`, frontmatter `links:`, and `<source>:<id>` record links) continue triggering `newer_evidence`.

## [v37.1.0](https://github.com/fmind/brain-framework/releases/tag/v37.1.0) - 2026-12-13

### Added

- **Cron misfire skip (`max_delay`) and per-trigger quiet hours (`active_hours`)**:
  - `cron:` schedule triggers in `bf.yaml` now accept an optional `max_delay` duration (`1s`..`7d`) so stale missed fires after sleep or downtime are skipped instead of running late or reporting overdue (rejected on `every:` triggers).
  - Schedule and event triggers now accept an optional `active_hours: "HH:MM-HH:MM"` window evaluated in the brain's configured `timezone:` (supporting overnight wrap and DST transitions); schedule runs wait until the window opens without flagging overdue, and quiet-hour events stay pending without advancing the loop's cursor while urgent triggers without `active_hours` on the same loop continue firing 24/7.

## [v37.0.0](https://github.com/fmind/brain-framework/releases/tag/v37.0.0) - 2026-12-12

A major release advancing `bf.yaml` to `version: 21`, introducing declarative read-only `views:`, per-pool `concurrency:` timeouts, `bf logs`, SQLite `SCHEMA_VERSION = 4` FTS5 skipping for excluded sources, notes-only cross-brain confinement, and black-box acceptance specs.

### Breaking changes (`bf.yaml` `version: 21`)

- **Fixed 3x3 note layout (`concepts/`, `projects/`, `actions/`)**: removed the top-level `notes:` setting from `bf.yaml` (`version: 21`) and `bf.schema.json`.
- **Retired top-level `search.exclude:`**: declare search exclusions directly on `sources.<name>.search: exclude` or `loops.<name>.ingest.search: exclude` instead of top-level `search.exclude:`.
- **Opt-in incoming alias review (`review_aliases: true`)**: `bf review` now skips incoming `entity:`/`aliases:` matching by default unless a note sets `review_aliases: true`, removing hardcoded `person:`/`actor:` alias heuristics and the `bf check` hub-note warning.
- **Note-only cross-brain confinement (`bf://<host>/...`)**: cross-brain links and `bf read` targets are now strictly restricted to the declared sibling brain's note folders (`concepts/`, `projects/`, `actions/`, excluding private `actions/*/**/{inputs,outputs}`), blocking sibling `memories/*.jsonl` records and cross-brain alias memory fallbacks.
- **Loop-named ingestion sources**: removed `ingest.source:` overrides from `bf.yaml` (each ingesting loop writes to `memories/<loop>.jsonl`; keep `ingest.mode`, `ingest.schema`, and `ingest.search`).
- **Removed delayed timers**: dropped `.bf/state/timers.jsonl`, `bf emit --in` / `--at`, `bf events --timers`, and `"mode"` / `"pending_timers"` fields from `bf emit`, `bf events`, and `bf status` (plus `timers=N` in `bf status -f text`).
- **Removed `{{trigger}}` and `{{run}}` argv placeholders**: kept `BF_TRIGGER` and `BF_RUN` environment variables and the five path/window argv tokens (`{{brain}}`, `{{loop}}`, `{{state}}`, `{{start}}`, `{{end}}`).
- **Human-readable interval triggers in `bf status --loops`**: interval triggers now serialize as `"every 1h"` instead of raw second strings like `"every 3600"`.
- **Stricter private filesystem and action I/O audits in `bf check`**: elevated foreign-UID private files to errors, expanded recursive audits across `.bf/{cache,state,locks}/` and `logs/`, enforced `0700` directory modes plus symlink, special-file, and owner-UID confinement inside `actions/*/**/{inputs,outputs}`, and retired special-casing for legacy `usages/` links.
- **Manual upgrade from `v36.x`**:
  1. Bump `bf.yaml` from `version: 20` to `version: 21` and remove any `notes:` key (relocating custom note folders under `concepts/`, `projects/`, or `actions/`). Move any remaining top-level `search.exclude:` entries onto `sources.<name>.search: exclude` or `loops.<name>.ingest.search: exclude`, and remove `search:`. For any loop that used `ingest.source: <old>`, either rename the loop to `<old>` (moving `.bf/state/<old-loop>{.json,/}` and `logs/<old-loop>.jsonl` to `<old>`) or keep the loop name (moving `memories/<old>.{jsonl,forgotten}` and `schemas/<old>.json` to `<loop>`, and updating `<old>:<id>` citations).
  2. Replace any `{{trigger}}` or `{{run}}` argv tokens in `bf.yaml` with `BF_TRIGGER` / `BF_RUN` environment reads, update callers relying on `"every <seconds>"`, cross-brain memory links, or removed timer flags/fields (`--in`, `--at`, `--timers`, `"mode"`, `"pending_timers"`), add `review_aliases: true` on any note that still wants incoming alias staleness checks, and delete any stale `.bf/state/timers.jsonl`.
  3. Add `/actions/*/**/inputs/` and `/actions/*/**/outputs/` to `.gitignore` if using action bundle I/O directories and tighten their permissions to `0700` (`chmod 700`).
  4. Run `bf state prune && bf build && bf check` (rebuilding `.bf/cache/index.sqlite3` to schema v4). If you installed the `/bf` skill via `curl`, refresh `~/.agents/skills/bf/` including `references/loops.md`.

### Added

- **Declarative read-only views (`bf.yaml` `views:`, `--view NAME`, `BF_VIEW`)**: define named allowlists of `notes:` and `sources:` in `bf.yaml` and enforce them fail-closed across `bf query`, `bf read`, `bf review`, and `bf status` (blocking cross-brain reads, preventing `--view` from overriding a different `BF_VIEW`, and refusing write/admin commands while a view is active).
- **Per-pool default `timeout:` under `concurrency:`**: named pools in `bf.yaml` now accept either an integer worker cap (`1..32`) or `{workers?: 1..32, timeout?: Duration}`, letting cycle loops omit repetitive `timeout:` lines and inherit their pool's default.
- **Active failure backoff visibility (`backoff_until`)**: `bf status --loops` now includes an ISO UTC `"backoff_until"` timestamp (and `(backoff X left)` in `-f text`) whenever an enabled cycle loop is in active schedule or event retry backoff.
- **Shorthand `-f`/`--format`**: every format-aware command now accepts `-f` alongside `--format` (default remains `json`, or `auto` for `bf watch`).
- **Read-only loop log viewer (`bf logs [LOOP]`)**: inspect recent redacted entries from `logs/<loop>.jsonl` or merged across all `logs/*.jsonl` with `--errors`, `--run ID`, `-n/--limit N` / `--all`, and `-f/--format json|jsonl|text` without touching disk.
- **Human-readable state inspection and non-destructive error clearing**: added `bf state show LOOP --format text`, `bf state ack LOOP` (clears dead-letter counters without wiping cursors or history), and `bf state reset --errors` (clears failures, backoff, lag, degraded flags, and dead letters while keeping cursors, watermarks, history, and pause).
- **Repeatable `bf query -s/--scope` and `--until` bounds**: union up to `100` scopes in one query and filter upper date bounds symmetrically with `--since`.
- **Optional note hygiene warnings in `bf check`**: added unresolved inline `<prefix>:<id>` citation checks (`bf.yaml` `check.citations` / `--citations`) and leaf-section size warnings (`check.max_section_lines`, `check.max_section_bytes` / `--max-section-lines`, `--max-section-bytes`).
- **Expanded filesystem audits and `bf watch` script polling**: `bf check` now audits `.sqlite3-{wal,shm,journal}` sidecars and special files via open-first `fstat`, and `bf watch` polls declared brain-local loop scripts in `run:` outside `sensors/`, `routines/`, and `agents/`.

### Changed

- **Excluded-source FTS5 skip, order-preserving `upsert` fast path, and zero-scan note sync (`SCHEMA_VERSION = 4`)**: sources marked `search: exclude` now skip FTS5 tokenization while keeping `records`, `aliases`, `links`, and `sources` metadata in SQLite (with clean streaming fallback on explicit free-text queries); `bf ingest --mode upsert` preserves existing record order under atomic writes and uses an O(delta) append-only index sync fast path (skipping offset refreshes on pure appends); and steady-state `unbuilt_note_dirs` reuses the open SQLite `_notes` record count without scanning `memories/_notes.jsonl`.
- **Memory size hints and tighter `-f text` output**: `bf query` now returns `"bytes"` on memories and prints `~size` on unanchored note and memory hits, and `-f text` renderers (`state show`, `logs`, `events`, `outline`, `review`, `status`) were tightened for scannability.
- **Token-lean starter instructions and `/bf` skill split**: trimmed starter `AGENTS.md` and moved detailed loop authoring and recovery references from `skills/bf/SKILL.md` into `skills/bf/references/loops.md`.
- **Package-metadata version and leaner internals**: `bf.__version__` now derives from installed package metadata, internal modules were consolidated into a smaller acyclic layout (with read-only log reading extracted to `bf.logs` and cached `Config`/`LoopSpec` dicts frozen), note builds use full `_notes.jsonl` sync with single-pass AST citation scanning while keeping delta sync on `bf ingest`, and the `openspec/` suite migrated to black-box `allure-pytest` acceptance specs in `tests/acceptance/`.

### Fixed

- **JSONL line-separator hardening**: escaped `U+2028`/`U+2029` when encoding JSONL so files never contain raw Unicode line/paragraph separators, and switched JSONL, log, and event readers to explicit LF splitting.
- **Daemon locking and reload stability**: prevented `bf watch` lock contention from overwriting live daemon state or creating state directories, released internal stream locks before waiting on exiting daemons so `SIGTERM` and reloads never deadlock, and kept daemon terminal state writes inside per-loop locks.
- **Read-time secret redaction and terminal safety**: applied read-time secret redaction across `bf status`, `bf events`, `bf logs`, and `bf state show`, split multi-line secrets, added Bech32 `AGE-SECRET-KEY-1...` redaction, sanitized persisted event payloads, and escaped control sequences in piped event `stdin`.
- **State, cursor, and lock durability**: bounded cursor lag across concurrent event-log compaction, made `bf state reset --errors` atomic across loops, fixed hybrid loop schedule backoff after `bf state ack`, emitted build/ingest events inside write locks, kept per-file `fsync` before batched cursor replaces, and bounded lockfile-replacement retries.
- **Security, index, and snapshot hardening**: blocked `TMPDIR`, `VIRTUAL_ENV`, `CDPATH`, `EXECIGNORE`, `GLOBIGNORE`, `FTP_PROXY`, `HOSTALIASES`, and `LOCPATH` in loop env config; verified `meta.brain` freshness on read-only index opens; resolved local `bf:///` and `bf://<brain>/` URI entity/aliases while keeping URL `#fragment` aliases distinct; excluded `.forgotten` IDs from the snapshot mass-removal guard; enforced `MAX_FILE` before writing `memories/_notes.jsonl`; and stripped whitespace on single-line secrets before redaction.
- **Process, regex, DST, and Unicode edge cases**: reaped surviving grandchildren and avoided signaling already-reaped PIDs or skipping `SIGTERM` grace periods when stopping loops, validated `bf ...` loop script arguments (including `{{loop}}` expansions) and `extra_args`, eliminated quadratic backtracking in Markdown attribute/footnote regexes, fixed `prev_cron` across DST fall-back hours, normalized NFD query snippet offsets, and re-verified release tags before PyPI upload and GitHub Release creation in CI.

## [v36.1.0](https://github.com/fmind/brain-framework/releases/tag/v36.1.0) - 2026-12-08

### Added

- **Declarative external memory sources (`bf.yaml` `sources:`)**: `bf.yaml` now accepts an optional top-level `sources:` mapping (`<source>: {description?, schema?, search?: include | exclude}`) for `bf ingest`-only memory sources that have no loop in `loops:` (such as external assistant telemetry or usage streams).
  - `bf check --strict` treats declared `sources:` entries, their bound `schemas/<schema>.json` files, and matching `search.exclude` entries as used even when `memories/` is empty or gitignored in CI, while failing closed when a declared explicit `schema:` file is missing or conflicts with an ingesting loop.
  - `bf ingest <source>` automatically validates against the declared `sources.<source>.schema` without requiring `--schema`, and fails closed if any explicitly requested schema (including same-name `schema: <source>`) is missing.
  - `bf query --scope <source>` (and `--scope memories/<source>.jsonl`) recognizes declared unpopulated `sources:` cleanly, returning `0` hits instead of raising `InputError`, and merges `sources.<source>.search: exclude` into query and review exclusions.

## [v36.0.0](https://github.com/fmind/brain-framework/releases/tag/v36.0.0) - 2026-12-05

A major release focused on internal simplification, reliability hardening, and token-lean, high-fidelity defaults while keeping `bf.yaml` at `version: 20` and preserving authored Markdown notes and JSONL memories (run `bf build` once after upgrading to rebuild `.bf/cache/index.sqlite3` to schema v3).

### Breaking changes

- **Removed `bf.safe_io` and `bf.runner` Python helper modules** (introduced in `v35.2.0`): `bf.*` modules stay internal per `AGENTS.md` (no public Python library contract); brain scripts use Python stdlib, local helpers, and `bf` CLI subcommands directly.
- **Subscription-gated `loop.succeeded` event emission**: `bf` now appends `loop.succeeded` to `.bf/state/events.jsonl` only when an enabled loop subscribes to it (while `loop.failed` always emits and `logs/<loop>.jsonl` always records every run), eliminating idle event-bus churn and cursor write amplification.
- **Token-lean `bf read`, `bf status`, and `bf query` defaults**:
  - `bf read <note>` default JSON now omits compiled Markdown arrays (`headings`, `links`, `tasks`, `sha256`) (pass `--full` for the complete compiled record, or `--format text`/`raw` for sanitized Markdown with inline links and tables; memory records stay intact).
  - `bf status --format text` now omits healthy loops unless `--loops` is passed (matching `bf status` JSON while still printing attention rows, paused loops, orphans, alerts, and an `(outside)` scope marker when outside the brain).
  - `bf query` replaced `"excluded_sources": [...]` with compact `"excluded_count": N` (omitted when zero) and omits whole-note H1 (`level: 1`) anchors so `#anchor` hints always target `##`+ sections.
- **Strict `incomplete` flag and bounded `last_run` summaries**: `bf ingest` now rejects explicit `{"incomplete": null}` instead of coercing it to `false` (omitting `incomplete` still defaults to `false`), and `last_run` stored in `.bf/state/<loop>.json` is capped to `4 KiB` (retaining operational counts including `forgotten` plus `"truncated": true` when oversized).
- **Manual upgrade from `v35.x`**:
  1. Run `bf build` once per brain to rebuild `.bf/cache/index.sqlite3` to `SCHEMA_VERSION = 3` (avoiding JSONL scan fallback on reads).
  2. Replace any `v35.2+` brain script imports of `bf.safe_io` or `bf.runner` with local helpers/stdlib and `bf` CLI calls before upgrading the brain's pinned `brain-framework` version.
  3. Update scripts relying on omitted default fields (`bf read --full`, `bf status --loops --format text`, `excluded_count`, non-null `incomplete`, or unsubscribed `loop.succeeded` events).
  4. If running `bf check --strict`, tighten loose runtime/memory modes (`chmod 700 memories .bf logs && chmod 600 memories/*.jsonl logs/*.jsonl`), drop unused `search.exclude` entries, and add explicit `review_aliases: false` (or `true`) on hub notes declaring `entity:` with non-identity `aliases:`.

### Added

- **Progressive note outlines (`bf read --outline` and `--full`)**: `bf read <target> --outline` returns compact metadata (`kind: "outline"`), heading tree with per-section `lines` and `bytes`, `links_count`, and `open_tasks` in JSON or `--format text` without loading body text; `--full` returns the complete compiled note record in JSON.
- **Batch `bf read TARGET [TARGET ...]` and targeted `bf review --ref REF`**: `bf read` now accepts multiple targets (up to `100`, deduplicated in order, sharing one config load and read-only SQLite connection) returning a structured batch JSON envelope (`count`, `found`, `missing`, `results`, exit `1` on missing refs) or `---`-separated `--format text` while keeping single-target output identical and rejecting `--format raw` on multi-target calls; `bf review` now accepts repeatable `--ref REF` to evaluate only the named compiled note(s) in O(1) via SQLite and fail closed if a requested ref is missing.
- **Offline-to-online recovery sweeps and `SIGUSR1` trigger in `bf watch`**: when a previously failing cycle loop succeeds (`failed -> ok`), `bf watch` now runs a rate-limited recovery pass (`300s` cooldown, emitting `watch.recover`) that wakes sleeping daemon backoffs and queues remaining failed scheduled loops without storming healthy or permanently broken loops; on POSIX hosts, `SIGUSR1` triggers immediate deadlock-free recovery (clearing busy cooldowns, waking daemon backoffs, and retrying failed scheduled loops) without restarting the supervisor.
- **Per-loop `ingest.search: include | exclude`**: `bf.yaml` cycle loops with object `ingest:` config can now declare `search: exclude` right beside the loop (merged with top-level `search.exclude` for `bf query` and `bf review`), keeping bulk feeds self-contained.
- **Broader `bf check` hygiene warnings**: `bf check` now audits permissions and symlinks across `memories/` (`0700`/`0600`), `.bf/` (`0700`/`0600`, including top-level `.bf/*.lock` files and unreadable dirs), and `logs/` (`0700`/`0600`), warns on unused top-level `search.exclude` entries in full scope, and warns when a hub note declaring `entity:` and non-identity `aliases:` omits `review_aliases:`.
- **Uniform subcommand `--no-color`**: `bf state show|reset|prune` now accept `--no-color` after the subcommand too, matching every other `bf` subcommand.

### Changed

- **Lossless, high-signal `--format text` output**: `bf read <note> --format text` now renders the compact metadata header (with accurate `created=` vs `updated=` labels and frontmatter `links:`) followed by the sanitized raw Markdown body (preserving inline links, tables, headings, and code fences, consistent with `#anchor` reads); `#anchor` reads now surface parent note `status`/`updated`/`created` and `heading.meta`; memory `--format text` preserves `description`, `links`, and scalar domain attributes; `bf query --format text` appends inline `[status, YYYY-MM-DD]` tags (plus `~size` on unanchored note hits via `"bytes"` in query rows); and `bf status --format text` appends `(outside)` when run outside the brain.
- **Amortized non-matching event cursor flushes**: `bf watch` and `bf run --due` now flush unchanged non-matching event cursors on compaction gaps, compaction resets, every `2,000` events, or `4 MiB` of skipped event bytes instead of rewriting and fsyncing every event loop on every unrelated event.
- **SQLite FTS5 cache maintenance (`SCHEMA_VERSION = 3`)**: enabled `PRAGMA auto_vacuum = INCREMENTAL` on rebuilt caches, removed redundant `idx_aliases_alias`, updated shifted offsets by integer `rowid`, and added bounded FTS5 segment merges and incremental page reclamation after write churn.

### Fixed

- **Eliminated `SIGTERM`/`SIGINT` signal-handler deadlocks in `bf watch` and `bf status --watch`**: removed non-reentrant `threading.Event.set()` calls from signal handlers so signals arriving during lock acquisition cannot self-deadlock.
- **Hardened execution, env, and display boundaries**: blocked `UV_*`, `PIP_*`, `AWS_CA_BUNDLE`, and `GRPC_DEFAULT_SSL_ROOTS_FILE_PATH` overrides; stripped empty and relative segments from inherited `PATH`; validated `.bf/state/<loop>` confinement and permissions before passing `{{state}}` script args or `BF_STATE`; stripped ANSI/bidi/control/Unicode-Tag sequences across `bf read --format text`, `--format raw`, bundle `file` JSON, and `#anchor` section reads; made colored `--format text --max-bytes` ANSI-safe; and escaped loop `status` in `bf status` failure details.
- **Closed loop, index, and review edge cases**: fixed single-event `--dedupe` returning `emitted: 0`, hybrid new-loop event-cursor races, stale `schedule_last` key pruning, `bf watch` wake retries skipping manual-only failed loops, `DaemonStream` `stop_event` responsiveness and final-stdout exit drain via `select.poll`, `index_sync` single-fd `fstat` TOCTOU, short `os.pread` hydration via `pread_exact`, `bf review` skipping unreferenced excluded sources and `bf:///person:*` URIs, and `unbuilt_note_dirs` detecting `build_sig` schema drift.

## [v35.3.0](https://github.com/fmind/brain-framework/releases/tag/v35.3.0) - 2026-12-04

### Added

- **Streaming JSONL `incomplete` trailers and missed-item counts (`bf ingest`, `bf status`)**: `bf ingest` now accepts streaming JSONL batches ending with a standalone `{"incomplete": true | {"missed": N}}` trailer (in addition to single-object batch envelopes), propagates `incomplete_missed` into ingestion results, `records.ingested` events, `last_run`, and `bf status` degraded attention/detail lines while preserving existing snapshot records.
- **Calm human text output for `bf read` (`--format text`)**: `bf read` now supports `--format text` across notes, `#anchor` sections, memory records, and bundle attachments while honoring `--max-bytes` and `--no-color`.
- **Richer loop diagnostics (`bf run --dry-run`, `last_change`, `bf check`)**: `bf run --dry-run` now reports the resolved `window` (`start`/`end`), redacted `env_keys`, and any `missing_env_from` keys; loop state and `bf status --loops` now persist `last_change` on data-changing runs; and `bf check` now warns on unused `schemas/<name>.json` files (full scope) and retired `summary:` note frontmatter without `description:`.
- **Lower `bf review` staleness noise**: `bf review` now skips incoming `newer_evidence` matches from `person:`/`actor:` identity aliases, notes declaring `review_aliases: false` (added to the published `record` JSON Schema), and incoming memories from `search.exclude` sources across both the SQLite index and JSONL fallback paths while keeping direct citations intact.

### Fixed

- **Complete suspend/wake recovery for scheduled loops and daemons (`bf watch`, `bf run --failed`)**: `select_failed_loops()` now runs failed scheduled loops with `trigger="schedule"` (advancing `schedule_last` and `last_scheduled` so recovered loops clear `overdue` and do not double-run immediately), `bf watch` now wakes sleeping `DaemonStream` retry backoffs on `watch.wake` and resets backoff to `1s`, and transient tick errors right after wake preserve `wake_retry` instead of dropping the recovery pass.

## [v35.2.0](https://github.com/fmind/brain-framework/releases/tag/v35.2.0) - 2026-12-04

### Added

- **Public confined I/O and harness-agnostic loop runner helpers (`bf.safe_io` and `bf.runner`)**: added `bf.safe_io` (`parse_frontmatter`, `read_confined_bytes`, `read_confined_text`, `open_private_dir_fd`, `write_atomic_bytes`, `read_private_json`, `write_private_json`, `private_lock`) for safe symlink-free reads and atomic owner-only state persistence, and `bf.runner` (`parse_duration`, `parse_invocation_stdin`, `read_invocation_stdin`, `resolve_state_dir`, `render_prompt_template`, `ThreadStore`, `run_subprocess_bounded`) so brain agents and routines share standard `BF_*` invocation parsing, bounded subprocess capture, and private thread-state locking without duplicating boilerplate.

### Fixed

- **Trim long Markdown task items at word boundaries**: `_truncate_task_text()` in `bf.markdown_syntax` now preserves whole words when capping compiled task items at 512 characters (falling back to a hard slice only when no whitespace precedes the limit), avoiding mid-word chops in `bf review` and `_notes.jsonl`.
- **Default `memories/` writes to owner-only permissions and warn on loose `memories/*.forgotten` files**: `Store.write_atomic()` now defaults `memories/*` writes to `0600` files inside `0700` directories even when callers omit explicit modes, and `bf check` now emits a `memory` warning whenever a `memories/*.forgotten` file is not owned by the effective user or grants group/other permissions (`0600`).

## [v35.1.2](https://github.com/fmind/brain-framework/releases/tag/v35.1.2) - 2026-12-04

### Fixed

- **Recover failed cycle loops cleanly after laptop suspend/wake in `bf watch`**: `bf watch` now detects wall-clock versus monotonic sleep jumps (`>= 30s`), emits a `watch.wake` event (formatted as `wake` in live/text output), clears transient busy cooldowns, settles briefly (`15s`, interruptible on shutdown) so networking can reconnect, and drains one recovery pass across failed cycle loops honoring pool concurrency caps without infinite retry loops.

## [v35.1.1](https://github.com/fmind/brain-framework/releases/tag/v35.1.1) - 2026-12-04

### Fixed

- **Exclude `rel=related-to` navigation links from `bf review` `newer_evidence` staleness**: `bf review` now skips outgoing and incoming `rel=related-to` links across both the SQLite index path and the JSONL fallback so routine cross-navigation links do not cascade `newer_evidence` staleness, while `bf query --links-to` and `bf check` continue indexing and validating them; also documented `bf run --failed --dry-run` in `skills/bf/SKILL.md`.

## [v35.1.0](https://github.com/fmind/brain-framework/releases/tag/v35.1.0) - 2026-12-01

### Added

- **Recover failed cycle loops on demand (`bf run --failed`)**: executes enabled, unpaused, non-daemon failed cycle loops (excluding event-only loops, which already retry on short `10s..60s` event backoff) concurrently under per-loop locks so sensors clear immediately after auth or network recovery instead of waiting out exponential failure backoff.

### Changed

- **Lower `bf watch` idle CPU usage**: slowed default filesystem polling from `0.5s` to `2.0s` (`POLL_INTERVAL`) and idle live-table repaints from `1.0s` to `5.0s` (`_LIVE_REFRESH_SECS`) while keeping immediate `render_dirty` repaints on note, config, event, and loop updates.

## [v35.0.2](https://github.com/fmind/brain-framework/releases/tag/v35.0.2) - 2026-11-30

### Fixed

- **Fall back to `ingested_at` for future-dated memory records in `bf review`**: memory records carrying future `created` or `updated` timestamps (such as deadlines, upcoming events, model retirements, or domain expiries) now compare against `ingested_at` instead of permanently flagging citing notes as `newer_evidence`, while still flagging updates when a newer ingestion arrives and preserving today's date-only records across both the SQLite index path (via selective `os.pread` hydration with atomic `IndexStaleError`/`Error` fallback) and the JSONL scan fallback.
- **Allowlist `XDG_RUNTIME_DIR` in child loop environments and align `docs/loops.md`**: `bf` now inherits `XDG_RUNTIME_DIR` from the host environment alongside `XDG_{CONFIG,DATA,CACHE,STATE}_HOME` (while keeping `XDG_*` blocked in `bf.yaml` `env:`/`env_from:` and `.env`), so collectors using RAM-backed runtime temp directories no longer fall back to `/tmp`; updated the structured stderr log example in `docs/loops.md` from `"msg"` to `"message"`.

## [v35.0.1](https://github.com/fmind/brain-framework/releases/tag/v35.0.1) - 2026-11-30

### Fixed

- **Allow mixed-case environment variable names (`^[A-Za-z_][A-Za-z0-9_]*$`) and `PYTHONDONTWRITEBYTECODE`**: `bf.yaml` `env:`, `loops.<name>.env_from:`, `.env`, and `bf.schema.json` now accept valid mixed-case identifiers (such as Terraform's `TF_TOKEN_terraform_example_net`) and explicitly permit `PYTHONDONTWRITEBYTECODE` while keeping all other `PYTHON*` and protected keys blocked.
- **Allow tracked non-private dotfile links in same-brain notes**: replaced blanket dot-segment rejection in `refs.is_allowed_link_path()` with a targeted private-dotfile blocklist (`.bf`, `.git`, `.env`/`.env.*` except `.env.{example,sample,template}`, `.private*`, `*.local*`, and key/secret files) so links to tracked config and harness files (`.env.example`, `.vale.ini`, `.agents/`, `.github/`) validate cleanly while cross-brain links and authored note discovery remain dot-segment-free.

## [v35.0.0](https://github.com/fmind/brain-framework/releases/tag/v35.0.0) - 2026-11-29

A major release bumping the brain format to `version: 20` with explicit loop `mode: cycle | daemon`, scoped `bf check --only`, unified `bf status --loops` `reasons`, and `bf emit` `mode`, alongside read-only `bf state show LOOP`, private `0700`/`0600` `memories/` permissions, offline `jsonschema-rs` validation, OpenSpec behavioral contracts, and a streamlined single-brain example and documentation suite. Authored Markdown notes and JSONL memories remain compatible without rebuilding; follow the short upgrade steps below.

### Breaking changes

- **Brain format bumped to `version: 20`: explicit loop `mode: cycle | daemon`, scoped `bf check --only`, unified loop `reasons`, and `bf emit` `mode`.**
  - **`bf.yaml` loop lifecycle (`mode: cycle | daemon`)**: replaced `when: daemon` with explicit `mode: daemon` (default `cycle`), keeping `when:` strictly for cycle triggers and forbidding `when:`, `window:`, `ingest:`, `timeout:`, and `pool:` on daemon loops with localized `property is forbidden` schema diagnostics.
  - **Scoped validation (`bf check --only`)**: replaced `--notes` and `"notes_only"` JSON boolean with `--only config|loops|notes|memories`, `"scope": "all" | "config" | "loops" | "notes" | "memories"`, nullable skipped `counts`, and lazy `.forgotten` loading on `--only notes`.
  - **Unified status health & emit mode**: replaced scattered `crashed`, `degraded`, and `overdue` booleans on `bf status --loops` with an ordered `"reasons": [...]` list (`failed`, `crashed`, `events_missed`, `degraded`, `overdue`; omitted when healthy, paused, or disabled) matching `attention[].reason` and `bf review`; replaced `"scheduled": true` on `bf emit` JSON output with `"mode": "event" | "timer"`.
  - **Manual upgrade from `v34.x`**: in `bf.yaml`, update `version: 19` to `version: 20` and change any `when: daemon` loop entry to `mode: daemon`; update scripts or CI invoking `bf check --notes` to `bf check --only notes`, and update JSON consumers reading `notes_only`, `scheduled`, or loop `crashed`/`degraded`/`overdue` booleans to `scope`, `mode`, and `reasons`; then run `bf check`.

### Added

- **Read-only single-loop checkpoint inspection (`bf state show LOOP`).** Inspect any loop declared in `bf.yaml` (enabled, disabled, or daemon) in O(1) via a single confined read of `.bf/state/<loop>.json` without mutating disk or scanning notes, memories, events, or logs. Returns normalized checkpoint JSON (`ok`, `brain`, `loop`, `exists`, `state` with `last_success`, `last_end`, `last_run`, and live `paused` / `paused_until`), deterministic `"exists": false` idle defaults when absent, exit `2` on invalid or unknown loop names (before brain I/O for invalid syntax), and fail-closed exit `1` on corrupt, non-object, oversized, or unsafe state files.
- **Behavioral OpenSpec contracts (`openspec/specs/`).** Added 11 concise `SHALL`/`MUST` technical domain specifications validated strictly in `mise run check:specs`.

### Fixed

- **Enforce private `0700`/`0600` permissions on `memories/`.** `bf init`, `bf build`, and `bf ingest` now create `memories/` with mode `0700` and write `memories/*.jsonl` files atomically with mode `0600`, aligning new and rewritten memory files with private `logs/` and `.bf/` permissions (pre-existing `0755` folders stay readable; run `chmod 700 memories && chmod 600 memories/*.jsonl` to tighten existing files immediately).

### Changed

- **Offline `jsonschema-rs` validation, streamlined docs, and single runnable `examples/brain/`.** Replaced `jsonschema` with `jsonschema-rs` (strictly offline with linear regex size bounds and secret masking), reorganized large internal `src/bf/` modules into focused helpers, added dedicated `docs/loops.md` and `docs/security.md` guides, and consolidated repo examples into one offline `examples/brain/`.

## [v34.1.0](https://github.com/fmind/brain-framework/releases/tag/v34.1.0) - 2026-11-28

A minor release adding a zero-`termios`, failure-first live status screen to `bf watch` and read-only `bf status --watch`, a reproducible terminal demo in `README.md`, grouped Core/Automation CLI help and progressive onboarding docs, a per-loop lock-probe contention fix, and internal runtime deduplication. The brain format (`version: 19`), `bf.yaml`, published JSON Schemas, and existing JSON/JSONL CLI outputs are unchanged; no upgrade step is needed from `v34.0.2`.

### Added

- **Non-interactive failure-first live status screen (`bf watch --format live` and `bf status --watch`).** `bf watch --format auto` now renders an in-place, zero-`termios` ANSI status screen on interactive TTYs (explicitly selectable via `--format live`, keeping `--format text` scrolling and `--format jsonl` for pipes/`systemd`/`launchd`), pairing the loop table with a compact 5-line recent activity tail; read-only `bf status --watch [SECONDS]` provides the same live table view on Linux and macOS without external `watch`. Loops sort with failures and attention states pinned first (`failed` → `crashed` → `lagging` → `degraded` → `overdue` → `running` → `ok` → `paused` → `stopped` → `idle`, newest/most-failing first), with native terminal copy-paste and muted `\033[90m` ANSI styling (meeting WCAG AA contrast in `docs/assets/theme.tape`).
- **Reproducible VHS terminal demo in `README.md`.** Added `docs/assets/demo.tape`, `docs/assets/theme.tape`, and `docs/assets/demo.gif` showing offline BM25 `bf query`, `--links-to` backlinks, `bf ingest` + `bf review` staleness detection, and failure-first live `bf watch`.

### Fixed

- **Eliminate lock-probe contention race on per-loop locks.** `execute_one_loop()` (`loop_lock(..., wait=0.05)`) and `storage.try_unlink_loop_lock()` now retry briefly on transient `BlockingIOError` so concurrent read-only `LOCK_SH` probes (`bf status` on crashed `"running"` loops or `bf state prune --dry-run`) never trigger spurious `BusyError` failures or skip orphan lock cleanup.

### Changed

- **Grouped `bf --help` and progressive onboarding docs.** Organized `bf --help` into Core (`init`, `build`, `query`, `read`, `review`, `check`, `status`, `schema`) and Automation (`ingest`, `run`, `watch`, `emit`, `events`, `pause`, `resume`, `state`) tiers, added a two-tier progression table to `README.md` and `docs/index.md`, and added a cross-repo coding-harness snippet to `README.md`.
- **Internal runtime deduplication and hot-path tightening.** Reused `loops.DueSnapshot` across `watch.run_ticks` -> `watch.next_due_delay` and stat-cached `_watched_state_names` pause checks, scoped daemon `.env` hot-reload hashes to each daemon's `env_from:` keys, replaced `markdown.extract_section` with single-pass `markdown.compile_note_section` on `bf read <note>#<anchor>`, combined `index.sync_source_delta` with `meta_updates` in `engine.build`, unified `state.py` dry-run event/timer planning and `config.normalize_brain_script`, removed the redundant `PemFilter` in `state.make_stderr_logger`, and tightened `cli.py` argument validation helpers.

## [v34.0.2](https://github.com/fmind/brain-framework/releases/tag/v34.0.2) - 2026-11-27

A patch release fixing manual `bf run` clearing of `pending_events_missed`, simplifying internal runtime helpers, correcting operations runbooks and contract docs, and adding `npx skills` installation for `/bf`. The brain format (`version: 19`), `bf.yaml`, published JSON Schemas, and CLI outputs are unchanged; no migration is needed from `v34.0.1`.

### Fixed

- **Clear `pending_events_missed` on successful manual `bf run`.** Manual `bf run <loop>` now forwards stored `pending_events_missed` via `BF_EVENTS_MISSED` (preserving it if the run fails and clearing it on exit `0`) so event-only loops no longer stay stuck in `ATTENTION` after a manual catch-up run.
- **Documentation, runbook, and skill-install parity.** Corrected the `ingest:`/`timeout:` guidance in `docs/operations.md`, `docs/reference.md`, `skills/bf/SKILL.md`, and starter `AGENTS.md` to match `bf.schema.json` (`ingest:` is explicit when ingesting `stdout` records and forbidden with `emit:`/`when: daemon`; `timeout:` defaults to `5m`), fixed the FTS5 cache-rebuild runbook verification (`index: stale` in `bf status --format text`) and prune backup step (`.bf/state/<loop>.json`), documented `v34.0.1` tracked non-private repo links in `docs/authoring.md`, added a concise comparison table to `docs/index.md`, documented `npx skills add fmind/brain-framework --skill bf` (with a `curl` fallback) in `README.md` and `docs/getting-started.md`, and marked `.agents/skills/bf-contribute/SKILL.md` as `metadata.internal: true` so end-user skill discovery lists only `/bf`.

### Changed

- **Internal cleanup & deduplication across runtime modules.** Removed the unreachable `is_self_bf` env-scrub loop in `proc.py` and redundant second full-record sanitize walk in `records.py`, unified multi-line PEM redaction (`models.PemFilter`), `stale_after` validation (`models.validate_stale_after`), local URI stripping and case-insensitive `urn:` alias expansion (`refs.strip_local_uri`, `refs.alias_variants`), query clause tokenization (`index.parse_query_clauses`), backoff jitter, loop state updates, and CLI `--data` parsing.

## [v34.0.1](https://github.com/fmind/brain-framework/releases/tag/v34.0.1) - 2026-11-25

A patch release restoring same-brain Markdown and `bf:///` links from authored notes to tracked non-private repository files (such as `../README.md`, `../AGENTS.md`, `../skills/*/SKILL.md`, and `bf:///bf.yaml`) while keeping `bf read`, ingested memory records, and cross-brain links strictly confined to configured note directories. The brain format (`version: 19`), `bf.yaml`, published JSON Schemas, and CLI outputs are unchanged; no migration is needed from `v34.0.0`.

### Fixed

- **Allow tracked non-private brain-file links in authored notes while tightening `bf read` and cross-brain confinement.** Separated `refs.is_allowed_link_path()` (dot-segment-free brain files outside `logs/`, `memories/`, and `usages/`, respecting custom `notes:` folders) from `refs.is_allowed_note_path()` (strictly inside configured `note_dirs` with a `/` separator, closing bare-directory `<note_dir>.md` expansion in `bf read`), and blocked case-variant private roots (`Logs/`, `Memories/`, `usages/`, `Usages/`) on cross-brain `bf://` links.

## [v34.0.0](https://github.com/fmind/brain-framework/releases/tag/v34.0.0) - 2026-11-25

A major release bumping the brain format to `version: 19` to unify all records in `memories/`, add a strictly disposable offset-indexed stdlib SQLite FTS5 cache (`.bf/cache/index.sqlite3`) for instant ranked BM25 retrieval and `--links-to` backlinks, remove hidden loop magic in favor of explicit `ingest:`/`timeout:` and per-loop `env_from:` secret allowlists, add always-on multi-assistant orchestration (`concurrency:` pools, `debounce:`, delayed `bf emit --in|--at`, `bf pause`/`bf resume`, `bf events`), and trim the runtime to 3 minimal dependencies (`jsonschema`, `markdown-it-py`, `pyyaml`, Python 3.12+). Authored Markdown notes remain compatible once rebuilt; back up your brain before upgrading and follow the manual upgrade steps below.

### Breaking changes

- **Brain format bumped to `version: 19`: lean offset-indexed SQLite FTS5 cache, unified `memories/` store, zero-magic `bf.yaml`, stdlib polling watcher, and clean `.bf/` layout.**
  - **Offset-indexed SQLite FTS5 cache (`.bf/cache/index.sqlite3`) & `search.exclude:`**: `bf build` and `bf ingest` maintain a strictly disposable, contentless offset-indexed SQLite FTS5 + ref/alias/link cache under `.bf/cache/index.sqlite3` (hydrating top-K hits via `os.pread` from canonical JSONL instead of duplicating `raw_json` or body text). `bf query` executes ranked BM25 full-text search (accent-folded `unicode61`, `2.5x` note boost, matching title/description/tags/aliases/ref/text) + structured flags (`--kind`, `--scope`, `--type`, `--status`, `--tag`, `--since`, `--links-to`, `--exclude`, `--all-sources`, `--all`, `--format json|jsonl|text`), opening `.bf/cache/index.sqlite3` strictly read-only (`mode=ro`, rejecting WAL headers, sidecars, and triggers/views) with per-source JSONL fallback. `bf.yaml` adds `search.exclude:` to skip noisy bulk feeds on unscoped queries by default. Removed `rg`/`jq` subprocess wrappers (`--jq` removed from `bf query`; run `jq` directly on `memories/*.jsonl`).
  - **Unified `memories/` + optional domain schemas (no `schemas/record.json` override)**: retired the separate `usages/` bucket (`--to usages`, `kind: "usage"`, `ingest.target: usages`, starter `schemas/usages.json`); all domain and telemetry records live in `memories/<source>.jsonl`, and compiled Markdown notes live in `memories/_notes.jsonl`. Per-source `schemas/<source>.json` files are optional (bundled `record` runs unconditionally via fast native Python validation; `schemas/record.json` is reserved; use `--schema NAME` or `ingest.schema: NAME` to share one schema across partitioned sources). Reserved `clients` and `prompts` in `RESERVED_SOURCES`.
  - **Zero-magic `bf.yaml` (`version: 19`), per-loop `env_from:`, `.bf/state/` + `.bf/locks/`, and clean CLI contracts**: removed implicit `sensors/` auto-ingest, `ingest: false`, and `agents/` 15m default timeout magic (folder conventions locate scripts only when `run:` is omitted; declare `ingest:` and `timeout:` explicitly on cycle loops); removed top-level `env_from:` so every loop opts into host/`.env` credentials via its own `env_from:` (with `0600` `.env` overriding tracked `bf.yaml env:` values and expanded `GIT_*`/`XDG_*`/`NPM_CONFIG_*`/TLS/proxy/shell env blocklist); supported both flat triggers (`1h`, `"0 8 * * 0"`, `{event: ...}`) and optional per-trigger window objects (`{every|cron, backfill?, overlap?}`) with pure-Python `where:` predicates; moved runtime state & event bus to `.bf/state/` (`<loop>.json`, `<loop>/`, `events.jsonl`) and per-loop locks to `.bf/locks/loop-<name>.lock` alongside `.bf/{watch,write,corpus}.lock`; replaced `watchfiles` with a zero-dep stdlib `O_NOFOLLOW` polling watcher and dropped the interactive ANSI TUI (`bf watch --format tui` and TTY auto TUI; use `bf watch --format text` or `watch -n 2 bf status --format text`); made `bf status` exit `0` whenever readable (restoring `--check` to exit `1` on attention), replaced `orphaned_states` with structured `orphans: {states, dirs, logs}`, softened `overdue` grace windows, moved `--reset`/`--prune` into `bf state [--brain PATH] reset|prune`, unified `bf emit --dry-run` response shape, renamed `bf status --all` -> `--loops` and `bf read --raw` -> `--format raw`, and fixed brain discovery to `--brain > BF_BRAIN > enclosing bf.yaml > ~/brain` (dropping `BRAIN_LOCATION`).
  - **Lean 3-dependency runtime stack & repo layout**: replaced `Python-Markdown` with `markdown-it-py`, replaced `croniter` with stdlib `bf.cron`, replaced `watchfiles` with stdlib polling (`3` minimal runtime deps: `jsonschema`, `markdown-it-py`, `pyyaml`, Python `>=3.12`; no native `watchfiles` watcher), inlined `src/bf/guides/` into `docs/*.md`, and moved the `/bf` skill to top-level `skills/bf/SKILL.md`.
  - **Manual upgrade steps from `version: 18`**: back up your brain; bump `bf.yaml` to `version: 19`; remove `defaults:`, remove `ingest: false` and `ingest.target: usages`, add explicit `ingest:` on cycle loops that ingest records (and `timeout: 15m` for long cycle agent runs, omitting `ingest:`/`timeout:` on `when: daemon` loops and `ingest:` on `emit:` loops), add per-loop `env_from:` for any host/`.env` secrets loops need, flatten `when:` triggers (`{event: {kind, source, filter}}` -> `{event: {kind, source, where}}` or `{event: "<kind>"}`; optional `{every|cron, backfill?, overlap?}` objects stay supported), and optionally add `search: {exclude: [...]}` for noisy bulk feeds; migrate `usages/*.jsonl` into `memories/` by rewriting `"kind":"usage"` to `"kind":"memory"` (for example `jq -c '.kind = "memory"' usages/<src>.jsonl > memories/<src>.jsonl`) or re-ingesting with `bf ingest <src> --schema usages`, move any `usages/*.forgotten` to `memories/`, and remove `/usages/*` and `!/usages/*.forgotten` from `.gitignore`; remove empty `{"type":"object"}` stubs and any `schemas/record.json`; replace `BRAIN_LOCATION` with `BF_BRAIN`; update scripts reading `stdin` JSON context to read `BF_*` env + JSONL events on `stdin`; update callers from `bf status` (when expecting exit `1` on attention), `bf status --all`, `bf read --raw`, `bf query --jq`, `bf watch --format tui`, and `bf run --reset/--prune` to `bf status --check`, `bf status --loops`, `bf read --format raw`, `jq ... memories/*.jsonl`, `bf watch --format text` / `watch -n 2 bf status --format text`, and `bf state reset|prune`; remove stale `memories/<note_dir>.jsonl`, old `logs/events.jsonl`, and `.bf/`; then run `bf build && bf check`.

### Added

- **Always-on multi-assistant orchestration primitives (`concurrency:` pools, `debounce:`, delayed `bf emit --in|--at`, `bf pause`/`bf resume`, `bf events`, and event-bus hardening).**
  - **Named concurrency pools & event priority**: `bf.yaml` `concurrency:` now accepts either an integer (`1..32`) or a named pool map (`{default: 4, agents: 2, interactive: 2}`), with per-loop `pool:` validated against declared pools and event-triggered loops always prioritized ahead of periodic schedules in both `bf watch` and `bf run --due`.
  - **Delayed self-wakeups & trailing-edge `debounce:`**: `bf emit KIND --in DURATION | --at ISO` schedules durable delayed events in `.bf/state/timers.jsonl` (promoted atomically by `bf watch` and `bf run --due`), and `EventTrigger` supports `debounce:` (`1s..1h`, capped at `4x debounce`) to coalesce bursty sensor or chat events.
  - **Live runtime control & event inspection**: added `bf pause [LOOP ...] [--all] [--for DURATION]` and `bf resume` (muting cycle loops and stopping/restarting daemons live without editing `bf.yaml`), plus strictly read-only `bf events [--since SEQ] [--kind ...] [--source ...] [--timers] [--format json|jsonl|text]`.
  - **High-scale event bus & isolation**: raised `.bf/state/events.jsonl` retention to `10,000` events (`16 MiB` compaction threshold), exposed bounded `added_refs`/`updated_refs` on `records.ingested`, decoupled `logs.lock` from `write.lock`, isolated schedule failure backoff from event triggers (preventing overnight schedule errors from blocking interactive messages), and surfaced `events_missed` (plus `BF_EVENTS_MISSED`), `dead_lettered`, `pending_timers`, and `paused` in `bf status`.
- **`bf query --links-to TARGET`, `bf.yaml search.exclude` + `--all-sources`, incremental `bf build` (`--dry-run`), crashed-daemon detection, `bf status --loops` counters, and soft scale warnings.** Added first-class backlink search (`bf query --links-to`), configurable default source exclusions (`search.exclude:` + `--all-sources`), incremental note reuse by `(ref, sha256)`, `loop-*.lock` liveness detection for crashed `"running"` daemons/loops, `event_seq`/`runs`/`failures` in `bf status --loops`, degraded/overdue attention surfacing, and soft JSONL scale warnings (`> 20,000` records or `> 64 MiB`).

### Fixed

- **Security, durability, parser, and CLI hardening across the entire stack.** Fixed `drain_tail()` oversized-line boundary secret leak; decoupled canonical JSONL writes & events from best-effort SQLite cache sync; hardened SQLite `open_readonly` against WAL `-shm` creation, sidecar symlinks, triggers/views, and `SQLITE_BUSY` false-corruption unlinks; prevented `bf state prune` from unlinking active `flock` lockfiles; fixed `validate_core_record` vs `RECORD_SCHEMA` parity (`null`/non-string `kind`, `links[].kind`, strict ISO timestamps, URL netloc); fixed `bf.cron` `mon-sun`/`fri-sun`/`7-7` day-of-week ranges; fixed `markdown.py` inline-code false tasks, loose-task `{: ...}` attributes, heading-link section attribution, and `O(N)` footnote extraction; fixed `unbuilt_note_dirs(fast=True)` `mv` rename detection; held loop watermarks on `incomplete=True` batches; fixed `bf watch` `BusyError` busy-spin; fixed `bf query --since` date-vs-timestamp filtering, `bf read --max-bytes` preserving `record`, `bf read <alias>#anchor`, multi-loop `bf run` partial failures, `bf state --brain PATH`, unreferenced sibling `brains:` warnings in `bf check`, and Office `.docx`/`.pptx`/`.xlsx` memory bounds in `examples/sensors/local-documents.py`.

### Changed

- **Cleaner acyclic module architecture (`yaml_io.py`, `cron.py`, `refs.py`, `state.py`, `index.py`, `render.py`) and faster hot paths.** Dropped `watchfiles`, `croniter`, `python-dateutil`, and `tzdata`, added native Python `validate_core_record()` (~50x faster `bf check` core validation), single-pass YAML 1.2 loading, offset-indexed `os.pread` `bf query`/`read`, and updated `scripts/benchmark_scale.py`, `scripts/test_package.py`, and `.github/workflows/security.yml` (covering Python 3.12, 3.14, and 3.15).

## Earlier releases (pre-v34.0.0)

Releases prior to `v34.0.0` (including the legacy Go/FKF era) are archived in [GitHub Releases](https://github.com/fmind/brain-framework/releases) and Git history (`git log v33.2.1`).
