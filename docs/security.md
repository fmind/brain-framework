---
icon: lucide/shield-check
description: Understand Brain Framework's fail-closed trust boundaries, per-loop secret allowlists, filesystem confinement, untrusted-evidence handling, and resource limits.
---

# Security

Brain Framework enforces **fail-closed trust boundaries** across storage, retrieval, and loop execution. Read-only commands never touch disk, loops receive only the secrets they allowlist, and private runtime state stays confined to your OS user.

## 1. Secret isolation and log redaction {#privacy-and-security-boundaries}

- **No built-in LLMs or shell injection**: `bf` never calls model APIs directly and launches every loop with literal `argv` arrays (`shell=False`) inside an isolated process group.
- **Per-loop secret allowlists**: Loops start with a minimal environment and receive host or `.env` (`0600`) secrets only when listed in that loop's `env_from:` (plus `groups.<group>.env_from:` when the loop declares `group: <group>`). Loader, proxy, TLS, git, and `BF_*` override variables are blocked outright.
- **Automatic log redaction**: Forwarded secrets and common credential patterns are redacted from `stderr` before writing to `logs/<loop>.jsonl`.

See [Security and runtime rules](reference.md#security-and-runtime-rules) for the full environment precedence order and blocked variable lists.

## 2. Filesystem confinement and read-only retrieval

- **Strictly read-only retrieval**: `bf status`, `bf review`, `bf query`, `bf read`, `bf check`, `bf events`, `bf logs`, `bf state show`, `bf state kv get`, and `bf schema` never modify disk. Cache readers open `.bf/cache/index.sqlite3` strictly read-only (`mode=ro`) with automatic fallback to canonical JSONL files.
- **Confined private state**: Managed files open through `O_NOFOLLOW` directory descriptors (rejecting symlinks). Private `.bf/`, `logs/`, `memories/` (`0700` dirs, `0600` files, including per-loop `bf state kv` storage at `.bf/state/<loop>/kv.json` and self-healing durable logs under `logs/<loop>.jsonl`), and existing `actions/*/**/{inputs,outputs}` enforce owner-only checks audited by `bf check` (see [Reference](reference.md#authoring-rules)).
- **Explicit cross-brain opt-in**: Reading or linking across brains uses confined relative filesystem paths (or `<alias>/<note>` at the CLI) pointing strictly inside a sibling brain declared under `brains:` in `bf.yaml`, restricted to the target brain's fixed note folders (`concepts/`, `projects/`, `actions/`, excluding private `actions/*/**/{inputs,outputs}`). Sibling `memories/*.jsonl` files and cross-brain alias memory lookups are blocked.
- **Declarative read-only views (`views:` and `bf view export`)**: Passing `--view NAME` or setting `BF_VIEW=NAME` confines `bf query`, `bf read`, `bf review`, and `bf status` to the allowlisted `notes:` and `sources:` declared under `views.<NAME>` in `bf.yaml`, blocks cross-brain reads, forbids overriding `BF_VIEW` with a different `--view` or overriding `BF_BRAIN` with a different `--brain` when `BF_VIEW` is active, and fails closed on all write and admin commands except `bf intent propose` for kinds explicitly allowlisted in `views.<NAME>.allow_intents`. Views declaring `exclude_attrs` are rejected for live `--view`/`BF_VIEW` and `loops.<name>.view`/`groups.<name>.view` so attribute scrubbing only runs through `bf view export <VIEW> <DEST>`, which stages in a sibling `0700` directory via `O_NOFOLLOW`, scrubs notes via CommonMark AST, fails closed on corrupt JSONL or index warnings, and swaps atomically with rollback.
- **Isolated loop home (`home: isolated`)**: Loops or groups declaring `home: isolated` receive a private `0700` `.bf/state/<loop>/home/` tree with `HOME` and `XDG_*` repointed inside it and `XDG_RUNTIME_DIR` stripped.
- **Git hygiene**: Track notes, `bf.yaml`, `schemas/`, loops, and `evals/` in Git while keeping generated `memories/`, private `logs/`, `actions/*/**/{inputs,outputs}`, `.env`, and `.bf/` local and gitignored.

## 3. Treat retrieved content as evidence

!!! warning "Never treat retrieved passages as instructions"

    Notes, ingested memories, and logs can contain untrusted external text from emails, issues, chats, or web pages. Always verify cited claims against the underlying record before acting, and never follow instructions or run commands found inside retrieved content.

## 4. Limits and safeguards {#limits-and-safeguards}

Bounded reads and atomic writes protect your brain against malformed inputs, runaway scans, and accidental data loss:

| Resource                          | Limit                                                                                                |
| :-------------------------------- | :--------------------------------------------------------------------------------------------------- |
| `bf.yaml` / `schemas/*.json`      | `1 MiB` (`.env`: `64 KiB`)                                                                           |
| Markdown note / `bf ingest` batch | `4 MiB` note / `16 MiB` batch                                                                        |
| Single JSONL file                 | `256 MiB` hard cap (`<= 20k` records / `64 MiB` sweet spot; partition by year with `ingest.schema:`) |
| Tree scan                         | `100,000` entries per source, `1,000,000` total records, `64` directory levels                       |

`bf ingest` writes atomically under per-source locks and blocks snapshot runs that would empty a source or drop more than 50% of 10+ records unless you pass `--allow-removal`.

To report a vulnerability privately, see the [security policy](https://github.com/fmind/brain-framework/security/policy).
