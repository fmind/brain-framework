# Retrieval & Views

FTS5 BM25 search with diacritic folding and section anchors, strict --budget batch read, live view isolation, and scrubbed view export.

| Total | Implemented | Todo | Skipped | Broken |
| ----: | ----------: | ---: | ------: | -----: |
|     1 |           1 |    0 |       0 |      0 |

## Overview

| Status        | ID                                                                                                                          | Title                                                                               | Source                                                  |
| ------------- | --------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------- | ------------------------------------------------------- |
| [implemented] | [RET-SEARCH-BUDGET](#ret-search-budget-bf-query-folds-diacritics-with-section-anchors-and-bf-read---budget-never-overflows) | bf query folds diacritics with section anchors and bf read --budget never overflows | [`claim_retrieval_test.go`](../claim_retrieval_test.go) |

## RET-SEARCH-BUDGET: bf query folds diacritics with section anchors and bf read --budget never overflows

FTS5 search folds Latin diacritics, attributes section anchors, isolates --view scopes, and caps batch text output strictly at --budget bytes.

Steps:

- [x] Diacritic-folded FTS5 search hits section anchor
- [x] View with search: exclude uses scan fallback and blocks live exclude_attrs
- [x] Batch read --budget strictly caps total stdout bytes
- [x] bf export scrubs private notes/sections and omits search: exclude
- [x] Native bf eval evaluates query, read, export_view, and MRR in-process

Status: [implemented] | Source: [`claim_retrieval_test.go`](../claim_retrieval_test.go) | Tags: `retrieval` `security`
