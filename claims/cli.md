# CLI

Plain text default output, global --json structured envelopes, command-scoped --jsonl and --raw, flag interleaving, color precedence, shell completion, and removed v40 commands.

| Total | Implemented | Todo | Skipped | Broken |
| ----: | ----------: | ---: | ------: | -----: |
|     3 |           3 |    0 |       0 |      0 |

## Overview

| Status        | ID                                                                                                                                                   | Title                                                                                                                    | Source                                      |
| ------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------ | ------------------------------------------- |
| [implemented] | [CLI-COLOR](#cli-color-color-flags-and-no_color-disable-ansi-escapes-reliably)                                                                       | Color flags and NO_COLOR disable ANSI escapes reliably                                                                   | [`claim_cli_test.go`](../claim_cli_test.go) |
| [implemented] | [CLI-DOCTOR](#cli-doctor-bf-doctor-unifies-status-check-orphan-and-optional-eval-auditing-strictly-read-only)                                        | bf doctor unifies status, check, orphan, and optional eval auditing strictly read-only                                   | [`claim_cli_test.go`](../claim_cli_test.go) |
| [implemented] | [CLI-ENVELOPE](#cli-envelope-plain-text-is-default-on-stdout---json-emits-structured-envelopes-and-pre-report-errors-emit-structured-json-to-stderr) | Plain text is default on stdout, --json emits structured envelopes, and pre-report errors emit structured JSON to stderr | [`claim_cli_test.go`](../claim_cli_test.go) |

## CLI-COLOR: Color flags and NO_COLOR disable ANSI escapes reliably

bf honors --no-color, --color=never, and NO_COLOR while permitting explicit --color=always when requested.

Steps:

- [x] Verify NO_COLOR suppresses ANSI escapes
- [x] Verify --no-color overrides --color=always

Status: [implemented] | Source: [`claim_cli_test.go`](../claim_cli_test.go) | Tags: `cli`

## CLI-DOCTOR: bf doctor unifies status, check, orphan, and optional eval auditing strictly read-only

bf doctor aggregates loop attention, config/note/memory checks, orphan artifacts, and optional eval/baseline results into one JSON envelope and exits 1 on errors (or warnings with --strict).

Steps:

- [x] Healthy brain passes bf doctor --json
- [x] Orphan warning passes default doctor and fails --strict

Status: [implemented] | Source: [`claim_cli_test.go`](../claim_cli_test.go) | Tags: `cli` `health`

## CLI-ENVELOPE: Plain text is default on stdout, --json emits structured envelopes, and pre-report errors emit structured JSON to stderr

bf defaults to plain text output for humans and agents; --json emits compact JSON when piped (pretty on TTY). Usage and runtime errors leave stdout empty and emit {"error_code","message"} to stderr under --json or a single sanitized bf: line with optional hint: otherwise.

Steps:

- [x] Verify plain text default and compact --json envelope on bf status
- [x] Verify pre-report usage error uses stderr JSON envelope under --json and empty stdout
- [x] Verify default text-mode error emits single sanitized bf: line to stderr
- [x] Verify cut v40 commands timers and intent are absent
- [x] Verify version, help, completion, and schema commands

Status: [implemented] | Source: [`claim_cli_test.go`](../claim_cli_test.go) | Tags: `cli` `contract`
