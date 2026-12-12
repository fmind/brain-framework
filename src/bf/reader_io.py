"""Read-only record and alias lookup context (SQLite cache with per-source JSONL fallback)."""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from contextlib import closing, nullcontext, suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Self

from bf import index, models, refs
from bf.models import NOTES_FILE, Error, ScanLimitError
from bf.storage import Store, memory_file, valid_memory_sources

if TYPE_CHECKING:
    from bf.config import ViewSpec

type _FreshTuple = tuple[dict[str, tuple[int, int]], set[str], bool]


@dataclass
class ReadCtx:
    """Per-command read-only lookup context sharing memory sources and one SQLite connection."""

    brain_name: str = ""
    view: ViewSpec | None = None
    con: sqlite3.Connection | None = None
    con_loaded: bool = False
    mem_sources: list[str] | None = None
    _fresh: _FreshTuple | None = None

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def get_con(self, store: Store) -> sqlite3.Connection | None:
        if not self.con_loaded:
            self.con = index.open_readonly(store)
            self.con_loaded = True
        return self.con

    def get_alias_state(
        self, store: Store
    ) -> tuple[list[str], sqlite3.Connection | None, dict[str, tuple[int, int]], set[str], bool]:
        if self.mem_sources is None:
            self.mem_sources = (
                valid_memory_sources(store, allow_sources=self.view.sources)
                if self.view is not None
                else valid_memory_sources(store)
            )
        if self._fresh is None:
            con = self.get_con(store)
            inc_notes = self.view is None or bool(self.view.notes)
            exact_srcs = self.view is None
            fresh_sources = list(self.view.sources) if self.view is not None else self.mem_sources
            try:
                self._fresh = index.partition_freshness(
                    con,
                    store,
                    fresh_sources,
                    include_notes=inc_notes,
                    exact_sources=exact_srcs,
                    brain_name=self.brain_name,
                )
            except sqlite3.Error:
                self.close()
                _, stale_b, _ = index.partition_freshness(
                    None,
                    store,
                    fresh_sources,
                    include_notes=inc_notes,
                    exact_sources=exact_srcs,
                    brain_name=self.brain_name,
                )
                self._fresh = ({}, stale_b, True)
        return self.mem_sources, self.con, *self._fresh

    def close(self) -> None:
        if self.con is not None:
            with suppress(sqlite3.Error):
                self.con.close()
            self.con = None


def find_record_scan(store: Store, source: str, ref: str) -> tuple[str, dict[str, Any]] | None:
    """Stream `memories/<source>.jsonl` read-only looking for exact `ref`."""
    rec_path = memory_file(source)
    if not store.exists(rec_path):
        return None
    needle = models.encode(ref).rstrip(b"\n")
    with closing(store.iter_lines(rec_path, models.MAX_FILE)) as lines:
        for idx_ln, raw_ln in enumerate(lines, 1):
            if needle not in raw_ln and b"\\u" not in raw_ln and b"\\/" not in raw_ln:
                continue
            if not (stripped := raw_ln.strip()):
                continue
            parsed = models.decode(stripped, f"{rec_path}:{idx_ln}", check_duplicates=False)
            if isinstance(parsed, dict) and parsed.get("ref") == ref:
                return rec_path, parsed
    return None


def _matches_alias(raw: str, candidates: set[str], brain_name: str) -> bool:
    return raw in candidates or refs.strip_local_uri(raw, brain_name, strip_anchor=False) in candidates


def _scan_alias_files(
    store: Store,
    paths: Sequence[str],
    identity: str,
    *,
    brain_name: str = "",
    view: ViewSpec | None = None,
    scanned: int = 0,
) -> tuple[tuple[str, dict[str, Any]] | None, int]:
    candidates = set(refs.alias_variants(identity))
    # Drop leading quote so needles also match local `bf:///<id>` / `bf://<brain>/<id>` URI values.
    needles = [models.encode(c).rstrip(b"\n")[1:] for c in candidates]
    matched: list[tuple[str, dict[str, Any]]] = []
    for path in paths:
        try:
            with closing(store.iter_lines(path, models.MAX_FILE)) as lines:
                for raw_ln in lines:
                    if not (stripped := raw_ln.strip()):
                        continue
                    models.check_scan_limit(scanned := scanned + 1)
                    if not any(n in raw_ln for n in needles) and b"\\u" not in raw_ln and b"\\/" not in raw_ln:
                        continue
                    with suppress(Error):
                        rec = models.decode(stripped, path, check_duplicates=False)
                        if isinstance(rec, dict) and any(
                            _matches_alias(al, candidates, brain_name) for al in refs.record_aliases(rec)
                        ):
                            is_note_bucket = path == NOTES_FILE and rec.get("kind") == "note"
                            safe_rec = rec if is_note_bucket else {**rec, "kind": "memory"}
                            if view is not None and not view.allows_record(safe_rec):
                                continue
                            hp = str(safe_rec.get("ref") or path) if is_note_bucket else path
                            matched.append((hp, safe_rec))
        except ScanLimitError:
            raise
        except (Error, OSError):
            pass
    if matched:
        matched.sort(key=lambda pair: str(pair[1].get("ref") or ""))
        return matched[0], scanned
    return None, scanned


def _lookup_alias_tiered(
    store: Store,
    con: sqlite3.Connection | None,
    identity: str,
    mem_sources: list[str],
    fresh_meta: dict[str, tuple[int, int]],
    stale_buckets: set[str],
    *,
    brain_name: str = "",
    view: ViewSpec | None = None,
) -> tuple[str, dict[str, Any]] | None:
    scanned = 0
    allow_note = (lambda ref, _src, _kind: view.allows_note(ref)) if view is not None else None
    if view is None or view.notes:
        if con is not None and "_notes" in fresh_meta:
            if note_hit := index.lookup_alias(con, store, identity, kind="note", allow_row=allow_note):
                return str(note_hit["ref"]), note_hit
        elif "_notes" in stale_buckets:
            note_scan, scanned = _scan_alias_files(
                store, (NOTES_FILE,), identity, brain_name=brain_name, view=view, scanned=scanned
            )
            if note_scan is not None:
                return note_scan

    mem_hits: list[tuple[str, dict[str, Any]]] = []
    fresh_mem = [s for s in mem_sources if con is not None and s in fresh_meta]
    stale_mem = [s for s in mem_sources if s in stale_buckets]
    if (
        con is not None
        and fresh_mem
        and (mem_idx := index.lookup_alias(con, store, identity, kind="memory", sources=fresh_mem))
    ):
        mem_hits.append((memory_file(str(mem_idx.get("source", ""))), mem_idx))
    if stale_mem:
        mem_scan, scanned = _scan_alias_files(
            store, [memory_file(s) for s in stale_mem], identity, brain_name=brain_name, view=view, scanned=scanned
        )
        if mem_scan is not None:
            mem_hits.append(mem_scan)
    if mem_hits:
        mem_hits.sort(key=lambda pair: str(pair[1].get("ref") or ""))
        return mem_hits[0]
    return None


def find_by_alias(
    store: Store, identity: str, *, _ctx: ReadCtx | None = None, brain_name: str = "", view: ViewSpec | None = None
) -> tuple[str, dict[str, Any]] | None:
    """Resolve `identity` via `aliases` or `entity` (per-source SQLite index when fresh, else JSONL scan)."""
    with ReadCtx(brain_name=brain_name, view=view) if _ctx is None else nullcontext(_ctx) as ctx:
        eff_brain = ctx.brain_name or brain_name
        eff_view = ctx.view if ctx.view is not None else view
        mem_sources, con, fresh_meta, stale_buckets, any_stale = ctx.get_alias_state(store)
        if con is not None:
            try:
                if not any_stale:
                    allow_row = (
                        (
                            lambda ref, src, kind: (
                                eff_view.allows_note(ref) if kind == "note" else eff_view.allows_source(src)
                            )
                        )
                        if eff_view is not None
                        else None
                    )
                    if hit := index.lookup_alias(con, store, identity, allow_row=allow_row):
                        hp = str(hit["ref"]) if hit.get("kind") == "note" else memory_file(str(hit.get("source", "")))
                        return hp, hit
                    return None
                return _lookup_alias_tiered(
                    store,
                    con,
                    identity,
                    mem_sources,
                    fresh_meta,
                    stale_buckets,
                    brain_name=eff_brain,
                    view=eff_view,
                )
            except ScanLimitError:
                raise
            except (sqlite3.Error, index.IndexStaleError, Error):
                pass
        all_stale = ({"_notes"} if (eff_view is None or eff_view.notes) and store.exists(NOTES_FILE) else set()) | set(
            mem_sources
        )
        return _lookup_alias_tiered(
            store, None, identity, mem_sources, {}, all_stale, brain_name=eff_brain, view=eff_view
        )


def lookup_direct_record(
    store: Store, to: str, *, _ctx: ReadCtx | None = None, brain_name: str = ""
) -> tuple[str, dict[str, Any]] | None:
    """Resolve a direct `source:id` memory record via fresh SQLite index or streaming JSONL scan."""
    if (parsed_r := refs.parse_record_ref(to)) is None:
        return None
    if _ctx is not None and _ctx.view is not None and not _ctx.view.allows_source(parsed_r[0]):
        return None
    rec_path = memory_file(parsed_r[0])
    with ReadCtx(brain_name=brain_name) if _ctx is None else nullcontext(_ctx) as ctx:
        eff_brain = ctx.brain_name or brain_name
        if (con := ctx.get_con(store)) is not None:
            with suppress(sqlite3.Error, index.IndexStaleError, Error):
                if index.is_source_fresh(con, store, parsed_r[0], rec_path, brain_name=eff_brain):
                    hit = index.lookup_ref(con, store, to)
                    return (rec_path, hit) if hit is not None else None
    return find_record_scan(store, parsed_r[0], to)
