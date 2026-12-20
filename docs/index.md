---
icon: lucide/house
description: Turn a plain Git folder into a living second brain for humans and AI coding agents, with offline search, staleness checks, and continuous loops for always-on agents.
---

# Overview

**Brain Framework (`bf`)** turns one plain Git folder into a living second brain that you own forever. Combine plain Markdown memory that humans and coding agents can search offline with continuous loops that keep sensors, listeners, and always-on agents running around the clock.

It stays intentionally lean: plain Markdown, YAML, and JSONL with three Python dependencies, zero built-in LLMs, and zero lock-in.

```bash
uv tool install brain-framework
bf init ~/brain
```

Follow [Getting started](getting-started.md) to link a decision to evidence and test automatic staleness checks in five minutes.

<a href="assets/brain-loop.svg">
  <picture>
    <source media="(max-width: 600px)" srcset="assets/brain-loop-mobile.svg" />
    <img
      src="assets/brain-loop.svg"
      alt="Perceive, normalize, connect, act, and learn loop connecting your tools, your brain folder, and your routines and agents"
      width="960"
    />
  </picture>
</a>

## How a brain works

A brain keeps perception, memory, and action together inside one portable directory:

- **Perceive**: Small scripts in `sensors/` collect records from your tools into flat JSONL files, while continuous daemons listen to live channels such as chat or webhooks.
- **Remember**: Humans and agents curate Markdown notes linked to raw evidence. A read-only, disposable search cache answers queries offline in milliseconds and flags decisions whenever cited evidence changes.
- **Act and learn**: Routines, event-driven agents, and interactive coding harnesses read that context, act through your existing CLIs or APIs, and write outcomes back to the brain.

## The 3x3 layout {#the-3x3-layout}

Everything centers on one `bf.yaml` file beside three note folders and three automation folders:

```text
my-brain/
├── bf.yaml         # Declarative config for search, checks, and loops
├── concepts/       # Durable knowledge, standards, and conventions
├── projects/       # Ongoing initiatives and decisions
├── actions/        # Scoped requests, deliverables, and attachments
├── sensors/        # Scheduled scripts collecting records from your tools
├── routines/       # Maintenance jobs and always-on stream daemons
└── agents/         # Event-driven or scheduled coding-harness tasks
```

Runtime and supporting folders (`memories/`, `logs/`, `.bf/`, optional `schemas/` and `evals/`) stay cleanly separated from your notes. See [Brain layout](reference.md#brain-layout) for every path and permission detail.

## Memory and continuous loops

Memory and loops share the same folder and `bf.yaml`, and either side works on its own:

| Pillar               | Goal                                                                       | Commands                                                                               |
| :------------------- | :------------------------------------------------------------------------- | :------------------------------------------------------------------------------------- |
| **Memory**           | Write Markdown notes, verify links, search offline, and flag stale facts   | `init`, `build`, `query`, `read`, `review`, `check`, `status`, `schema`                |
| **Continuous loops** | Pull tool feeds, run live daemons and always-on agents, and supervise 24/7 | `ingest`, `run`, `watch`, `emit`, `events`, `logs`, `pause`, `resume`, `state`, `view` |

## How it compares

| Approach                       | Storage and ownership                | Search and agent interface                             | Automation and trust                                            |
| :----------------------------- | :----------------------------------- | :----------------------------------------------------- | :-------------------------------------------------------------- |
| **Brain Framework**            | Plain Git Markdown + flat JSONL      | Read-only CLI, ranked offline search, `rg`/`jq`/DuckDB | Continuous `bf watch` loops with per-loop secret allowlists     |
| **Plain Markdown / Obsidian**  | Local Markdown files                 | Filename or grep search; no staleness checks           | Manual upkeep or UI plugins; no structured feeds                |
| **Hosted / MCP memory**        | Opaque or remote database            | Always-on MCP schemas and model-mediated recall        | Extra services and API keys; hard to audit in Git               |
| **Generic vector RAG**         | Chunked embeddings in a vector index | Similarity over opaque chunks                          | Needs embedding pipelines; weak provenance and backlinks        |
| **Monolithic agent platforms** | App-owned database or plugin state   | Bundled LLM runtime and platform-specific SDKs         | Broad host or token permissions; hard to swap harnesses or edit |

## When not to use

- You want turnkey SaaS connectors, built-in LLM synthesis, or an MCP server instead of running your own CLI scripts and coding harness.
- You need semantic vector search, multimodal blob storage, or multi-user concurrent web editing across millions of records.
- You run primarily on native Windows without WSL (Brain Framework targets Linux and macOS POSIX confinement).

## Guides

| Guide                                 | What you will learn                                                                                              |
| :------------------------------------ | :--------------------------------------------------------------------------------------------------------------- |
| [Getting started](getting-started.md) | Create a brain, link a decision to evidence, catch stale notes with `bf review`, and connect your coding agent.  |
| [Authoring](authoring.md)             | Organize notes and folder bundles, use frontmatter and `#anchor` links, and add optional domain schemas.         |
| [Retrieval](retrieval.md)             | Orient with `bf status` and `bf review`, search ranked notes and backlinks, and query JSONL with `jq` or DuckDB. |
| [Loops](loops.md)                     | Write small sensor scripts, trigger routines and always-on agents from schedules, events, or live daemons.       |
| [Operations](operations.md)           | Supervise loops 24/7 with `bf watch`, control live runs, upgrade versions, and recover stuck state or caches.    |
| [Security](security.md)               | Review fail-closed trust boundaries, per-loop secret allowlists, filesystem confinement, and hard limits.        |
| [Reference](reference.md)             | Look up every CLI command, exit code, folder path, loop variable, security limit, and published JSON Schema.     |
