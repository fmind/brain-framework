# AGENTS.md

Brain Framework (`bf`) lets humans and AI coding agents build a personal or team second brain from plain files they own forever. Think of it as the **WSGI/ASGI for knowledge brains**: a small, hackable core of primitives and conventions replacing proprietary memory and agent platforms without lock-in.

## Principles

- **Plain files, disposable caches**: Human-owned files are the sole source of truth with explicit contracts and strong defaults; any index or cache stays rebuildable.
- **Primitives, not integrations**: Ship zero built-in inference, provider SDKs, protocol servers, or SaaS connectors; users and agents compose workflows on top.
- **UNIX composability**: Favor structured `stdin`/`stdout`/`stderr` streams and composition with standard CLI tools and coding harnesses over monolithic features.
- **Small, minimal core**: Keep code readable, acyclic, and light on runtime dependencies; favor plain CLI workflows over heavy background machinery or custom UIs.
- **Fail-closed trust boundaries**: Keep retrieval strictly read-only, confine access to the brain root with private internal state, isolate secrets with least privilege, and require explicit opt-in for cross-brain access.

## Commands

- **Focused test**: `uv run --locked pytest -q tests/<file>.py`
- **Acceptance specs**: `mise run test:acceptance` (or `mise run report:acceptance` to export `.cache/acceptance-spec.md`)
- **Format**: `mise run format`
- **Full gate**: `mise run all` (offline checks, unit + acceptance tests, docs, package; `mise run vuln` audits locked dependencies online; list all via `mise tasks`).
- **Regenerate**: `mise run generate:schema` (after schema changes).

## Layout

- **`src/bf/` & `tests/`**: Core package (`bf.*` modules are internal; starter template in `src/bf/starter/`), plain `pytest` unit/contract tests (`tests/contract/` pins published JSON Schemas for the current major; breaking CLI, config, or schema changes ship only in majors), and black-box `allure-pytest` acceptance specs in `tests/acceptance/` using synthetic fixtures only.
- **`docs/` & `skills/`**: User guides, published JSON Schemas, and the user-facing `/bf` skill (`skills/bf/SKILL.md`).
- **`examples/brain/`**: Single runnable offline brain showcasing notes, loops, optional schemas, and evals.
- **`.agents/skills/`**: Repo-local maintainer workflows (`release`); contribution, conduct, and security defaults inherit from `fmind/.github`.
