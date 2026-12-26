# Getting started

In five minutes you will create a brain, link a Markdown decision to an external brief, search it offline, watch `bf review` catch a stale decision when the brief changes, and connect your AI coding agent.

## Prerequisites

- Linux or macOS (`amd64` or `arm64`)
- Homebrew or a release binary from [GitHub Releases](https://github.com/fmind/brain-framework/releases)
- Optional UNIX tools for direct JSONL inspection: [`ripgrep` (`rg`)](https://github.com/BurntSushi/ripgrep), [`jq`](https://jqlang.org/), and [DuckDB](https://duckdb.org/)

## 1. Install and initialize a brain

No API key, Python runtime, database server, or cloud account is required:

```bash
brew install fmind/tap/bf
bf init ~/brain
cd ~/brain
bf status
```

> **Discovery order with `BF_BRAIN`**: `bf` checks `--brain`, then the nearest enclosing `bf.yaml`, then `BF_BRAIN`, then `~/brain` (keeping `BF_BRAIN` locked when `BF_VIEW` is active). Running commands inside a brain directory targets that brain automatically.

`bf init` creates the note folders (`concepts/`, `projects/`, `actions/`), a `version: 25` `bf.yaml`, starter note schemas in `schemas/`, starter retrieval eval cases in `evals/cases.yaml`, a smoke script in `evals/smoke.sh`, and the local SQLite search cache.

## 2. Ingest a record and write a linked decision

First, ingest a brief from an external tool into the `workspace` memory source. Every record is checked automatically against the built-in `record` schema:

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
```

Next, write a decision note in `projects/launch.md` that cites `workspace:brief`, then compile and verify the brain:

```bash
cat > projects/launch.md <<'EOF'
---
type: project
status: active
created: 2026-11-12
updated: 2026-11-15
tags: [launch, web]
description: Launch one focused product page.
---

# Launch site

## Decision {#decision owner=product}

Ship one product page first ([Website brief](workspace:brief)).

## Next actions

- [ ] Draft the hero copy.
EOF

bf build
bf check
```

## 3. Search, trace backlinks, and read one section

Search offline with `bf query`, follow incoming or outgoing links, and load just the `#decision` section with `bf read`:

```bash
# Ranked offline search (your curated notes rank ahead of raw records)
bf query "product page"

# Backlinks and outgoing links
bf query --links-to workspace:brief
bf query --links-from projects/launch.md

# Inspect heading sizes first, then read only the #decision section
bf read projects/launch.md --outline
bf read "projects/launch.md#decision"
```

## 4. Catch a stale decision automatically

Now imagine the brief changes five days later. Re-ingest the updated brief and run read-only `bf review`:

```bash
bf ingest workspace <<'EOF'
{
  "id": "brief",
  "title": "Website brief",
  "type": "doc",
  "text": "Add a pricing table before signup.",
  "created": "2026-11-10T09:00:00Z",
  "updated": "2026-11-20T14:00:00Z"
}
EOF
bf review
```

`bf review` reports `projects/launch.md` as `newer_evidence` so you and your coding agents immediately see which decisions need a fresh look.

## 5. Connect your AI coding agent

Brain Framework works with Claude Code, Codex, GitHub Copilot, Antigravity, Gemini CLI, OpenCode, and any terminal agent without running an MCP server.

- **Inside your brain folder**: Coding agents read the folder's `AGENTS.md`, check health with `bf status`, edit Markdown directly, and verify with `bf build` and `bf check`.
- **From any other repository**: Export `BF_BRAIN="$HOME/brain"` (or keep your brain at `~/brain`) and install the self-contained [`/bf` skill](../skills/bf/SKILL.md):

```bash
# Fetch the skill and loop reference pinned to your installed bf release tag
BF_TAG="v$(bf --version | awk '{print $NF}')"
curl -fsSL --create-dirs -o ~/.agents/skills/bf/SKILL.md \
  "https://raw.githubusercontent.com/fmind/brain-framework/refs/tags/${BF_TAG}/skills/bf/SKILL.md"
curl -fsSL --create-dirs -o ~/.agents/skills/bf/references/loops.md \
  "https://raw.githubusercontent.com/fmind/brain-framework/refs/tags/${BF_TAG}/skills/bf/references/loops.md"

# Or install via the skills CLI or native harness plugin commands (root plugin.json)
npx skills add fmind/brain-framework --skill bf
agy plugin install https://github.com/fmind/brain-framework
```

## Next steps

- [Authoring](authoring.md): Organize flat notes and folder bundles, use frontmatter and typed links, and add optional schemas.
- [Retrieval](retrieval.md): Master filters, backlinks, section reads, and direct `rg`, `jq`, and DuckDB queries.
- [Loops](loops.md): Write a sensor script, wire event-driven triggers, and run live daemons and always-on agents.
- [Operations](operations.md): Supervise loops 24/7 with `bf watch`, control live runs, upgrade versions, and recover state.
- [Security](security.md): Review per-loop secret allowlists, `os.Root` confinement, untrusted-evidence rules, and hard limits.
- [Example brain](../examples/brain/README.md): Explore a complete runnable offline brain with notes, loops, optional schemas, and evals.
