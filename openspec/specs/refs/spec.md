# Refs

## Purpose

Every note, heading anchor, ingested record, and declared sibling brain shares one readable reference format so evidence links stay explicit and traceable. Read-only validation checks broken local links, missing anchors, and cross-brain trust boundaries without ever inferring hidden entities.

## Non-goals

- Never infer entity links or relationships automatically from raw prose.
- Never follow cross-brain `bf://` targets that are not explicitly declared in `bf.yaml`.

## Examples

```markdown
<!-- Markdown prose: local anchor, record ref, and declared sibling brain -->

See [Conventions](../concepts/welcome.md#conventions){rel=follows}, [Issue 7](github-issues:7){rel=cites}, and [Retention](bf://team-brain/concepts/policy.md#retention).
```

```yaml
# Equivalent YAML frontmatter link forms
links:
  - bf:///concepts/welcome.md?rel=follows#conventions
  - { to: "github-issues:7", meta: { rel: cites } }
```

| Context                       | Allowed targets                                                                                       |
| ----------------------------- | ----------------------------------------------------------------------------------------------------- |
| Same-brain authored notes     | Non-private files (outside `logs/`, `memories/`, `usages/`, private dotfiles), records, `bf://`, URLs |
| Cross-brain `bf://<host>/...` | Configured `notes:` folders or records on a host declared in `bf.yaml` `brains:`                      |
| `bf read` and record `links:` | Configured `notes:` folders, records, declared `bf://` targets (plus URLs in `links:`)                |

## Requirements

### Requirement: Explicit Normalized Links

Links and edge metadata MUST be explicit and normalize into one uniform shape.

- **Problem**: inferred entity links mix unrelated evidence silently, and inconsistent link formats break backlink queries.
- **Solution**: accept `{rel=...}`, `?rel=...`, or `{to, meta}` forms, normalizing to `{to, kind, anchor?, meta?, section?}` across `note`, `record`, `brain`, and `url`.

#### Scenario: Three metadata forms normalize identically

- **WHEN** notes attach `rel=cites` via `{rel=cites}`, `?rel=cites`, or `{to, meta}`
- **THEN** compiled notes store `{"to":"workspace:brief","kind":"record","meta":{"rel":"cites"}}` (with `section` in prose)

### Requirement: Link Confinement and Cross-Brain Trust Boundary

Cross-brain `bf://<host>/<ref>` access MUST require `bf.yaml` `brains:`, and links MUST obey path and scheme confinement.

- **Problem**: undeclared `bf://` hosts, private paths, or unsafe URI schemes let untrusted notes leak local files.
- **Solution**: enforce the confinement table above and allow only `https`, `http`, `mailto`, `urn`, and `bf` URI schemes.

#### Scenario: Undeclared cross-brain host blocked

- **WHEN** `bf read bf://unknown/concepts/foo.md` runs without `unknown` in `brains:`
- **THEN** exit `2` and read nothing outside the current brain

#### Scenario: Same-brain tracked file link allowed while private path blocked

- **WHEN** a note links to `evals/smoke.py` versus `logs/demo.jsonl`
- **THEN** `bf check` accepts `evals/smoke.py` and exits `1` on `logs/demo.jsonl`

### Requirement: Read-Only Link and Anchor Validation

`bf check` MUST verify local links, heading anchors, and referenced cross-brain targets without touching disk.

- **Problem**: renamed headings rot knowledge graphs while transient snapshot churn causes noisy false failures.
- **Solution**: fail on broken links or `#anchor` targets; warn (`ok: true` unless `--strict`) on snapshot, `.forgotten`, or unreferenced siblings.

#### Scenario: Broken heading anchor fails check

- **WHEN** a note links to `concepts/welcome.md#missing-anchor`
- **THEN** `bf check` exits `1` reporting the broken anchor without mutating disk
