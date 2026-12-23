<p align="center">
  <img
    src="https://raw.githubusercontent.com/fmind/brain-framework/main/docs/assets/banner.svg"
    alt="Brain Framework: From information to informed actions"
    width="760"
  >
</p>

# Brain Framework

[![CI](https://github.com/fmind/brain-framework/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/fmind/brain-framework/actions/workflows/ci.yml) [![PyPI](https://img.shields.io/pypi/v/brain-framework?color=174EA6)](https://pypi.org/project/brain-framework/) [![Python](https://img.shields.io/pypi/pyversions/brain-framework)](https://pypi.org/project/brain-framework/) [![License: MIT](https://img.shields.io/badge/license-MIT-174EA6)](https://github.com/fmind/brain-framework/blob/main/LICENSE)

Turn a regular Git folder into a living **second brain** that you own forever.

Combine plain Markdown memory searchable offline with continuous loops for sensors, listeners, and always-on agents.

Zero built-in LLMs, zero databases, and four runtime dependencies.

```mermaid
mindmap
  root((brain-framework))
    Memory
      Markdown notes
      JSONL records
      FTS5 search
      Staleness review
    Loops
      Sensors
      Channel daemons
      Event agents
      bf watch
    Safety
      Plain Git files
      Per-loop env_from
      POSIX confinement
```

## Features

- **Plain files, zero lock-in**: Markdown, YAML, and JSONL versioned in Git with zero built-in LLMs.
- **Shared memory with evidence**: Edit notes in any editor, query offline from any coding agent, and flag stale decisions when linked facts change.
- **Continuous agent loops**: Supervise scheduled sensors, live channel daemons, and event-driven agents together with `bf watch`.
- **Scoped secrets**: Forward only explicitly allowlisted keys per loop via `env_from`.

<p align="center">
  <img
    src="https://raw.githubusercontent.com/fmind/brain-framework/main/docs/assets/demo.gif"
    alt="Brain Framework terminal demo: ranked search, backlinks, staleness review, and live bf watch supervision"
    width="100%"
  >
</p>

## Prerequisites

| Requirement | Details                                                                         |
| :---------- | :------------------------------------------------------------------------------ |
| Platform    | Linux or macOS (POSIX confinement)                                              |
| Runtime     | [uv](https://docs.astral.sh/uv/getting-started/installation/) with Python 3.12+ |

## Install

```bash
uv tool install brain-framework
bf init ~/brain
cd ~/brain
```

## Usage

### Quick start

Ingest a source record, write a decision note citing it, and build the local search index:

```bash
bf ingest workspace <<'EOF'
{
  "id": "brief",
  "title": "Website brief",
  "type": "doc",
  "text": "Start with one clear product page before signup.",
  "created": "2026-11-10T09:00:00Z",
  "updated": "2026-11-10T09:00:00Z"
}
EOF

cat > projects/launch.md <<'EOF'
---
type: project
status: active
created: 2026-11-12
updated: 2026-11-15
description: Launch one focused product page.
---

# Launch site

## Decision {#decision}

Ship one product page first ([brief](workspace:brief)).
EOF

bf build
bf query "product page" --format text
bf review --format text
```

Next, read [Getting started](https://fmind.github.io/brain-framework/getting-started/), wire loops in [Loops](https://fmind.github.io/brain-framework/loops/), or browse the [example brain](https://github.com/fmind/brain-framework/blob/main/examples/brain/README.md).

### Architecture

<a href="https://raw.githubusercontent.com/fmind/brain-framework/main/docs/assets/brain-loop.svg">
  <img
    src="https://raw.githubusercontent.com/fmind/brain-framework/main/docs/assets/brain-loop.svg"
    alt="Perceive, normalize, connect, act, and learn loop connecting your tools, your brain folder, and your routines and agents"
    width="100%"
  >
</a>

```text
my-brain/
├── bf.yaml         # Declarative config for search, checks, and loops
├── concepts/       # Durable knowledge, standards, and conventions
├── projects/       # Ongoing initiatives and decisions
├── actions/        # Scoped requests, deliverables, and attachments
├── sensors/        # Scheduled scripts collecting records from your tools
├── routines/       # Maintenance jobs and always-on stream daemons
└── agents/         # Scheduled and event-driven coding-harness tasks
```

See the full layout in the [reference](https://fmind.github.io/brain-framework/reference/#brain-layout).

### Coding agents

Works with Claude Code, Codex, Copilot, Antigravity, Gemini CLI, OpenCode, and any terminal agent without an MCP server.

Export `BF_BRAIN` and optionally install the [`/bf` skill](https://github.com/fmind/brain-framework/blob/main/skills/bf/SKILL.md) pinned to your `bf` release tag.

```bash
bf status --format text                             # Orient: counts, attention, and scope (--loops for all)
bf query "product page" --kind note --format text   # Search curated notes first
bf read "projects/launch.md#decision" --format text # Jump straight to one #anchor
bf read projects/launch.md --outline --format text  # Inspect heading sizes first
bf query --links-to "workspace:brief" --format text # Follow backlinks
bf review --format text                             # Spot stale decisions and open tasks
```

### Continuous loops

Declare plain shell or Python scripts in `bf.yaml` and supervise them with `bf watch`:

```yaml
version: 23
name: my-brain
concurrency:
  default: 4
  interactive: 2
loops:
  github-issues:
    description: Pull GitHub issues every 30 minutes.
    run: [python3, sensors/github-issues.py, owner/repo]
    env_from: [GH_TOKEN]
    ingest: upsert
    when: 30m
  chat:
    description: Stream incoming messages from a live channel.
    run: [python3, routines/chat.py, listen]
    emit: loop.message
    mode: daemon
  triage:
    description: Run hourly checks and reply immediately to live messages.
    run: [python3, agents/triage.py]
    pool: interactive
    timeout: 15m
    env_from: [ANTHROPIC_API_KEY]
    when:
      - every: 1h
      - event:
          kind: loop.message
          source: chat
```

Use `bf run triage --dry-run` to preview, `bf watch` for live supervision, `bf pause` to mute jobs, and `bf status --watch` to monitor read-only.

### Comparison

| Approach                       | Storage and ownership                | Search and agent interface                             | Automation and trust                                        |
| :----------------------------- | :----------------------------------- | :----------------------------------------------------- | :---------------------------------------------------------- |
| **Brain Framework**            | Plain Git Markdown + flat JSONL      | Read-only CLI, ranked offline search, `rg`/`jq`/DuckDB | Continuous `bf watch` loops with per-loop secret allowlists |
| **Plain Markdown / Obsidian**  | Local Markdown files                 | Filename or grep search; no staleness checks           | Manual upkeep or UI plugins; no structured feeds            |
| **Hosted / MCP memory**        | Opaque or remote database            | Always-on MCP schemas and model-mediated recall        | Extra services and API keys; hard to audit in Git           |
| **Generic vector RAG**         | Chunked embeddings in a vector index | Similarity over opaque chunks                          | Needs embedding pipelines; weak provenance and backlinks    |
| **Monolithic agent platforms** | App-owned database or plugin state   | Bundled LLM runtime and platform-specific SDKs         | Broad host or token permissions; hard to swap harnesses     |

Skip Brain Framework if you want turnkey SaaS connectors, semantic vector search, multi-user web editing, or native Windows without WSL.

## Development

| Task                  | Purpose                                       |
| :-------------------- | :-------------------------------------------- |
| `mise run check`      | Run all offline static checks in parallel     |
| `mise run check:docs` | Build Zensical documentation and verify links |
| `mise run all`        | Check, test (unit + acceptance), and build    |

Browse the [documentation](https://fmind.github.io/brain-framework/) and [CLI reference](https://fmind.github.io/brain-framework/reference/).

## Security

Report vulnerabilities via the [security policy](https://github.com/fmind/brain-framework/security/policy).

## License

[MIT](https://github.com/fmind/brain-framework/blob/main/LICENSE) © Médéric Hurier (Fmind)
