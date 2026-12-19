---
type: guide
status: stable
created: 2026-11-15
updated: 2026-11-15
tags: [getting-started]
description: How this brain folder is organized and how to write linked notes.
---

# Welcome

This folder is a plain-file second brain you own in Git. Write notes in Markdown across the concepts, projects, and actions folders, search them offline, and add automation scripts only when you want them.

Everything compiles into flat JSONL under the memories folder so standard tools like ripgrep, jq, and DuckDB can read it anytime.

## Conventions

- **Add heading anchors only when needed** (natural heading slugs work automatically; use `{#id}` for long or translated titles).
- **Link decisions to evidence** using pure relative paths like [Conventions](#conventions), `<source>:<id>` record refs, or declared sibling brain paths.
- **Keep frontmatter lean** and declare typed relationships under frontmatter `links:` instead of inline attributes:

```yaml
links:
  - { to: /concepts/welcome.md#conventions, rel: follows }
```

- **Rebuild and verify** after editing notes:

```bash
bf build && bf check --only notes --format text
```
