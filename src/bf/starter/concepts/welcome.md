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

## Conventions {#conventions scope=brain}

- **Add heading anchors** so you and your coding agents can read one exact section instead of an entire file.
- **Link decisions to evidence** using relative paths like [Conventions](#conventions){rel=self}, source records, or brain URIs.
- **Tag link relationships** in prose or frontmatter:

```text
Prose link:       [Conventions](#conventions){rel=...}
Frontmatter link: bf:///concepts/welcome.md?rel=...
```

- **Rebuild and verify** after editing notes:

```bash
bf build && bf check --only notes --format text
```
