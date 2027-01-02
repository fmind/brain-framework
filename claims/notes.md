# Notes Compilation

Incremental Markdown compilation into memories/_notes.jsonl, reserved frontmatter guards, anchors, and schema checks.

| Total | Implemented | Todo | Skipped | Broken |
| ----: | ----------: | ---: | ------: | -----: |
|     2 |           2 |    0 |       0 |      0 |

## Overview

| Status | ID | Title | Source |
| --- | --- | --- | --- |
| [implemented] | [EXAMPLE-BRAIN](#example-brain-bundled-examplesbrain-builds-passes-checks-runs-loops-and-answers-retrieval-queries) | Bundled examples/brain builds, passes checks, runs loops, and answers retrieval queries | [`claim_examples_test.go`](../claim_examples_test.go) (`TestExampleBrainEndToEnd`) |
| [implemented] | [NOTE-BUILD](#note-build-bf-build-compiles-notes-incrementally-and-rejects-reserved-frontmatter-keys) | bf build compiles notes incrementally and rejects reserved frontmatter keys | [`claim_notes_test.go`](../claim_notes_test.go) (`TestClaimNotesIncrementalBuildAndGuards`) |

## EXAMPLE-BRAIN: Bundled examples/brain builds, passes checks, runs loops, and answers retrieval queries

Copying examples/brain to a temp directory and running the compiled Go bf binary succeeds across build, check, review, query, read, and loop execution.

Metadata:

- Status: [implemented]
- Source: [`claim_examples_test.go`](../claim_examples_test.go) (`TestExampleBrainEndToEnd`)
- Tags: `examples`

## NOTE-BUILD: bf build compiles notes incrementally and rejects reserved frontmatter keys

Unchanged notes reuse compiled JSONL lines across builds, while reserved frontmatter keys like ref or sha256 fail build with exit 1.

Steps:

- [x] Initial build compiles arch.md and reuses welcome.md
- [x] Second build reuses both notes without recompiling
- [x] Reserved frontmatter key fails bf build report with exit 1

Metadata:

- Status: [implemented]
- Source: [`claim_notes_test.go`](../claim_notes_test.go) (`TestClaimNotesIncrementalBuildAndGuards`)
- Tags: `notes`
