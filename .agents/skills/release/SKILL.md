---
name: release
description: "Release brain-framework Go binaries to GitHub Releases, Linux packages, and Homebrew when the owner authorizes a release or vX.Y.Z tag."
license: MIT
metadata:
  kind: task
  author: Médéric HURIER (Fmind)
  source: github.com/fmind/brain-framework/tree/main/.agents/skills/release
  created: "2026-11-29"
  updated: "2026-12-24"
---

# Release

Maintainer checklist for **explicitly authorized** releases from a clean `main` checkout.

[CD](../../../.github/workflows/cd.yml) runs CI, builds static POSIX Go binaries with GoReleaser v2 (`linux`/`darwin`, `amd64`/`arm64`), packages `apk`/`archlinux`/`deb`/`rpm` with shell completions, attests artifacts with `actions/attest`, publishes GitHub Releases, and updates `fmind/homebrew-tap`.

Never move a published tag or publish manually.

## Workflow

### 1. Check version metadata

- Confirm `version` in [plugin.json](../../../plugin.json) matches target release `X.Y.Z`.
- Confirm `compatibility:` in [skills/bf/SKILL.md](../../../skills/bf/SKILL.md) matches major `X`.
- Confirm `docs/bf.schema.json` matches any breaking `bf.yaml` version bump.
- Confirm `WORKFLOW_DISPATCH_TOKEN` exists in the `release` environment (`dot tool github baseline --owner fmind --secret WORKFLOW_DISPATCH_TOKEN`).

### 2. Verify locally

- Run `mise run format && mise run all && mise run vuln` and inspect `git diff`.

### 3. Commit and push `main`

- Commit `chore(release): release vX.Y.Z` and push `origin main`.
- Wait for [CI](../../../.github/workflows/ci.yml) to pass on that commit.

### 4. Tag to publish

- Create and push a signed annotated tag carrying the release notes (`--cleanup=verbatim` preserves `#` headings).
- For major releases, list manual migration steps under `### Breaking changes`.

```bash
git tag -s --cleanup=verbatim vX.Y.Z -m vX.Y.Z
git push origin refs/tags/vX.Y.Z
```

### 5. Confirm publication

- Verify the [CD](../../../.github/workflows/cd.yml) run succeeded.
- Verify GitHub Release archives, checksums, packages, artifact attestations, and `fmind/homebrew-tap` cask update (`Casks/bf.rb`).
- Confirm `bf` is listed accurately in the `fmind/homebrew-tap` `README.md` table when onboarding or changing its description.
