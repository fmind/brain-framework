"""Read-only JSONL fallback scanner and Unicode folding for `bf query` when SQLite FTS5 is absent or stale."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from contextlib import closing, suppress
from dataclasses import dataclass
from typing import Any

from bf import index, models, records, refs
from bf.models import NOTES_FILE, Error
from bf.storage import Store

WORD_RE = re.compile(r"[^\W_]+", re.UNICODE)


@dataclass(frozen=True)
class ScanFilter:
    brain_name: str
    kind: str
    source: str
    ref_prefix: str
    rtype: str
    status: str
    tag: str
    since_key: str
    links_to_set: frozenset[str]
    exclude: frozenset[str]


def fold_ascii(value: str) -> str:
    """Fold Latin combining diacritics (`0x0300..0x036F`) while preserving Hangul and Japanese dakuten/handakuten."""
    stripped = "".join(ch for ch in unicodedata.normalize("NFD", value) if not (0x0300 <= ord(ch) <= 0x036F))
    return unicodedata.normalize("NFC", stripped).lower()


def _field_matches(words: list[str], word_set: set[str], joined: str, kind: str, val: str) -> bool:
    if kind == "word":
        return val in word_set
    if kind == "prefix":
        return any(w.startswith(val) for w in words)
    return f" {val} " in f" {joined} "


def ref_matches(ref: str, ref_prefix: str) -> bool:
    if not ref_prefix:
        return True
    return (
        ref == ref_prefix
        or ref == f"{ref_prefix}.md"
        or ref == f"{ref_prefix}/index.md"
        or ref.startswith(f"{ref_prefix}/")
    )


def _sort_scan_matches(matches: list[tuple[float, str, str, dict[str, Any]]], *, has_clauses: bool) -> None:
    matches.sort(key=lambda x: x[2])
    matches.sort(key=lambda x: x[1], reverse=True)
    if has_clauses:
        matches.sort(key=lambda x: -x[0])
    else:
        matches.sort(key=lambda x: 0 if x[3].get("kind") == "note" else 1)


def _select_scan_files(store: Store, kind: str, source: str, exclude: set[str], mem_sources: list[str]) -> list[str]:
    files: list[str] = []
    if kind in {"", "note"} and store.exists(NOTES_FILE):
        files.append(NOTES_FILE)
    if kind in {"", "memory"}:
        for src in mem_sources:
            if (source and src != source) or src in exclude:
                continue
            files.append(records.memory_file(src))
    return files


def _matches_basic_filters(rec: dict[str, Any], rk: str, rs: str, rr: str, flt: ScanFilter) -> bool:
    if (flt.kind and rk != flt.kind) or (flt.source and rs != flt.source) or rs in flt.exclude:
        return False
    if flt.ref_prefix and not ref_matches(rr, flt.ref_prefix):
        return False
    if flt.rtype and str(rec.get("type") or "") != flt.rtype:
        return False
    if flt.status and str(rec.get("status") or "") != flt.status:
        return False
    return not (flt.tag and flt.tag not in (rec.get("tags") or ()))


def _matches_links_filter(rec: dict[str, Any], flt: ScanFilter) -> bool:
    if not flt.links_to_set:
        return True
    return any(
        isinstance(lk, dict)
        and isinstance(lk.get("to"), str)
        and refs.strip_local_uri(str(lk["to"]), flt.brain_name) in flt.links_to_set
        for lk in (rec.get("links") or ())
    )


def _score_record(rec: dict[str, Any], rk: str, rr: str, clauses: Sequence[tuple[str, str]]) -> float | None:
    if not clauses:
        return 0.0
    aliases_raw = [
        *(str(a) for a in (rec.get("aliases") or ()) if isinstance(a, str)),
        str(rec.get("entity") or ""),
    ]
    fields = (
        (10.0, WORD_RE.findall(fold_ascii(str(rec.get("title") or "")))),
        (5.0, WORD_RE.findall(fold_ascii(str(rec.get("description") or "")))),
        (3.0, WORD_RE.findall(fold_ascii(" ".join(str(x) for x in (rec.get("tags") or ()))))),
        (4.0, WORD_RE.findall(fold_ascii(" ".join(aliases_raw)))),
        (2.0, WORD_RE.findall(fold_ascii(rr))),
        (1.0, WORD_RE.findall(fold_ascii(str(rec.get("text") or "")))),
    )
    field_pre = [(w, toks, set(toks), " ".join(toks)) for w, toks in fields]
    score = 0.0
    for c_kind, c_val in clauses:
        c_score = sum(w for w, toks, tset, joined in field_pre if _field_matches(toks, tset, joined, c_kind, c_val))
        if c_score == 0.0:
            return None
        score += c_score
    return score * index.NOTE_BOOST if rk == "note" else score


def scan_fallback(
    store: Store,
    *,
    brain_name: str,
    query_text: str,
    kind: str,
    source: str,
    ref_prefix: str,
    rtype: str,
    status: str,
    tag: str,
    since_key: str,
    links_to: Sequence[str],
    exclude: set[str],
    mem_sources: list[str],
    limit: int | None,
) -> tuple[list[tuple[dict[str, Any], float]], bool]:
    """Read-only JSONL fallback when `.bf/cache/index.sqlite3` is absent or stale (bounded top-K memory, zero disk mutation)."""
    clauses = index.parse_query_clauses(query_text, fold=fold_ascii) if query_text else []
    if query_text and not clauses:
        return [], False
    flt = ScanFilter(
        brain_name=brain_name,
        kind=kind,
        source=source,
        ref_prefix=ref_prefix,
        rtype=rtype,
        status=status,
        tag=tag,
        since_key=since_key,
        links_to_set=frozenset(links_to),
        exclude=frozenset(exclude),
    )
    files = _select_scan_files(store, kind, source, exclude, mem_sources)
    matches: list[tuple[float, str, str, dict[str, Any]]] = []
    scanned = 0
    for path in files:
        rk = "note" if path == NOTES_FILE else "memory"
        with suppress(FileNotFoundError), closing(records.iter_jsonl(store, path, check_duplicates=False)) as rows:
            for _, rec in rows:
                scanned += 1
                if scanned > models.MAX_TOTAL_FILES:
                    raise Error(f"memories exceeds the {models.MAX_TOTAL_FILES:,}-record total scan limit")
                rs, rr = str(rec.get("source") or ""), str(rec.get("ref") or "")
                if not _matches_basic_filters(rec, rk, rs, rr, flt):
                    continue
                sort_ts = models.ts_key(str(rec.get("updated") or rec.get("created") or ""))
                if (flt.since_key and sort_ts < flt.since_key) or not _matches_links_filter(rec, flt):
                    continue
                if (score := _score_record(rec, rk, rr, clauses)) is None:
                    continue
                matches.append((score, sort_ts, rr, rec))
                if limit is not None and len(matches) > max(limit * 4, 200):
                    _sort_scan_matches(matches, has_clauses=bool(clauses))
                    del matches[limit + 1 :]

    _sort_scan_matches(matches, has_clauses=bool(clauses))
    trunc = limit is not None and len(matches) > limit
    picked = matches[:limit] if limit is not None else matches
    return [(rec, round(sc, 4)) for sc, _, _, rec in picked], trunc
