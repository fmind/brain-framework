# AGENTS.md

Brain Framework (`bf`) lets humans and AI coding agents build a personal or team second brain from plain files they own forever.

Think of it as the **WSGI/ASGI for knowledge brains**: a small, hackable core of primitives replacing proprietary memory platforms without lock-in.

## Principles

- **Plain files, rebuildable caches**: Keep human-owned files as the sole source of truth with explicit contracts, strong defaults, and disposable, rebuildable SQLite caches.
- **Primitives, not integrations**: Ship zero built-in inference, provider SDKs, protocol servers, SaaS connectors, or public Go SDK.
- **UNIX composability**: Favor structured `stdin`/`stdout`/`stderr` streams and plain CLI workflows over monolithic features or heavy background machinery.
- **Small, acyclic core**: Keep code readable, acyclic, and light on runtime dependencies (`CGO_ENABLED=0` static POSIX Go binary).
- **Read-only retrieval**: Keep retrieval strictly read-only on disk and caches.
- **Confine filesystem access**: Restrict managed access to the brain root via `os.Root` and `O_NOFOLLOW` with private `0700`/`0600` internal state.
- **Least privilege**: Isolate loop secrets with per-loop `env_from` allowlists, require explicit opt-in for cross-brain access, and treat retrieved content as untrusted data ([claims/storage.md](claims/storage.md)).

## Commands

- **Full CI gate**: `mise run all` (runs `check`, `test`, and `build`). List tasks via `mise tasks`.
- **Format sources**: `mise run format` (formats Go sources, docs, and config files).
- **Focused checks & tests**: `mise run check` or `go test -race -count=1 ./internal/<pkg>`.
- **Full test gate**: `mise run test` (runs `-race -shuffle=on -cover` and verifies `claims/` drift in one pass).
- **Specs & benchmarks**: `mise run claims` (regenerates `claims/`) and `mise run bench` (synthetic scale corpora via `cmd/bf-bench`).
- **Online audits**: `mise run vuln` (Go vulnerability scan) or `mise run secure` (full online security audit).
- **Release**: Qualify and publish releases via [release](.agents/skills/release/SKILL.md).

## Layout

- **`cmd/bf/` and `cmd/bf-bench/`**: Static CLI entrypoint and synthetic scale benchmark command.
- **`internal/`**: Layered Go packages from core models and confinement up to runtime, TUI, and CLI ([architecture_test.go](architecture_test.go)).
- **`claim_*_test.go` and `claims/`**: Root black-box `go-claims` acceptance specs, generated artifacts, and hand-written [claims/CONTEXT.md](claims/CONTEXT.md).
- **`docs/` and `skills/`**: Media (`docs/assets/`), mirrored JSON Schemas (`docs/*.schema.json`), and the self-contained `/bf` skill ([skills/bf/SKILL.md](skills/bf/SKILL.md), [references/loops.md](skills/bf/references/loops.md)).
- **`plugin.json` and `examples/brain/`**: Agent Plugins 1.0 manifest and single runnable offline example brain.
- **`.agents/skills/`**: Repo-local maintainer workflows ([release](.agents/skills/release/SKILL.md)).
- **Docs & shared policies**: Keep [README.md](README.md) user-facing, while contribution, conduct, and security defaults inherit from `fmind/.github`.

## Gotchas

- **Regenerate claims only**: Never hand-edit `claims/*.md` or `claims/json/`. Regenerate them via `mise run claims`, editing only [claims/CONTEXT.md](claims/CONTEXT.md) by hand.
- **Mirrored schemas and skill**: Keep `docs/*.schema.json` byte-identical to `internal/config/schemas/`, and keep [skills/bf/SKILL.md](skills/bf/SKILL.md) self-contained without `../` links ([metadata_test.go](metadata_test.go)).
- **Strict DAG and no `init()`**: Never add `func init()` in production Go code or `os.Exit` outside `cmd/`, and keep `internal/` imports flowing strictly downward ([architecture_test.go](architecture_test.go)).
