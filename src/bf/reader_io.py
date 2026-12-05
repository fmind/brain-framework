"""Read-only record/alias lookup context and UTF-8/ANSI-safe byte capping for `bf read`."""

from __future__ import annotations

import re
import sqlite3
import sys
from collections.abc import Sequence
from contextlib import closing, suppress
from dataclasses import dataclass, field
from typing import Any

from bf import config, index, models, records, refs
from bf.models import NOTES_FILE, Error, InputError, decode, terminal
from bf.storage import Store

_DROP_RECORD_KEYS = ("text", "links", "headings", "tasks", "attributes", "description", "aliases", "tags", "sha256")
_ANSI_SGR = re.compile(r"\033\[[0-9;]*m")


@dataclass
class ReadCtx:
    """Per-command read-only lookup context sharing config, memory sources, and SQLite connection."""

    cfg: config.Config
    con: sqlite3.Connection | None = None
    con_loaded: bool = False
    mem_sources: list[str] | None = None
    fresh_loaded: bool = False
    fresh_meta: dict[str, Any] = field(default_factory=dict)
    stale_buckets: set[str] = field(default_factory=set)
    any_stale: bool = False

    def get_con(self, store: Store) -> sqlite3.Connection | None:
        if not self.con_loaded:
            self.con = index.open_readonly(store)
            self.con_loaded = True
        return self.con

    def get_alias_state(
        self, store: Store
    ) -> tuple[list[str], sqlite3.Connection | None, dict[str, Any], set[str], bool]:
        if self.mem_sources is None:
            self.mem_sources = records.valid_memory_sources(store, reserved=self.cfg.reserved_sources)
        if not self.fresh_loaded:
            if self.con is not None:
                self.con.close()
                self.con = None
            self.con, self.fresh_meta, self.stale_buckets, self.any_stale = index.open_with_freshness(
                store, self.mem_sources
            )
            self.con_loaded = True
            self.fresh_loaded = True
        return self.mem_sources, self.con, self.fresh_meta, self.stale_buckets, self.any_stale

    def close(self) -> None:
        if self.con is not None:
            with suppress(sqlite3.Error):
                self.con.close()
            self.con = None


def find_record_scan(store: Store, source: str, ref: str) -> tuple[str, dict[str, Any]] | None:
    """Stream `memories/<source>.jsonl` read-only looking for exact `ref`."""
    rec_path = records.memory_file(source)
    if not store.exists(rec_path):
        return None
    needle = models.encode(ref).rstrip(b"\n")
    with closing(store.iter_lines(rec_path, models.MAX_FILE)) as lines:
        for idx_ln, raw_ln in enumerate(lines, 1):
            if needle not in raw_ln and b"\\u" not in raw_ln and b"\\/" not in raw_ln:
                continue
            if not (stripped := raw_ln.strip()):
                continue
            parsed = decode(stripped, f"{rec_path}:{idx_ln}", check_duplicates=False)
            if isinstance(parsed, dict) and parsed.get("ref") == ref:
                return rec_path, parsed
    return None


def _scan_alias_files(
    store: Store,
    paths: Sequence[str],
    candidates: set[str],
    needles: Sequence[bytes],
    *,
    scanned: int = 0,
) -> tuple[tuple[str, dict[str, Any]] | None, int]:
    matched: list[tuple[str, dict[str, Any]]] = []
    for path in paths:
        try:
            with closing(store.iter_lines(path, models.MAX_FILE)) as lines:
                for raw_ln in lines:
                    if not raw_ln.strip():
                        continue
                    scanned += 1
                    if scanned > models.MAX_TOTAL_FILES:
                        raise Error(f"memories exceeds the {models.MAX_TOTAL_FILES:,}-record total scan limit")
                    if not any(n in raw_ln for n in needles) and b"\\u" not in raw_ln and b"\\/" not in raw_ln:
                        continue
                    with suppress(Error):
                        rec = decode(raw_ln.strip(), path, check_duplicates=False)
                        if isinstance(rec, dict):
                            ent, al = rec.get("entity"), rec.get("aliases")
                            if (isinstance(ent, str) and ent in candidates) or (
                                isinstance(al, list) and any(isinstance(a, str) and a in candidates for a in al)
                            ):
                                is_note_bucket = path == NOTES_FILE and rec.get("kind") == "note"
                                safe_rec = rec if is_note_bucket else {**rec, "kind": "memory"}
                                hp = str(safe_rec.get("ref") or path) if is_note_bucket else path
                                matched.append((hp, safe_rec))
        except (Error, OSError) as err:
            if isinstance(err, Error) and "total scan limit" in str(err):
                raise
    if matched:
        matched.sort(key=lambda pair: str(pair[1].get("ref") or ""))
        return matched[0], scanned
    return None, scanned


def _lookup_alias_partial(
    con: sqlite3.Connection,
    store: Store,
    identity: str,
    mem_sources: list[str],
    fresh_meta: dict[str, Any],
    stale_buckets: set[str],
    candidates: set[str],
    needles: Sequence[bytes],
) -> tuple[str, dict[str, Any]] | None:
    scanned = 0
    if "_notes" in fresh_meta:
        if note_hit := index.lookup_alias(con, store, identity, kind="note"):
            return str(note_hit["ref"]), note_hit
    elif "_notes" in stale_buckets:
        note_scan, scanned = _scan_alias_files(store, [NOTES_FILE], candidates, needles, scanned=scanned)
        if note_scan is not None:
            return note_scan
    mem_hits: list[tuple[str, dict[str, Any]]] = []
    fresh_mem = [s for s in mem_sources if s in fresh_meta]
    stale_mem = [s for s in mem_sources if s in stale_buckets]
    if fresh_mem and (mem_idx := index.lookup_alias(con, store, identity, kind="memory", sources=fresh_mem)):
        mem_hits.append((records.memory_file(str(mem_idx.get("source", ""))), mem_idx))
    if stale_mem:
        mem_scan, scanned = _scan_alias_files(
            store, [records.memory_file(s) for s in stale_mem], candidates, needles, scanned=scanned
        )
        if mem_scan is not None:
            mem_hits.append(mem_scan)
    if mem_hits:
        mem_hits.sort(key=lambda pair: str(pair[1].get("ref") or ""))
        return mem_hits[0]
    return None


def find_by_alias(store: Store, identity: str, *, _ctx: ReadCtx | None = None) -> tuple[str, dict[str, Any]] | None:
    """Resolve `identity` via `aliases` or `entity` (per-source SQLite index when fresh, else JSONL scan)."""
    candidates = set(refs.alias_variants(identity))
    needles = [models.encode(c).rstrip(b"\n") for c in candidates]
    own_con = _ctx is None
    if _ctx is not None:
        mem_sources, con, fresh_meta, stale_buckets, any_stale = _ctx.get_alias_state(store)
    else:
        reserved = models.RESERVED_SOURCES | frozenset(models.DEFAULT_NOTES)
        with suppress(Error):
            reserved = config.load(store).reserved_sources
        mem_sources = records.valid_memory_sources(store, reserved=reserved)
        con, fresh_meta, stale_buckets, any_stale = index.open_with_freshness(store, mem_sources)
    if con is not None:
        try:
            if not any_stale:
                if hit := index.lookup_alias(con, store, identity):
                    hp = (
                        str(hit["ref"])
                        if hit.get("kind") == "note"
                        else records.memory_file(str(hit.get("source", "")))
                    )
                    return hp, hit
                return None
            return _lookup_alias_partial(
                con, store, identity, mem_sources, fresh_meta, stale_buckets, candidates, needles
            )
        except (sqlite3.Error, index.IndexStaleError, Error) as err:
            if isinstance(err, Error) and "total scan limit" in str(err):
                raise
        finally:
            if own_con:
                con.close()

    scanned = 0
    groups = ([NOTES_FILE],) if store.exists(NOTES_FILE) else ()
    for group in (*groups, [records.memory_file(s) for s in mem_sources]):
        hit_pair, scanned = _scan_alias_files(store, group, candidates, needles, scanned=scanned)
        if hit_pair is not None:
            return hit_pair
    return None


def lookup_direct_record(
    store: Store, cfg: config.Config, to: str, *, _ctx: ReadCtx | None = None
) -> tuple[str, dict[str, Any]] | None:
    """Resolve a direct `source:id` memory record via fresh SQLite index or streaming JSONL scan."""
    parsed_r = refs.parse_record_ref(to, cfg.reserved_sources)
    if parsed_r is None:
        return None
    rec_path = records.memory_file(parsed_r[0])
    found: tuple[str, dict[str, Any]] | None = None
    own_con = _ctx is None
    con = _ctx.get_con(store) if _ctx is not None else index.open_readonly(store)
    if con is not None:
        try:
            if index.is_source_fresh(con, store, parsed_r[0], rec_path):
                found = (rec_path, hit_r) if (hit_r := index.lookup_ref(con, store, to)) else ("", {})
        except (sqlite3.Error, index.IndexStaleError, Error):
            found = None
        finally:
            if own_con:
                con.close()
    if found is None:
        return find_record_scan(store, parsed_r[0], to)
    return found if found[0] else None


def _binary_search_slice(cand: dict[str, Any], holder: dict[str, Any], key: str, max_bytes: int) -> bool:
    val = holder[key]
    lo, hi, best = 0, len(val), val[:0]
    while lo <= hi:
        holder[key] = val[: (mid := (lo + hi) // 2)]
        if len(terminal(cand)) <= max_bytes:
            best, lo = val[:mid], mid + 1
        else:
            hi = mid - 1
    holder[key] = best
    return len(terminal(cand)) <= max_bytes


def cap_json_bytes(out: dict[str, Any], max_bytes: int | None) -> dict[str, Any]:
    """Shrink heavy fields of a `bf read` JSON envelope to fit within `max_bytes` while preserving valid JSON."""
    if max_bytes is None or len(terminal(out)) <= max_bytes:
        return out
    cand = {**out, "truncated": True}
    holder: dict[str, Any] | None = None
    if isinstance(cand.get("text"), str) and cand["text"]:
        holder = cand
    elif isinstance(rec := cand.get("record"), dict):
        holder = cand["record"] = dict(rec)
    if (
        holder is not None
        and isinstance(holder.get("text"), str)
        and holder["text"]
        and _binary_search_slice(cand, holder, "text", max_bytes)
    ):
        return cand
    if (
        cand.get("kind") == "outline"
        and isinstance(cand.get("headings"), list)
        and cand["headings"]
        and _binary_search_slice(cand, cand, "headings", max_bytes)
    ):
        return cand
    # Drop heavy optional fields inside record, never record itself.
    rec_d = cand.get("record")
    target_map: dict[str, Any] = rec_d if isinstance(rec_d, dict) else cand
    if isinstance(rec_d, dict):
        drop_keys: tuple[str, ...] = _DROP_RECORD_KEYS
    elif cand.get("kind") == "outline":
        drop_keys = ("aliases", "tags", "description", "headings")
    else:
        drop_keys = ("text", "heading", "anchor")
    for drop_k in drop_keys:
        if len(terminal(cand)) <= max_bytes:
            return cand
        target_map.pop(drop_k, None)
    if len(terminal(cand)) > max_bytes:
        raise InputError(f"--max-bytes {max_bytes} is too small for JSON envelope")
    return cand


def cap_raw_bytes(text: str, max_bytes: int | None, *, warn: bool = False) -> str:
    """Truncate plain UTF-8 text to at most `max_bytes` bytes on a valid codepoint boundary."""
    if max_bytes is None:
        return text
    raw_b = text.encode("utf-8")
    if len(raw_b) <= max_bytes:
        return text
    if warn:
        sys.stderr.write(f"bf: warning: truncated output to {max_bytes} bytes\n")
    return raw_b[:max_bytes].decode("utf-8", errors="ignore")


def cap_text_bytes(text: str, max_bytes: int | None, *, color: bool, warn: bool = False) -> str:
    """Cap rendered `--format text` output to `max_bytes` UTF-8 bytes without splitting ANSI SGR escape sequences."""
    if max_bytes is None or len(text.encode("utf-8")) <= max_bytes:
        return text
    if not color or "\033[" not in text:
        return cap_raw_bytes(text, max_bytes, warn=warn)
    if warn:
        sys.stderr.write(f"bf: warning: truncated output to {max_bytes} bytes\n")
    if max_bytes < 5:
        return cap_raw_bytes(_ANSI_SGR.sub("", text), max_bytes, warn=False)
    out: list[str] = []
    used = pos = 0
    had_ansi = False
    limit = max_bytes - 4
    for m in _ANSI_SGR.finditer(text):
        seg_b = text[pos : m.start()].encode("utf-8")
        if used + len(seg_b) > limit:
            out.append(seg_b[: max(0, limit - used)].decode("utf-8", errors="ignore"))
            break
        out.append(text[pos : m.start()])
        used += len(seg_b)
        seq = m.group(0)
        seq_b = seq.encode("utf-8")
        if used + len(seq_b) > limit:
            break
        out.append(seq)
        used += len(seq_b)
        had_ansi = True
        pos = m.end()
    else:
        tail_b = text[pos:].encode("utf-8")
        out.append(tail_b[: max(0, limit - used)].decode("utf-8", errors="ignore"))
    if had_ansi:
        out.append("\033[0m")
    return "".join(out)
