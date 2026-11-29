"""Strictly read-only offline retrieval via offset-indexed SQLite FTS5 cache (`.bf/cache/index.sqlite3`) with JSONL fallback."""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable, Iterable
from contextlib import suppress
from typing import Any

from bf import config, engine, index, markdown, models, reader, records, refs
from bf.models import MAX_NOTE, Error, InputError, clean
from bf.query_scan import WORD_RE, fold_ascii, scan_fallback
from bf.storage import Store, relative


def _as_input[T](fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    try:
        return fn(*args, **kwargs)
    except Error as error:
        raise InputError(str(error)) from error


def _center_snippet(raw: str, terms: list[str], width: int) -> str:
    flat = re.sub(r"\s+", " ", raw).strip()
    if len(flat) <= width:
        return flat
    if terms:
        folded = fold_ascii(flat)
        pos = min((p for t in terms if (p := folded.find(t)) >= 0), default=-1)
        if pos >= 0:
            start = 0 if pos <= width // 3 else min(pos - width // 3, len(flat) - width)
            return flat[start : start + width]
    return flat[:width]


def _match_structured_snippet(rec: dict[str, Any], terms: list[str], width: int) -> tuple[str, str] | None:
    for key, tf, af in (("headings", "title", "id"), ("tasks", "text", "section")):
        for item in rec.get(key) or ():
            if isinstance(item, dict):
                txt = str(item.get(tf) or "")
                ft = fold_ascii(txt)
                if any(t in ft for t in terms):
                    return _center_snippet(txt, terms, width), str(item.get(af) or "")
    return None


def _match_text_snippet(rec: dict[str, Any], terms: list[str], width: int) -> tuple[str, str] | None:
    if not isinstance(txt := rec.get("text"), str) or not txt:
        return None
    folded_txt = fold_ascii(txt)
    pos = min((p for t in terms if (p := folded_txt.find(t)) >= 0), default=-1)
    if pos < 0:
        return None
    anc, cur = "", 0
    for heading in rec.get("headings") or ():
        if isinstance(heading, dict) and (t0 := heading.get("title")) and 0 <= (ix := txt.find(str(t0), cur)) <= pos:
            anc, cur = str(heading.get("id") or ""), ix + len(str(t0))
    return _center_snippet(txt, terms, width), anc


def _extract_snippet(rec: dict[str, Any], query_text: str, width: int = 240) -> tuple[str, str]:
    terms = [t for t in WORD_RE.findall(fold_ascii(query_text)) if len(t) >= 2] if query_text else []
    if terms:
        if hit := _match_structured_snippet(rec, terms, width):
            return hit
        if hit := _match_text_snippet(rec, terms, width):
            return hit
    fallback = str(rec.get("description") or rec.get("title") or rec.get("text") or rec.get("ref") or "")
    return _center_snippet(fallback, terms, width), ""


def _summary_row(rec: dict[str, Any], *, snippet: str = "", anchor: str = "", score: float = 0.0) -> dict[str, Any]:
    row: dict[str, Any] = {
        "ref": rec.get("ref", ""),
        "source": rec.get("source", ""),
        "kind": rec.get("kind", "memory"),
        "title": rec.get("title", ""),
    }
    if rtype := rec.get("type"):
        row["type"] = rtype
    if st := rec.get("status"):
        row["status"] = st
    if upd := rec.get("updated") or rec.get("created"):
        row["updated"] = upd
    if score:
        row["score"] = score
    desc = str(rec.get("description") or "")
    if desc:
        row["description"] = desc
    if snippet and snippet != desc:
        row["snippet"] = snippet
    return {**row, "anchor": anchor} if anchor else row


def _resolve_memories_path_scope(rest: str, scope: str, kind: str, mem_set: frozenset[str]) -> tuple[str, str, str]:
    if "/" in rest:
        raise InputError(f"invalid scope {scope!r}")
    src = rest.removesuffix(".jsonl")
    if src == "_notes":
        if kind == "memory":
            raise InputError("scope 'memories/_notes.jsonl' conflicts with --kind memory")
        return "note", "", ""
    if src not in mem_set:
        raise InputError(f"unknown memory source {src!r} in --scope")
    if kind == "note":
        raise InputError(f"memory source {src!r} conflicts with --kind note")
    return "memory", src, ""


def _resolve_scope(scope: str, kind: str, cfg: config.Config, mem_sources: list[str]) -> tuple[str, str, str]:
    """Validate `--scope` + `--kind`, returning `(effective_kind, source_filter, ref_prefix)` or raising `InputError`."""
    if not scope:
        return kind, "", ""
    cl = scope.strip().rstrip("/")
    if not cl:
        raise InputError("scope must be nonempty")
    _as_input(relative, cl)
    notes_set = frozenset(cfg.notes)
    mem_set = frozenset(mem_sources) | {lp.ingest for lp in cfg.loops.values() if lp.ingest}

    if cl == "memories":
        if kind == "note":
            raise InputError("scope 'memories' conflicts with --kind note")
        return "memory", "", ""
    if cl.startswith("memories/"):
        return _resolve_memories_path_scope(cl.removeprefix("memories/"), scope, kind, mem_set)
    head = cl.split("/", 1)[0]
    if head in notes_set:
        if kind == "memory":
            raise InputError(f"note scope {scope!r} conflicts with --kind memory")
        return "note", head, (cl if "/" in cl else "")
    if "/" not in cl and cl in mem_set:
        if kind == "note":
            raise InputError(f"memory source {cl!r} conflicts with --kind note")
        return "memory", cl, ""
    raise InputError(f"unknown scope {scope!r}; expected a note folder/path or declared memory source")


def _normalize_exclude(raw_items: Iterable[str]) -> set[str]:
    out: set[str] = set()
    for raw in raw_items:
        val = raw.strip().rstrip("/")
        if not val:
            raise InputError("--exclude must be nonempty")
        if val.startswith("memories/"):
            val = val.removeprefix("memories/").removesuffix(".jsonl")
        if not models.NAME_RE.fullmatch(val):
            raise InputError(f"invalid --exclude source {raw!r}")
        out.add(val)
    return out


def _lookup_record_for_link(store: Store, src: str, bare: str) -> dict[str, Any] | None:
    target_rec: dict[str, Any] | None = None
    if (con := index.open_readonly(store)) is not None:
        try:
            if index.is_source_fresh(con, store, src, records.memory_file(src)):
                target_rec = index.lookup_ref(con, store, bare)
        except (sqlite3.Error, index.IndexStaleError, Error):
            pass
        finally:
            con.close()
    if target_rec is None and (hit := reader.find_record_scan(store, src, bare)) is not None:
        return hit[1]
    return target_rec


def _expand_record_aliases(target_rec: dict[str, Any], cands: list[str]) -> None:
    if isinstance(r := target_rec.get("ref"), str) and r:
        cands.append(r)
    if isinstance(ent := target_rec.get("entity"), str) and ent:
        cands.extend(refs.alias_variants(ent))
    for al in target_rec.get("aliases") or ():
        if isinstance(al, str) and al:
            cands.extend(refs.alias_variants(al))


def _normalize_links_to(store: Store, cfg: config.Config, raw: str) -> tuple[str, ...]:
    target = _as_input(clean, raw.strip(), "--links-to")
    bare = refs.strip_local_uri(target, cfg.name)
    if not bare:
        raise InputError("--links-to target must be nonempty")
    cands: list[str] = list(refs.alias_variants(bare))
    if refs.is_allowed_note_path(bare, cfg.notes) and not bare.endswith(".md"):
        cands.extend(ext for ext in (f"{bare}.md", f"{bare}/index.md") if store.exists(ext))
    target_rec: dict[str, Any] | None = None
    note_cand = next((c for c in cands if refs.is_allowed_note_path(c, cfg.notes) and store.exists(c)), "")
    if note_cand:
        with suppress(Error, OSError):
            target_rec = markdown.compile_note(
                note_cand, store.read(note_cand, MAX_NOTE), brain_name=cfg.name, note_dirs=cfg.notes
            )
    elif (rec_parts := refs.parse_record_ref(bare, cfg.reserved_sources)) is not None:
        target_rec = _lookup_record_for_link(store, rec_parts[0], bare)
    if target_rec is None and (al_hit := reader.find_by_alias(store, bare)) is not None:
        target_rec = al_hit[1]
    if target_rec is not None:
        _expand_record_aliases(target_rec, cands)
    return tuple(dict.fromkeys(cands))


def validate_query_args(
    query_text: str | None = None,
    *,
    kind: str = "",
    scope: str = "",
    rtype: str = "",
    status: str = "",
    tag: str = "",
    since: str = "",
    links_to: str = "",
    exclude: Iterable[str] = (),
    limit: int = 20,
    all_items: bool = False,
) -> tuple[str, str, set[str]]:
    """Validate brain-independent `bf query` arguments, returning `(clean_query, since_key, exclude_set)`."""
    if scope and not scope.strip():
        raise InputError("scope must be nonempty")
    for flag, val in (("--type", rtype), ("--status", status), ("--tag", tag), ("--links-to", links_to)):
        if val and not val.strip():
            raise InputError(f"{flag} must be nonempty")
    q_clean = _as_input(clean, query_text, "query") if query_text is not None else ""
    if q_clean:
        index.build_fts_query(q_clean)
    if not any((q_clean, kind, scope.strip(), rtype, status, tag, since, links_to)):
        raise InputError(
            "pass QUERY or at least one filter (--kind, --scope, --type, --status, --tag, --since, --links-to)"
        )
    if not all_items and (limit < 1 or limit > 5000):
        raise InputError("limit must be between 1 and 5000")
    if kind not in {"", "note", "memory"}:
        raise InputError("kind must be 'note' or 'memory'")
    since_key = ""
    if since:
        since_norm = _as_input(models.normalize_iso_date_or_time, since, "--since")
        since_key = models.ts_key(since_norm, start_of_day=True)
    excl_set = _normalize_exclude(exclude)
    return q_clean, since_key, excl_set


def _open_scoped_index(
    store: Store, eff_kind: str, source_filter: str, mem_sources: list[str], excl_set: set[str]
) -> tuple[sqlite3.Connection | None, bool]:
    # Check freshness per source so one stale source does not invalidate others.
    if eff_kind == "note":
        con, _, _, stale_idx = index.open_with_freshness(store, (), include_notes=True, exact_sources=False)
    elif eff_kind == "memory" and source_filter:
        con, _, _, stale_idx = index.open_with_freshness(
            store, (source_filter,), include_notes=False, exact_sources=False
        )
    elif eff_kind == "memory":
        con, _, _, stale_idx = index.open_with_freshness(
            store, mem_sources, include_notes=False, exact_sources=True, ignore_sources=excl_set
        )
    else:
        con, _, _, stale_idx = index.open_with_freshness(
            store, mem_sources, include_notes=True, exact_sources=True, ignore_sources=excl_set
        )
    return con, stale_idx


def query(
    store: Store,
    query_text: str | None = None,
    *,
    kind: str = "",
    scope: str = "",
    rtype: str = "",
    status: str = "",
    tag: str = "",
    since: str = "",
    links_to: str = "",
    exclude: Iterable[str] = (),
    all_sources: bool = False,
    limit: int = 20,
    all_items: bool = False,
) -> dict[str, Any]:
    """Read-only ranked BM25 FTS5 & structured query over notes and `memories/*.jsonl`."""
    q_clean, since_key, excl_set = validate_query_args(
        query_text,
        kind=kind,
        scope=scope,
        rtype=rtype,
        status=status,
        tag=tag,
        since=since,
        links_to=links_to,
        exclude=exclude,
        limit=limit,
        all_items=all_items,
    )

    cfg = config.load(store)
    mem_sources = records.valid_memory_sources(store, reserved=cfg.reserved_sources)
    eff_kind, source_filter, ref_prefix = _resolve_scope(scope, kind, cfg, mem_sources)
    default_excl: list[str] = []
    if cfg.search_exclude and not all_sources and not source_filter and eff_kind != "note":
        default_excl = sorted(set(cfg.search_exclude))
        excl_set.update(default_excl)
    links_to_cands = _normalize_links_to(store, cfg, links_to) if links_to else ()
    eff_limit = None if all_items else limit

    con, stale_idx = _open_scoped_index(store, eff_kind, source_filter, mem_sources, excl_set)
    hits: list[tuple[dict[str, Any], float]] = []
    trunc = False
    eng_name = "scan"
    if con is not None:
        try:
            if not stale_idx:
                hits, trunc = index.search_fts(
                    con,
                    store,
                    query_text=q_clean,
                    kind=eff_kind,
                    source=source_filter,
                    ref_prefix=ref_prefix,
                    rtype=rtype.strip(),
                    status=status.strip(),
                    tag=tag.strip(),
                    since_key=since_key,
                    links_to=links_to_cands,
                    exclude=excl_set,
                    limit=eff_limit,
                )
                eng_name = "fts5"
        except (sqlite3.Error, index.IndexStaleError, Error):
            stale_idx = True
        finally:
            con.close()
    if eng_name != "fts5":
        hits, trunc = scan_fallback(
            store,
            brain_name=cfg.name,
            query_text=q_clean,
            kind=eff_kind,
            source=source_filter,
            ref_prefix=ref_prefix,
            rtype=rtype.strip(),
            status=status.strip(),
            tag=tag.strip(),
            since_key=since_key,
            links_to=links_to_cands,
            exclude=excl_set,
            mem_sources=mem_sources,
            limit=eff_limit,
        )

    items = []
    for rec, score in hits:
        snip, anc = _extract_snippet(rec, q_clean) if q_clean else ("", "")
        items.append(_summary_row(rec, snippet=snip, anchor=anc, score=score))

    unbuilt: list[str] = []
    if eff_kind in {"", "note"}:
        all_unbuilt = engine.unbuilt_note_dirs(store, cfg.notes, fast=True)
        unbuilt = (
            [d for d in all_unbuilt if d == source_filter]
            if (source_filter and source_filter in cfg.notes)
            else all_unbuilt
        )

    return {
        "ok": True,
        "brain": cfg.name,
        "engine": eng_name,
        **({"query": q_clean} if q_clean else {}),
        **({"excluded_sources": default_excl} if default_excl else {}),
        "count": len(items),
        "truncated": trunc,
        "items": items,
        **({"unbuilt_notes": unbuilt} if unbuilt else {}),
        **({"index_stale": True} if stale_idx else {}),
    }
