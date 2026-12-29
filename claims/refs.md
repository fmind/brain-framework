# Links & References

Bidirectional link queries (--links-to and --links-from), anchor validation, and link-ID readouts.

| Total | Implemented | Todo | Skipped | Broken |
| ----: | ----------: | ---: | ------: | -----: |
|     1 |           1 |    0 |       0 |      0 |

## Overview

| Status        | ID                                                                                                                        | Title                                                                             | Source                                        |
| ------------- | ------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------- | --------------------------------------------- |
| [implemented] | [REF-BIDIRECTIONAL](#ref-bidirectional-bf-query-supports---links-to-and---links-from-and-bf-check-catches-broken-anchors) | bf query supports --links-to and --links-from and bf check catches broken anchors | [`claim_refs_test.go`](../claim_refs_test.go) |

## REF-BIDIRECTIONAL: bf query supports --links-to and --links-from and bf check catches broken anchors

Links between notes and memory records resolve symmetrically via --links-to and --links-from; broken anchors fail bf check.

Steps:

- [x] Verify --links-to finds citing note and --links-from finds target record
- [x] Verify --links resolves 1-based link IDs
- [x] Verify broken anchor fails bf check

Status: [implemented] | Source: [`claim_refs_test.go`](../claim_refs_test.go) | Tags: `refs` `retrieval`
