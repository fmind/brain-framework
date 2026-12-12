"""Cross-brain, record, note, and heading-anchor link verification helpers for `bf check`."""

from __future__ import annotations

import sqlite3
from collections.abc import Collection, Iterable
from contextlib import closing, suppress
from dataclasses import dataclass, field
from typing import Any

from bf import config, index, markdown, models, records, refs
from bf.models import Error
from bf.storage import Store, iter_jsonl, memory_file, valid_memory_sources

_WARN_FORGOTTEN = "snapshot_or_forgotten"
_NO_FRAG = "record links do not support #anchor fragments"
_IDENTITY_PREFIXES = frozenset(("person", "actor"))


@dataclass
class IssueCollector:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    by_kind: dict[str, int] = field(default_factory=dict)
    seen_msgs: set[str] = field(default_factory=set)

    def add(self, bucket: list[str], kind: str, *msgs: str) -> None:
        for msg in msgs:
            if msg not in self.seen_msgs:
                self.seen_msgs.add(msg)
                bucket.append(msg)
                self.by_kind[kind] = self.by_kind.get(kind, 0) + 1

    def err(self, kind: str, *msgs: str) -> None:
        self.add(self.errors, kind, *msgs)

    def warn(self, kind: str, *msgs: str) -> None:
        self.add(self.warnings, kind, *msgs)


@dataclass(slots=True)
class _LinkContext:
    store: Store
    cfg: config.Config
    anchors: dict[tuple[str, str], set[str]]
    source_refs: dict[str, set[str]]
    forgotten_map: dict[str, set[str]]
    exists_cache: dict[str, bool]
    snap_srcs: set[str]
    issues: IssueCollector
    preload_refs: bool = False
    siblings: dict[str, Store | None] = field(default_factory=dict)
    sib_errs: dict[str, str] = field(default_factory=dict)
    referenced_sibs: set[str] = field(default_factory=set)


def load_source_refs(store: Store, source: str, *, aliases_out: set[str] | None = None) -> set[str]:
    """Read all `ref` strings (and optional aliases) from `memories/<source>.jsonl`, ignoring missing/unreadable files."""
    ref_set: set[str] = set()
    with (
        suppress(FileNotFoundError, Error, OSError),
        closing(iter_jsonl(store, memory_file(source), check_duplicates=False)) as rows,
    ):
        for _, obj in rows:
            if isinstance(r := obj.get("ref"), str) and r:
                ref_set.add(r)
            if aliases_out is not None:
                aliases_out.update(refs.record_aliases(obj))
    return ref_set


def _resolve_sibling(ctx: _LinkContext, alias: str, origin: str) -> Store | None:
    if alias not in ctx.siblings:
        ctx.siblings[alias] = None
        try:
            sib_store = config.resolve_brain(ctx.store, ctx.cfg, alias)
            config.load(sib_store)
            ctx.siblings[alias] = sib_store
        except Error as err:
            ctx.sib_errs[alias] = str(err)
    if ctx.siblings[alias] is None and (err_msg := ctx.sib_errs.get(alias)):
        ctx.issues.err("link", f"{origin}: {err_msg}")
    return ctx.siblings[alias]


def _check_anchor(ctx: _LinkContext, target: Store, brain_key: str, rel: str, anc: str, origin: str) -> None:
    if not rel.endswith(".md"):
        return
    key = (brain_key, rel)
    if key not in ctx.anchors:
        try:
            ctx.anchors[key] = markdown.anchor_ids(rel, target.read(rel, models.MAX_NOTE))
        except (Error, OSError) as err:
            ctx.issues.err("link", f"{origin}: {err if isinstance(err, Error) else f'{rel}: unreadable file'}")
            return
    if anc not in ctx.anchors[key]:
        tgt = f"cross-brain anchor bf://{brain_key}/{rel}#{anc}" if brain_key else f"anchor #{anc} in {rel}"
        ctx.issues.err("link", f"{origin}: missing {tgt}")


def _preload_note_record_refs(
    store: Store,
    con: sqlite3.Connection | None,
    brain_name: str,
    note_links: dict[str, list[dict[str, Any]]],
    source_refs: dict[str, set[str]],
) -> None:
    if con is None:
        return
    wanted_by_src: dict[str, set[str]] = {}
    for links in note_links.values():
        for link in links:
            if link["kind"] == "record" and not link.get("anchor"):
                to_r = str(link["to"])
                if (parsed_w := refs.parse_record_ref(to_r)) is not None:
                    wanted_by_src.setdefault(parsed_w[0], set()).add(to_r)
    for src, wanted in wanted_by_src.items():
        with suppress(sqlite3.Error, Error, OSError):
            if index.is_source_fresh(con, store, src, memory_file(src), brain_name=brain_name):
                source_refs[src] = index.lookup_existing_refs(con, src, wanted)


def _check_brain_link(ctx: _LinkContext, to: str, anc: str, origin: str) -> None:
    sib_name, _, rest = to.removeprefix("bf://").partition("/")
    ctx.referenced_sibs.add(sib_name)
    if (sib := _resolve_sibling(ctx, sib_name, origin)) is None:
        return
    if not refs.is_cross_brain_note_path(rest):
        ctx.issues.err(
            "link",
            f"{origin}: cross-brain link bf://{sib_name}/{rest} must target a sibling note under concepts/, projects/, or actions/",
        )
        return
    target_rel = rest if sib.exists(rest) else next((c for c in refs.note_candidates(rest) if sib.exists(c)), "")
    if not target_rel or not refs.is_cross_brain_note_path(target_rel):
        ctx.issues.err("link", f"{origin}: broken cross-brain link bf://{sib_name}/{rest}")
    elif anc:
        _check_anchor(ctx, sib, sib_name, target_rel, anc, origin)


def _check_record_link(ctx: _LinkContext, to: str, anc: str, origin: str) -> None:
    if anc:
        ctx.issues.err("link", f"{origin}: {_NO_FRAG}")
        return
    parsed_r = refs.parse_record_ref(to)
    if parsed_r is None:
        ctx.issues.err("link", f"{origin}: invalid record link {to}")
        return
    src = parsed_r[0]
    if src not in ctx.source_refs:
        ctx.source_refs[src] = load_source_refs(ctx.store, src)
    if to not in ctx.source_refs[src]:
        if src not in ctx.forgotten_map and ctx.preload_refs:
            try:
                ctx.forgotten_map[src] = {f"{src}:{fid}" for fid in records.forgotten_ids(ctx.store, src)}
            except Error as err:
                ctx.forgotten_map[src] = set()
                ctx.issues.err("link", f"{origin}: {err}")
        if src in ctx.snap_srcs or to in ctx.forgotten_map.get(src, ()):
            ctx.issues.warn(_WARN_FORGOTTEN, f"{origin}: warning: missing record target {to} (snapshot or forgotten)")
        else:
            ctx.issues.err("link", f"{origin}: broken link to {to}")


def _check_local_link(ctx: _LinkContext, to: str, anc: str, origin: str) -> None:
    if not refs.is_allowed_link_path(to):
        ctx.issues.err("link", f"{origin}: link target {to} must be a non-private brain file")
        return
    if (exists := ctx.exists_cache.get(to)) is None:
        exists = ctx.exists_cache[to] = ctx.store.exists(to)
    if not exists:
        ctx.issues.err("link", f"{origin}: broken link to {to}")
    elif anc:
        _check_anchor(ctx, ctx.store, "", to, anc, origin)


def check_sibling_brains(
    store: Store, cfg: config.Config, issues: IssueCollector, *, skip: Collection[str] = ()
) -> None:
    """Warn on any declared `bf.yaml brains:` alias that cannot be resolved."""
    for alias in cfg.brains:
        if alias in skip:
            continue
        try:
            config.load(config.resolve_brain(store, cfg, alias))
        except Error as err:
            issues.warn("brain", f"bf.yaml brains.{alias}: warning: {err}")


def check_note_links(
    store: Store,
    cfg: config.Config,
    authored_list: list[str],
    note_links: dict[str, list[dict[str, Any]]],
    anchors: dict[tuple[str, str], set[str]],
    source_refs: dict[str, set[str]],
    forgotten_map: dict[str, set[str]],
    issues: IssueCollector,
    *,
    preload_refs: bool,
    check_unused_brains: bool = True,
    con: sqlite3.Connection | None = None,
) -> None:
    """Validate all non-URL outgoing note links and optionally warn on unreferenced sibling brain aliases."""
    if preload_refs:
        _preload_note_record_refs(store, con, cfg.name, note_links, source_refs)
    ctx = _LinkContext(
        store=store,
        cfg=cfg,
        anchors=anchors,
        source_refs=source_refs,
        forgotten_map=forgotten_map,
        exists_cache=dict.fromkeys(authored_list, True),
        snap_srcs={lp.ingest for lp in cfg.loops.values() if lp.enabled and lp.ingest and lp.ingest_mode == "snapshot"},
        issues=issues,
        preload_refs=preload_refs,
    )
    for ref, links in sorted(note_links.items()):
        for link in (lk for lk in links if lk["kind"] != "url"):
            kind, to, anc = link["kind"], str(link["to"]), str(link.get("anchor") or "")
            origin = f"{ref} (#{sec})" if (sec := str(link.get("section") or "")) else ref
            if kind == "brain":
                _check_brain_link(ctx, to, anc, origin)
            elif kind == "record":
                _check_record_link(ctx, to, anc, origin)
            else:
                _check_local_link(ctx, to, anc, origin)
    if check_unused_brains:
        check_sibling_brains(store, cfg, issues, skip=ctx.referenced_sibs)


def _citation_ref(tok: str) -> tuple[str, str] | None:
    return refs.parse_record_ref(tok[4:] if tok.lower().startswith("urn:") else tok)


def _extract_alias_prefixes(aliases: Iterable[str]) -> set[str]:
    out: set[str] = set()
    for raw in aliases:
        bare = raw[4:] if raw.lower().startswith("urn:") else raw
        if (parsed := refs.parse_record_ref(bare)) is not None and parsed[0] not in _IDENTITY_PREFIXES:
            out.add(parsed[0])
    return out


def _preload_citations_from_sqlite(
    store: Store,
    con: sqlite3.Connection | None,
    brain_name: str,
    mem_sources: list[str],
    note_citations: dict[str, list[tuple[str, str]]],
    active_prefixes: set[str],
    *,
    citations_all: bool,
    source_refs: dict[str, set[str]],
    known_aliases: set[str],
) -> bool:
    if con is None:
        return False
    try:
        fresh_meta, _, any_stale = index.partition_freshness(
            con, store, mem_sources, include_notes=False, exact_sources=True, brain_name=brain_name
        )
        if any_stale:
            return False
        if citations_all:
            active_prefixes.update(_extract_alias_prefixes(f"{p}:x" for p in index.known_alias_prefixes(con)))
        wanted_by_src: dict[str, set[str]] = {}
        wanted_aliases: set[str] = set()
        for cands in note_citations.values():
            for _, tok in cands:
                if (parsed := _citation_ref(tok)) is None or parsed[0] not in active_prefixes:
                    continue
                if parsed[0] in fresh_meta:
                    wanted_by_src.setdefault(parsed[0], set()).add(f"{parsed[0]}:{parsed[1]}")
                wanted_aliases.update(refs.alias_variants(tok))
        for src, wanted in wanted_by_src.items():
            source_refs.setdefault(src, set()).update(index.lookup_existing_refs(con, src, wanted))
        if wanted_aliases:
            known_aliases.update(index.lookup_existing_aliases(con, wanted_aliases))
        return True
    except (sqlite3.Error, Error, OSError):
        return False


def _prepare_citation_prefixes(
    store: Store,
    con: sqlite3.Connection | None,
    brain_name: str,
    note_citations: dict[str, list[tuple[str, str]]],
    source_refs: dict[str, set[str]],
    known_aliases: set[str],
    known_sources: set[str],
    *,
    citations_all: bool,
    explicit_prefixes: tuple[str, ...],
    preload_refs: bool,
) -> set[str]:
    active_prefixes: set[str] = set(explicit_prefixes)
    if citations_all:
        active_prefixes.update(known_sources)
        active_prefixes.update(_extract_alias_prefixes(known_aliases))
    if not preload_refs:
        return active_prefixes
    mem_sources = valid_memory_sources(store, skipped=[])
    if citations_all:
        active_prefixes.update(mem_sources)
    if not _preload_citations_from_sqlite(
        store,
        con,
        brain_name,
        mem_sources,
        note_citations,
        active_prefixes,
        citations_all=citations_all,
        source_refs=source_refs,
        known_aliases=known_aliases,
    ):
        for src in mem_sources:
            source_refs.setdefault(src, set()).update(load_source_refs(store, src, aliases_out=known_aliases))
        if citations_all:
            active_prefixes.update(_extract_alias_prefixes(known_aliases))
    return active_prefixes


def check_note_citations(
    store: Store,
    note_citations: dict[str, list[tuple[str, str]]],
    note_links: dict[str, list[dict[str, Any]]],
    source_refs: dict[str, set[str]],
    known_aliases: set[str],
    known_sources: set[str],
    issues: IssueCollector,
    *,
    brain_name: str = "",
    citations_all: bool,
    explicit_prefixes: tuple[str, ...],
    preload_refs: bool,
    con: sqlite3.Connection | None = None,
) -> None:
    """Warn on unresolved inline `<prefix>:<id>` citations matching configured prefixes or known memory sources/aliases."""
    if not note_citations:
        return
    active_prefixes = _prepare_citation_prefixes(
        store,
        con,
        brain_name,
        note_citations,
        source_refs,
        known_aliases,
        known_sources,
        citations_all=citations_all,
        explicit_prefixes=explicit_prefixes,
        preload_refs=preload_refs,
    )
    if not active_prefixes:
        return
    for ref, cands in sorted(note_citations.items()):
        linked_records: set[tuple[str, str]] = set()
        for lk in note_links.get(ref, ()):
            if lk.get("kind") == "record":
                linked_records.add((str(lk.get("section") or ""), str(lk["to"])))
        for sec, tok in cands:
            if (parsed := _citation_ref(tok)) is None or parsed[0] not in active_prefixes:
                continue
            bare = f"{parsed[0]}:{parsed[1]}"
            if (sec, tok) in linked_records or (sec, bare) in linked_records:
                continue
            if bare not in source_refs.get(parsed[0], ()) and not any(
                v in known_aliases for v in refs.alias_variants(tok)
            ):
                origin = f"{ref} (#{sec})" if sec else ref
                issues.warn("citation", f"{origin}: warning: unresolved citation {tok}")
