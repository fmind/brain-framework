# Configuration

Strict YAML 1.2 bf.yaml 0.45 validation, view discovery locks, group inheritance, and removed fields.

| Total | Implemented | Todo | Skipped | Broken |
| ----: | ----------: | ---: | ------: | -----: |
|     3 |           3 |    0 |       0 |      0 |

## Overview

| Status        | ID                                                                                                                                               | Title                                                                                                             | Source                                            |
| ------------- | ------------------------------------------------------------------------------------------------------------------------------------------------ | ----------------------------------------------------------------------------------------------------------------- | ------------------------------------------------- |
| [implemented] | [CFG-045-FEATURES](#cfg-045-features-bf-045-supports-group-extends-partial-ingest-loop-timing-exportsource_filters-eval-schema-and-status-grace) | bf 0.45 supports group extends, partial ingest, loop timing, export.source_filters, eval schema, and status grace | [`claim_config_test.go`](../claim_config_test.go) |
| [implemented] | [CFG-045-STRICT](#cfg-045-strict-bf-rejects-unsupported-versions-yaml-anchorsaliases-and-removed-fields)                                         | bf rejects unsupported versions, YAML anchors/aliases, and removed fields                                         | [`claim_config_test.go`](../claim_config_test.go) |
| [implemented] | [CFG-VIEW-LOCK](#cfg-view-lock-bf_view-locks-brain-discovery-fail-closed)                                                                        | BF_VIEW locks brain discovery fail-closed                                                                         | [`claim_config_test.go`](../claim_config_test.go) |

## CFG-045-FEATURES: bf 0.45 supports group extends, partial ingest, loop timing, export.source_filters, eval schema, and status grace

Version "0.45" configs inherit group defaults via extends, merge partial ingest overrides, accept loop active_hours/debounce, export views with export.source_filters, expose bf schema eval, and support bf status/doctor --min-failures/--failure-grace.

Steps:

- [x] Validate 0.45 config and loops
- [x] Serve embedded eval JSON Schema
- [x] Block live query on export.source_filters view and export scrubbed copy
- [x] Accept bf status and bf doctor grace flags

Status: [implemented] | Source: [`claim_config_test.go`](../claim_config_test.go) | Tags: `config` `loops` `retrieval`

## CFG-045-STRICT: bf rejects unsupported versions, YAML anchors/aliases, and removed fields

bf.yaml must be version "0.45" strict YAML 1.2 without anchors, aliases, duplicate keys, gate, allow_intents, network, or top-level view export rules.

Steps:

- [x] Reject legacy_integer_version
- [x] Reject unquoted_float_version
- [x] Reject wrong_string_version
- [x] Reject yaml_alias
- [x] Reject removed_gate
- [x] Reject removed_allow_intents
- [x] Reject removed_network
- [x] Reject removed_top_level_exclude_attrs
- [x] Accept valid 0.45 group run, require_network, and debounce inheritance

Status: [implemented] | Source: [`claim_config_test.go`](../claim_config_test.go) | Tags: `config` `security`

## CFG-VIEW-LOCK: BF_VIEW locks brain discovery fail-closed

When BF_VIEW is set, attempting to override to a different brain root via --brain fails closed.

Status: [implemented] | Source: [`claim_config_test.go`](../claim_config_test.go) | Tags: `config` `security`
