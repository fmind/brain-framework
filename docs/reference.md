# Reference

Contract lookup for Brain Framework (`bf` v45, Go `1.27`), `bf.yaml` (`version: 27`), CLI commands, exit codes, runtime layout, and published JSON Schemas. Run `bf <command> --help` for full option descriptions on any command.

- **Brain discovery & views**: `--brain PATH` -> nearest enclosing `bf.yaml` -> `BF_BRAIN` -> `~/brain` (when `BF_VIEW` and `BF_BRAIN` are both set, resolution locks to `BF_BRAIN`). Global flags (`--brain`, `--json`, `--view`, `--color`, `--no-color`) work before or after subcommands (note `-C` belongs to `bf read --context`). Optional `--view NAME` / `BF_VIEW` activates a declarative read-only allowlist view across `status`, `review`, `query`, and `read`, failing closed on other commands or conflicting overrides.
- **Output streams & errors**: Commands default to compact plain text. Global `--json` emits structured JSON envelopes (pretty on a TTY when `TERM != "dumb"`, compact when piped or `TERM=dumb`). Streaming commands (`query`, `events`, `logs`, `watch`) accept `--jsonl`, `read` accepts `--raw`, and `watch` accepts `--no-tui`. Report commands (`build`, `check`, `doctor`, `eval`, `review`, `run`, batch `read`) emit `{"ok": true|false, ...}` under `--json` and exit `0`/`1`. Pre-report errors leave `stdout` empty and emit `{"error_code","message","hint"?}` on `stderr` under `--json`, or single-line `bf: <sanitized>` plus optional `hint:` otherwise. Color controls support `--color=auto|always|never`, `--no-color`, `NO_COLOR`, `FORCE_COLOR`, `CLICOLOR_FORCE`, `CLICOLOR=0`, `TERM=dumb`, and TTY checks.

## CLI commands {#cli-commands}

`bf` ships 21 commands plus `completion`, `--version`, and `--help`.

### Read-only commands (never mutate disk)

| Command                        | Purpose                                                                              | Key flags                                                                                                                                                                                                |
| :----------------------------- | :----------------------------------------------------------------------------------- | :------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `bf --version`                 | Print installed binary version                                                       |                                                                                                                                                                                                          |
| `bf status`                    | Health overview, counts, `watch_running`, unbuilt notes, orphans, and loops          | `--loops`, `--failed`, `--pool POOL`, `-v/--verbose`, `--group GROUP`, `--min-failures N`, `--failure-grace DUR`, `--every DUR` (TTY cockpit)                                                            |
| `bf review [REF...]`           | Stale notes (`newer_evidence`, `due`, `future_updated`) and open/due tasks           | `--due [WINDOW]` (bare defaults to `30d`), `-n/--limit N` (20), `--all`                                                                                                                                  |
| `bf query [QUERY]`             | Ranked BM25 search, structured filters, backlinks, and outgoing links                | `--kind`, `-s/--scope` (repeatable), `--type`, `--status`, `--tag`, `--since`, `--until`, `--links-to`, `--links-from`, `--exclude`, `--all-sources`, `--all-statuses`, `-n/--limit`, `--all`, `--jsonl` |
| `bf read TARGET [TARGET ...]`  | Read notes, `#anchor` sections, `source:id`, aliases, bundle files, or sibling paths | `--raw`, `--meta`, `--outline`, `--shallow`, `--full` (requires `--json`), `--no-urls`, `--link-ids`, `--links SPEC`, `--match QUERY`, `-C/--context N`, `--max-bytes N`, `--budget N`                   |
| `bf check`                     | Validate `bf.yaml`, schemas, note sync, `memories/`, loops, and links                | `--only config\|loops\|notes\|memories`, `--citations`, `--max-section-lines N`, `--max-section-bytes N`, `--strict` (advisories stay non-fatal)                                                         |
| `bf doctor`                    | Unified read-only audit across status, check, orphans, and optional evals            | `--min-failures N`, `--failure-grace DUR`, `--strict`, `--citations`, `--max-section-lines N`, `--max-section-bytes N`, `--eval`, `--eval-file FILE`, `--baseline PATH`, `--allow-missing-memories`      |
| `bf eval [FILE]`               | Run deterministic in-process retrieval evals (`evals/cases.yaml`)                    | `--allow-missing-memories`, `--baseline PATH`, `--update-baseline`, `-v/--verbose`                                                                                                                       |
| `bf events`                    | Inspect `.bf/state/events.jsonl`                                                     | `--since SEQ`, `--kind`, `--exclude-kind`, `--include-internal`, `--source`, `-n/--limit N` (20), `--all`, `--jsonl`                                                                                     |
| `bf logs [LOOP]`               | Inspect recent redacted entries from `logs/<loop>.jsonl` (or all loops)              | `--errors`, `--run ID`, `--since DUR\|ISO`, `-n/--limit N` (20), `--all`, `--jsonl`                                                                                                                      |
| `bf state show LOOP`           | Inspect one loop's resolved config and `.bf/state/loops/<loop>.json` checkpoint      |                                                                                                                                                                                                          |
| `bf schema [bf\|record\|eval]` | Print bundled Draft 2020-12 JSON Schemas (no brain required)                         |                                                                                                                                                                                                          |

### Write and execution commands

| Command                    | Purpose                                                                                                       | Key flags                                                                                                 |
| :------------------------- | :------------------------------------------------------------------------------------------------------------ | :-------------------------------------------------------------------------------------------------------- |
| `bf init PATH`             | Scaffold a `version: 27` brain, starter note schemas, and cache                                               | `--name NAME`, `--description TEXT`                                                                       |
| `bf build`                 | Incrementally compile Markdown notes into `memories/_notes.jsonl` and sync SQLite v8                          | `--dry-run`                                                                                               |
| `bf ingest SOURCE`         | Validate and atomically write `memories/<source>.jsonl`, emit `records.ingested`                              | `--file FILE`, `--mode upsert\|snapshot`, `--schema NAME`, `--allow-removal`, `--dry-run`                 |
| `bf export VIEW DEST`      | Export a declared `views.<name>` allowlist as a standalone scrubbed, indexed brain (strips out-of-view links) | `--force`, `--dry-run`                                                                                    |
| `bf run [LOOP ...]`        | Execute named/glob, `--group`, `--all`, `--due` (events + schedules), or `--failed`                           | `--group GROUP`, `--all`, `--due`, `--failed`, `--dry-run`, `-- EXTRA_ARGS...`                            |
| `bf watch`                 | Supervise daemons, `fsnotify` rebuilds, and pooled cycle loops                                                | `--no-tui`, `--jsonl` (TTY defaults to read-only TUI cockpit, piped or `--no-tui` defaults to plain text) |
| `bf pause [LOOP...]`       | Mute cycle or daemon loops without editing `bf.yaml` (supports globs and `--all`)                             | `--for DURATION`, `--all`                                                                                 |
| `bf resume [LOOP...]`      | Unmute paused loops (supports globs and `--all`)                                                              | `--all`                                                                                                   |
| `bf emit KIND`             | Append a custom event to `.bf/state/events.jsonl`                                                             | `--source NAME`, `--data JSON`, `--dedupe` (default `true`), `--dry-run`                                  |
| `bf state reset [LOOP...]` | Reset loop state to idle anchored at `event_seq` (supports globs and `--all`)                                 | `--errors`, `--all`                                                                                       |
| `bf state prune`           | Delete orphaned state files, dirs, logs, and unlocked lock files                                              | `--dry-run`                                                                                               |
| `bf track seen LOOP`       | Inspect, check, or record seen references in `.bf/state/<loop>/seen.json`                                     | `--add REF`, `--hash HASH`, `--check REF`, `--ttl DUR`, `--dry-run`                                       |
| `bf track decide LOOP`     | Inspect, check, or record `ignore\|snooze\|done\|unignore` decisions                                          | `--action ACT`, `--key KEY`, `--ref REF`, `--until DUR\|ISO`, `--reason TEXT`, `--check KEY`, `--dry-run` |
| `bf track cooldown LOOP`   | Inspect, check, or stamp cooldown keys in `.bf/state/<loop>/cooldown.json`                                    | `--set KEY`, `--check KEY`, `--window DUR`, `--dry-run`                                                   |
| `bf completion SHELL`      | Print shell completion script (`bash`, `zsh`, `fish`)                                                         |                                                                                                           |

## Exit codes

| Code          | Meaning                                                                                                                       |
| :------------ | :---------------------------------------------------------------------------------------------------------------------------- |
| `0`           | Success (`"ok": true`, readable `bf status`, or `bf track ... --check` hit)                                                   |
| `1`           | Validation failure, `bf doctor` errors (or warnings under `--strict`), failed loop, corrupt/missing state, or lock contention |
| `2`           | Invalid flags, conflicting selectors, running a daemon via `bf run`, undeclared sibling path, or malformed syntax             |
| `3`           | Clean miss on `bf track seen\|decide\|cooldown --check` (state file valid, key not matched or expired)                        |
| `10`          | Loop-only: skipped cleanly (no failure, no `last_change`, cursor/schedule advanced, no ingest/emit)                           |
| `75`          | Loop-only (`EX_TEMPFAIL`): deferred transient error (holds watermarks/cursors, backs off, no `loop.failed`)                   |
| `130` / `143` | Interrupted by `SIGINT` (`130`) or `SIGTERM` (`143`)                                                                          |

## Brain layout {#brain-layout}

| Path                                 | Purpose                                                                                                                          | Notes                                                                    |
| :----------------------------------- | :------------------------------------------------------------------------------------------------------------------------------- | :----------------------------------------------------------------------- |
| `bf.yaml`                            | Declarative config (`version: 27`)                                                                                               | Tracked in Git (`1 MiB` limit)                                           |
| `concepts/`, `projects/`, `actions/` | Authored Markdown notes (`<slug>.md` or `<slug>/index.md` bundles)                                                               | Fixed 3x3 note folders, tracked in Git                                   |
| `schemas/`                           | Optional per-source domain JSON Schemas (`<source>.json`)                                                                        | `schemas/record.json` is reserved and rejected                           |
| `evals/`                             | Declarative retrieval cases (`cases.yaml`)                                                                                       | Tracked in Git                                                           |
| `memories/`                          | Canonical JSONL (`_notes.jsonl`, `<source>.jsonl`, `<source>.forgotten`)                                                         | Gitignored (`*.forgotten` trackable), `0700` dir, `0600` JSONL           |
| `logs/`                              | Redacted JSONL loop logs (`<loop>.jsonl`)                                                                                        | Private `0700` dir, `0600` files, gitignored, excluded from search/links |
| `.bf/`                               | Private `0700` runtime (`cache/index.sqlite3`, `state/loops/<loop>.json`, `state/<loop>/`, `state/events.jsonl`, `locks/*.lock`) | Gitignored. Only `.bf/cache/` is disposable                              |

## Authoring and retrieval contracts {#authoring-rules}

- **YAML 1.2 frontmatter**: Anchors and aliases are rejected. `on`, `off`, and `no` remain strings. Dates accept `YYYY-MM-DD` or ISO 8601 timestamps with timezone. Computed keys (`id`, `ref`, `source`, `kind`, `text`, `headings`, `tasks`, `sha256`, `ingested_at`) are rejected.
- **Headings, tasks, and links**: Parsed via `goldmark` CommonMark AST across ATX/Setext headings, checklist tasks (`- [ ]`/`- [x]`), and links normalized to `{to, kind, anchor, meta}` across `note`, `record`, `brain`, and `url`. On `bf ingest`, link `kind` is auto-inferred and `{to, rel}` normalizes into `meta.rel`.
- **Link confinement**: Prose links must be file-relative (no leading `/`, `bf://`, `{rel=...}`, or `?rel=...`). Cross-brain links stay strictly confined to declared sibling note folders (`concepts/`, `projects/`, `actions/`, excluding `actions/*/**/{inputs,outputs}`).
- **`bf read` envelopes**: Deduplicates `meta` extras in default `--json` (`record` is included only under `--full`) and includes top-level `brain` and `root` on all JSON envelopes. Supports `--meta`, `--outline`, `--shallow`, `--full`, `--no-urls`, `--link-ids`, `--links SPEC`, `--match QUERY` + `-C/--context N`, `--max-bytes N`, `--budget N`, and batch reads (up to `100` deduplicated targets).
- **Search cache (SQLite v8)**: `.bf/cache/index.sqlite3` uses pure-Go `modernc.org/sqlite` with `user_version = 8`, `sections` + `sections_fts` (authoritative section anchor attribution over raw Markdown slices for `level >= 2`), review graph columns (`title`, `updated`, `eff_ts`, `ingested_at`, `stale_after`, `review_aliases`, `note_tasks`) for SQLite-backed `bf review`, integer `rec_id`/`src_id` foreign keys on `tags`, `aliases`, `links`, `sections`, and `note_tasks` (`WITHOUT ROWID` on `tags`/`aliases`), partial `idx_records_kind` (`WHERE kind = 'note'`), `fts` (`content='', contentless_delete=1`, `unicode61 remove_diacritics 2`), `2.5x` note boost, and `pread` hydration. Strictly read-only (`?mode=ro`, rollback header `0x01 0x01`, zero sidecars, `PRAGMA trusted_schema = OFF`, `PRAGMA query_only = ON`) with streaming JSONL fallback.
- **Structured checks**: `bf check` emits `CheckIssue{kind, ref, message, hint}` lists for `errors`, `warnings`, and non-fatal `advisories` (scale advisories remain non-fatal under `--strict`).
- **Unified locks**: `.bf/locks/` holds `corpus.lock`, `watch.lock`, `events.lock`, `state-<name>.lock`, `loop-<name>.lock`, `log-<name>.lock`, `source-<src>.lock`, and `view-<viewName>.lock`.

## Loop environment, placeholders, and event predicates {#loop-environment-placeholders-and-event-predicates}

| Env var            | Placeholder | Value                                                                            |
| :----------------- | :---------- | :------------------------------------------------------------------------------- |
| `BF_BRAIN`         | `{{brain}}` | Absolute brain root path                                                         |
| `BF_LOOP`          | `{{loop}}`  | Loop name from `bf.yaml`                                                         |
| `BF_STATE`         | `{{state}}` | Loop state directory (`<brain>/.bf/state/<loop>`)                                |
| `BF_START`         | `{{start}}` | Inclusive UTC window start ISO timestamp                                         |
| `BF_END`           | `{{end}}`   | Exclusive UTC window end ISO timestamp                                           |
| `BF_TRIGGER`       | None        | Trigger kind (`manual`, `schedule`, `event`, `daemon`)                           |
| `BF_RUN`           | None        | Unique run ID (`<loop>-<epoch>-<hex>`)                                           |
| `BF_EVENTS_MISSED` | None        | Set only when compacted events were skipped while lagging                        |
| `BF_VIEW`          | None        | Set automatically when `loops.<name>.view` or `groups.<name>.view` is configured |
| `BF_SCHEDULE`      | None        | Fired schedule `name:` when configured                                           |
| `BF_CHANGED_REFS`  | None        | JSON array of added/updated refs from `records.ingested` (<=64 KiB)              |

Matched events arrive on `stdin` as JSONL. Placeholders expand only in `argv[1:]` (never in `argv[0]`).

- **`where:` operators**: Dot-path keys supporting exact scalar, `{in: [...]}`, `{exists: true|false}`, and `{prefix: "..."}`.
- **Built-in events**: `notes.built` (hidden from default `bf events` unless `--include-internal`), `records.ingested`, `loop.failed`, and `loop.succeeded` (emitted only when subscribed).
- **Group inheritance**: `groups.<name>:` supports `extends`, `run`, `debounce`, `pool`, `timeout`, `active_hours`, `ingest`, `window`, `view`, `env`, `env_from`, `require_network`, and `home`.
- **Source exclusivity**: A source name cannot be declared in both top-level `sources:` and `loops.<name>.ingest:`.

## Security and runtime rules {#security-and-runtime-rules}

- **Environment precedence**: Minimal host allowlist < `bf.yaml` `env:` < `groups.<group>.env:` < `loops.<name>.env:` < effective `env_from:` (host) < protected `BF_*`. Empty string `""` in `env:` unsets an inherited variable.
- **Blocked prefixes**: `BF_*`, `LD_*`, `DYLD_*`, `PYTHON*`, `UV_*`, `PIP_*`, `GIT_*`, `XDG_*`, `NPM_CONFIG_*`, `OPENSSL_*`.
- **Blocked keys**: Shell/locale (`PATH`, `HOME`, `TMPDIR`, `SHELL`, `LANG`, `LC_ALL`, `LOCPATH`, `ENV`, `FPATH`, `IFS`, `BASH_ENV`, `BASHOPTS`, `CDPATH`, `EXECIGNORE`, `GLOBIGNORE`, `SHELLOPTS`, `PS4`, `PROMPT_COMMAND`, `ZDOTDIR`), TLS/proxies (`SSL_CERT_FILE`, `SSL_CERT_DIR`, `SSLKEYLOGFILE`, `REQUESTS_CA_BUNDLE`, `CURL_CA_BUNDLE`, `CURL_HOME`, `AWS_CA_BUNDLE`, `GRPC_DEFAULT_SSL_ROOTS_FILE_PATH`, `NODE_EXTRA_CA_CERTS`, `NODE_TLS_REJECT_UNAUTHORIZED`, `HTTP_PROXY`, `HTTPS_PROXY`, `FTP_PROXY`, `ALL_PROXY`, `NO_PROXY`, lowercase variants, `HOSTALIASES`), runtimes (`VIRTUAL_ENV`, `NODE_OPTIONS`, `NODE_PATH`, `PERL5OPT`, `PERL5LIB`, `PERLLIB`, `RUBYOPT`, `RUBYLIB`, `JAVA_TOOL_OPTIONS`, `_JAVA_OPTIONS`, `JDK_JAVA_OPTIONS`, `CLASSPATH`), and loader/askpass (`SSH_ASKPASS`, `SUDO_ASKPASS`, `GCONV_PATH`, `GLIBC_TUNABLES`).
- **Process and filesystem isolation**: Literal `argv` inside isolated process groups (`Setpgid`). Direct `os.Root` + `O_NOFOLLOW` confinement with owner-UID checks across all managed paths, plus runtime executable permission and ownership validation on `bf run` and `bf watch` daemons.

## `bf.yaml` schema {#bf-yaml-schema}

Published at [`bf.schema.json`](bf.schema.json):

```yaml
# yaml-language-server: $schema=https://raw.githubusercontent.com/fmind/brain-framework/v45.0.0/docs/bf.schema.json
version: 27
name: my-brain
description: Short description for humans and AI agents.
brains:
  team-brain: ../team-brain
sources: {}
views: {}
check:
  citations: false
  max_section_lines: 100
  max_section_bytes: 8192
timezone: UTC
concurrency:
  default: 4
  agents: 2
watch:
  wake_settle: 15s
groups:
  agents:
    pool: agents
    timeout: 15m
    active_hours: "07:00-21:00"
    debounce: 10s
    env_from: [API_KEY]
    require_network: true
    home: isolated
env: {}
loops: {}
```

## Published JSON Schemas

- [`bf.schema.json`](bf.schema.json): `bf.yaml` configuration schema (`version: 27`).
- [`eval.schema.json`](eval.schema.json): `evals/cases.yaml` retrieval evaluation schema (`scopes:` for query filters and `target:` for `engine: read`).
- [`record.schema.json`](record.schema.json): Canonical record schema for `memories/_notes.jsonl` and `memories/<source>.jsonl`.
