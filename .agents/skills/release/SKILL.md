---
name: release
description: "Prepare and verify brain-framework manifest, schema, and skill deltas for an authorized Go release."
---

# Release

Repo-specific delta checklist for explicitly authorized `brain-framework` releases.

Follow the global `git-delivery/release` and `go/release` skills for signed tagging, CI/CD watching, immutable release checks, SLSA attestations, Homebrew tap verification, and Go proxy checks.

## Repo deltas

### 1. Bump version metadata

- Set `version` to `X.Y.Z` in [plugin.json](../../../plugin.json) and update the pinned version check in [metadata_test.go](../../../metadata_test.go).
- Confirm `compatibility:` in [skills/bf/SKILL.md](../../../skills/bf/SKILL.md) matches series `0.Y` (for `v0.*`) or major `X` (for `v1+`), and keep `model.FormatVersion` synced to `0.Y` on breaking `bf.yaml` changes.
- Confirm `docs/*.schema.json` stays byte-identical to `internal/config/schemas/` on any schema bump.

### 2. Run repo-specific qualification checks

- Run the manifest contract test, full offline gate, vulnerability scan, and GoReleaser snapshot build before committing `chore(release): vX.Y.Z` and pushing `main`.

```bash
BF_RELEASE_TAG="vX.Y.Z" go test -count=1 -run '^TestPluginManifestAndSkillContract$' .
mise run format
mise run all
mise run vuln
goreleaser release --snapshot --clean
mise run clean
```

### 3. Tag and verify via global release skills

- Push `main`, wait for exact-HEAD CI, and push signed tag `refs/tags/vX.Y.Z` (`--cleanup=verbatim` when carrying Markdown release notes, listing migration steps under `### Breaking changes` on major releases).
- Run the global `verify_release.py` verifier (`--commit`, `--wait 120`) to verify release immutability, checksums, SLSA attestations, `Casks/bf.rb`, and `proxy.golang.org`.

## Documentation

- [CD workflow](../../../.github/workflows/cd.yml)
- [GoReleaser config](../../../.goreleaser.yaml)
