"""Cross-brain, record, note, and heading-anchor link verification helpers for `bf check`."""

from __future__ import annotations

import sqlite3
from contextlib import closing, suppress
from dataclasses import dataclass, field
from typing import Any

from bf import config, index, markdown, models, records, refs
from bf.models import Error
from bf.storage import Store

_WARN_FORGOTTEN = "snapshot_or_forgotten"
_NO_FRAG = "record links do not support #anchor fragments"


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


@dataclass
class _LinkContext:
    store: Store
    cfg: config.Config
    reserved: frozenset[str]
    anchors: dict[tuple[str, str], set[str]]
    source_refs: dict[str, set[str]]
    forgotten_map: dict[str, set[str]]
    exists_cache: dict[str, bool]
    snap_srcs: set[str]
    issues: IssueCollector
    preload_refs: bool = False
    siblings: dict[str, tuple[Store, config.Config] | None] = field(default_factory=dict)
    sib_errs: dict[str, str] = field(default_factory=dict)
    sib_refs: dict[tuple[str, str], set[str]] = field(default_factory=dict)
    referenced_sibs: set[str] = field(default_factory=set)


def load_source_refs(store: Store, source: str) -> set[str]:
    """Read all `ref` strings from `memories/<source>.jsonl`, ignoring missing or unreadable files."""
    ref_set: set[str] = set()
    with (
        suppress(FileNotFoundError, Error, OSError),
        closing(records.iter_jsonl(store, records.memory_file(source), check_duplicates=False)) as rows,
    ):
        for _, obj in rows:
            if isinstance(r := obj.get("ref"), str) and r:
                ref_set.add(r)
    return ref_set


def _resolve_sibling(
    ctx: _LinkContext, alias: str, origin: str, *, warn_only: bool = False
) -> tuple[Store, config.Config] | None:
    if alias not in ctx.siblings:
        ctx.siblings[alias] = None
        try:
            sib_store = config.resolve_brain(ctx.store, ctx.cfg, alias)
            ctx.siblings[alias] = (sib_store, config.load(sib_store))
        except Error as err:
            ctx.sib_errs[alias] = str(err)
    if ctx.siblings[alias] is None and (err_msg := ctx.sib_errs.get(alias)):
        if warn_only:
            ctx.issues.add(ctx.issues.warnings, "brain", f"{origin}: warning: {err_msg}")
        else:
            ctx.issues.add(ctx.issues.errors, "link", f"{origin}: {err_msg}")
    return ctx.siblings[alias]


def _check_anchor(ctx: _LinkContext, target: Store, brain_key: str, rel: str, anc: str, origin: str) -> None:
    if not rel.endswith(".md"):
        return
    key = (brain_key, rel)
    if key not in ctx.anchors:
        try:
            ctx.anchors[key] = markdown.anchor_ids(rel, target.read(rel, models.MAX_NOTE))
        except (Error, OSError) as err:
            msg = str(err) if isinstance(err, Error) else f"{rel}: unreadable file"
            ctx.issues.add(ctx.issues.errors, "link", f"{origin}: {msg}")
            return
    if anc not in ctx.anchors[key]:
        tgt = f"cross-brain anchor bf://{brain_key}/{rel}#{anc}" if brain_key else f"anchor #{anc} in {rel}"
        ctx.issues.add(ctx.issues.errors, "link", f"{origin}: missing {tgt}")


def _preload_note_record_refs(
    store: Store,
    note_links: dict[str, list[dict[str, Any]]],
    reserved: frozenset[str],
    source_refs: dict[str, set[str]],
) -> None:
    wanted_by_src: dict[str, set[str]] = {}
    for links in note_links.values():
        for link in links:
            if link["kind"] == "record" and not link.get("anchor"):
                to_r = str(link["to"])
                if (parsed_w := refs.parse_record_ref(to_r, reserved)) is not None:
                    wanted_by_src.setdefault(parsed_w[0], set()).add(to_r)
    if wanted_by_src and (con := index.open_readonly(store)) is not None:
        try:
            for src, wanted in wanted_by_src.items():
                with suppress(sqlite3.Error, Error, OSError):
                    if index.is_source_fresh(con, store, src, records.memory_file(src)):
                        source_refs[src] = index.lookup_existing_refs(con, src, wanted)
        finally:
            con.close()


def _check_brain_link(ctx: _LinkContext, to: str, anc: str, origin: str) -> None:
    sib_name, _, rest = to.removeprefix("bf://").partition("/")
    ctx.referenced_sibs.add(sib_name)
    if (sib_pair := _resolve_sibling(ctx, sib_name, origin, warn_only=False)) is None:
        return
    sib, sib_cfg = sib_pair
    if (parsed_r := refs.parse_record_ref(rest, sib_cfg.reserved_sources)) is not None:
        if anc:
            ctx.issues.add(ctx.issues.errors, "link", f"{origin}: {_NO_FRAG}")
            return
        s_key = (sib_name, parsed_r[0])
        if s_key not in ctx.sib_refs:
            ctx.sib_refs[s_key] = load_source_refs(sib, parsed_r[0])
        if rest not in ctx.sib_refs[s_key]:
            ctx.issues.add(ctx.issues.errors, "link", f"{origin}: broken cross-brain link bf://{sib_name}/{rest}")
    elif not refs.is_allowed_note_path(rest, sib_cfg.notes) or not sib.exists(rest):
        ctx.issues.add(ctx.issues.errors, "link", f"{origin}: broken cross-brain link bf://{sib_name}/{rest}")
    elif anc:
        _check_anchor(ctx, sib, sib_name, rest, anc, origin)


def _check_record_link(ctx: _LinkContext, to: str, anc: str, origin: str) -> None:
    if anc:
        ctx.issues.add(ctx.issues.errors, "link", f"{origin}: {_NO_FRAG}")
        return
    parsed_r = refs.parse_record_ref(to, ctx.reserved)
    if parsed_r is None:
        ctx.issues.add(ctx.issues.errors, "link", f"{origin}: invalid record link {to}")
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
                ctx.issues.add(ctx.issues.errors, "link", f"{origin}: {err}")
        if src in ctx.snap_srcs or to in ctx.forgotten_map.get(src, ()):
            ctx.issues.add(
                ctx.issues.warnings,
                _WARN_FORGOTTEN,
                f"{origin}: warning: missing record target {to} (snapshot or forgotten)",
            )
        else:
            ctx.issues.add(ctx.issues.errors, "link", f"{origin}: broken link to {to}")


def _check_local_link(ctx: _LinkContext, to: str, anc: str, origin: str) -> None:
    if not refs.is_allowed_link_path(to, ctx.cfg.notes):
        ctx.issues.add(
            ctx.issues.errors, "link", f"{origin}: link target {to} must be a non-private brain file without dotfiles"
        )
    elif not ctx.exists_cache.setdefault(to, to in ctx.exists_cache or ctx.store.exists(to)):
        ctx.issues.add(ctx.issues.errors, "link", f"{origin}: broken link to {to}")
    elif anc:
        _check_anchor(ctx, ctx.store, "", to, anc, origin)


def check_sibling_brains(store: Store, cfg: config.Config, issues: IssueCollector) -> None:
    """Warn on any declared `bf.yaml brains:` alias that cannot be resolved."""
    for alias in cfg.brains:
        try:
            sib_store = config.resolve_brain(store, cfg, alias)
            config.load(sib_store)
        except Error as err:
            issues.add(issues.warnings, "brain", f"bf.yaml brains.{alias}: warning: {err}")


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
) -> None:
    """Validate all non-URL outgoing note links and optionally warn on unreferenced sibling brain aliases."""
    reserved = cfg.reserved_sources
    if preload_refs:
        _preload_note_record_refs(store, note_links, reserved, source_refs)
    ctx = _LinkContext(
        store=store,
        cfg=cfg,
        reserved=reserved,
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
        for alias in cfg.brains:
            if alias not in ctx.referenced_sibs:
                _resolve_sibling(ctx, alias, f"bf.yaml brains.{alias}", warn_only=True)
