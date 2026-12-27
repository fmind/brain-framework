# AGENTS.md

Brain Framework (`bf`) lets humans and AI coding agents build a personal or team second brain from plain files they own forever.

Think of it as the **WSGI/ASGI for knowledge brains**: a small, hackable core of primitives replacing proprietary memory platforms without lock-in.

## Principles

### Core design

- **Plain files, disposable caches**: Keep human-owned files as the sole source of truth with explicit contracts and strong defaults.
- **Rebuildable indexes**: Keep every SQLite index or cache disposable and rebuildable.
- **Primitives, not integrations**: Ship zero built-in inference, provider SDKs, protocol servers, or SaaS connectors.
- **UNIX composability**: Favor structured `stdin`/`stdout`/`stderr` streams and standard CLI composition over monolithic features.
- **Small, minimal core**: Keep code readable, acyclic, and light on runtime dependencies (`CGO_ENABLED=0` static Go binary).
- **Favor plain CLI workflows**: Prefer simple CLI commands over heavy background machinery.

### Trust boundaries

- **Read-only retrieval**: Keep retrieval strictly read-only.
- **Confine filesystem access**: Restrict access to the brain root via `os.Root` and `O_NOFOLLOW` with private internal state.
- **Least privilege**: Isolate secrets with least privilege and require explicit opt-in for cross-brain access.

## Commands

- **Focused test**: `go test -race -count=1 ./internal/<pkg>`
- **Full test gate**: `mise run test` runs `-race -shuffle=on` and verifies `claims/` drift via `go-claims` in one pass.
- **Coverage gate**: `mise run coverage` runs merged unit and black-box `GOCOVERDIR` coverage via `internal/covcheck` (`>= 80%` total and `>= 70%` per package).
- **Living specs**: `mise run claims`
- **Format**: `mise run format`
- **Benchmarks**: `mise run bench` (2k and 10k synthetic disk corpora via `cmd/bf-bench`).
- **Full gate**: `mise run all` runs offline checks, tests, `claims/` drift, coverage, and build.
- **Online audit**: `mise run vuln` scans locked dependencies online.
- **List tasks**: `mise tasks`

## Layout

- **`cmd/bf/` and `cmd/bf-bench/`**: Static CLI entrypoint and synthetic scale benchmark command.
- **`internal/`**: Core Go packages (`model`, `fsx`, `cronexpr`, `config`, `markdown`, `index`, `records`, `retrieve`, `state`, `schedule`, `runtime`, `render`, `tui`, `cli`).
- **`safeio/` and `loopstate/`**: Exported shared primitives for confined file I/O, strict YAML 1.2, bounded subprocesses, loop decisions, seen refs, and thread origins.
- **`claim_*_test.go` and `claims/`**: Root black-box `go-claims` acceptance specs using synthetic fixtures and committed spec artifacts.
- **`docs/` and `skills/`**: User guides, JSON Schemas (`docs/{bf,record,eval}.schema.json` pinned for `version: 26`), and the self-contained `/bf` skill (`skills/bf/SKILL.md`).
- **`plugin.json` and `examples/brain/`**: Agent Plugins 1.0 manifest and single runnable offline example brain.
- **`.agents/skills/`**: Repo-local maintainer workflows (`release`).
- **Shared policies**: Contribution, conduct, and security defaults inherit from `fmind/.github`.
