---
name: release
description: "Release brain-framework to PyPI, GitHub Releases, and GitHub Pages when the owner authorizes a release or vX.Y.Z tag."
license: MIT
metadata:
  kind: task
  author: Médéric HURIER (Fmind)
  source: github.com/fmind/brain-framework/tree/main/.agents/skills/release
  created: "2026-11-29"
  updated: "2026-12-06"
---

# Release

Maintainer checklist for **explicitly authorized** releases from a clean `main` checkout. [CD](../../../.github/workflows/cd.yml) owns PyPI Trusted Publishing, provenance attestations, GitHub Releases, and GitHub Pages; never move a published tag or publish manually.

## Workflow

1. **Bump version and changelog**: run `uv version X.Y.Z` (`bf.__version__` reads package metadata automatically), update `uv.lock` (`uv lock`), and move `## Unreleased` in [CHANGELOG.md](../../../CHANGELOG.md) under `## [vX.Y.Z](https://github.com/fmind/brain-framework/releases/tag/vX.Y.Z) - YYYY-MM-DD` (majors list manual steps under `### Breaking changes`).
1. **Majors only**: confirm `compatibility:` in [skills/bf/SKILL.md](../../../skills/bf/SKILL.md) matches the new major and `tests/contract/` matches `docs/*.schema.json` (breaking PRs refresh `tests/contract/` alongside schema edits; tag `vX.Y.Z` immediately after merging `skills/bf/SKILL.md` to `main`).
1. **Verify locally**: run `mise run format && mise run all` and inspect `git diff`.
1. **Commit and push `main`**: commit `chore(release): release vX.Y.Z`, push `origin main`, and wait for [CI](../../../.github/workflows/ci.yml) to pass on that commit.
1. **Tag to publish**: create and push the annotated tag so [CD](../../../.github/workflows/cd.yml) builds, attests, and publishes to PyPI, GitHub Releases, and GitHub Pages:

   ```bash
   git tag -a vX.Y.Z -m vX.Y.Z
   git push origin refs/tags/vX.Y.Z
   ```

1. **Confirm publication**: verify the [CD](../../../.github/workflows/cd.yml) run, GitHub Release, PyPI page, and GitHub Pages deployment succeeded.
