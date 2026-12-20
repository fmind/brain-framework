"""Strictly read-only offline retrieval via offset-indexed SQLite FTS5 cache (`.bf/cache/index.sqlite3`) with JSONL fallback."""

from __future__ import annotations

import re
import sqlite3
import unicodedata
from collections.abc import Iterable, Sequence
from contextlib import closing, suppress
from typing import Any

from bf import config, engine, index, markdown, models, reader_io, refs
from bf.index import WORD_RE, QuerySpec
from bf.models import MAX_NOTE, NOTE_DIRS, NOTES_FILE, Error, InputError, as_input, clean
from bf.storage import Store, iter_jsonl, memory_file, relative, valid_memory_sources

_MAX_SCOPES = 100
_CLOSED_ACTION_STATUSES = frozenset(("done", "cancelled"))


def fold_ascii(value: str) -> str:
    """Fold Latin combining diacritics (`0x0300..0x036F`) while preserving Hangul and Japanese dakuten/handakuten."""
    stripped = "".join(ch for ch in unicodedata.normalize("NFD", value) if not (0x0300 <= ord(ch) <= 0x036F))
    return unicodedata.normalize("NFC", stripped).lower()


def _find_folded_offset(text: str, needles: Sequence[str], *, folded: str | None = None) -> int:
    """Find the earliest match of `needles` in `fold_ascii(text)` and map it back to an exact index in `text`."""
    fld = fold_ascii(text) if folded is None else folded
    pos = min((p for n in needles if (p := fld.find(n)) >= 0), default=-1)
    if pos < 0 or len(fld) == len(text):
        return pos
    out_idx = 0
    for src_idx, ch in enumerate(text):
        if 0x0300 <= ord(ch) <= 0x036F:
            continue
        step = len(fold_ascii(ch))
        if pos < out_idx + step:
            return src_idx
        out_idx += step
    return len(text)


def _center_snippet(raw: str, terms: list[str], width: int) -> str:
    flat = unicodedata.normalize("NFC", re.sub(r"\s+", " ", raw).strip())
    if len(flat) <= width:
        return flat
    if terms and (pos := _find_folded_offset(flat, terms)) >= 0:
        start = 0 if pos <= width // 3 else min(pos - width // 3, len(flat) - width)
        return flat[start : start + width]
    return flat[:width]


def _heading_offsets(headings: Sequence[dict[str, Any]], folded_body: str) -> list[int]:
    starts: list[int] = []
    cur = 0
    for h in headings:
        fh = fold_ascii(str(h.get("title") or ""))
        if folded_body and fh and (ix := folded_body.find(fh, cur)) >= 0:
            starts.append(ix)
            cur = ix + len(fh)
        else:
            starts.append(-1)
    return starts


def _section_span_and_bytes(
    headings: Sequence[dict[str, Any]], starts: Sequence[int], idx: int, lvl: int, body_txt: str, title: str
) -> tuple[str, int]:
    start = starts[idx]
    if start < 0 or not body_txt:
        return "", len(title.encode("utf-8")) if title else 0
    next_start = next((s for s in starts[idx + 1 :] if s >= start), len(body_txt))
    end_sec = next(
        (
            starts[j]
            for j in range(idx + 1, len(headings))
            if int(headings[j].get("level") or 0) <= lvl and starts[j] >= start
        ),
        len(body_txt),
    )
    return body_txt[start:next_start], len(body_txt[start:end_sec].encode("utf-8"))


def _score_section_matches(
    rec: dict[str, Any], terms: list[str], phrase: str, width: int
) -> tuple[str, str, int, list[str]] | None:
    headings = [h for h in (rec.get("headings") or ()) if isinstance(h, dict)]
    if not headings:
        return None
    body_txt = unicodedata.normalize("NFC", raw_txt) if isinstance(raw_txt := rec.get("text"), str) else ""
    starts = _heading_offsets(headings, fold_ascii(body_txt) if body_txt else "")
    tasks_by_sec: dict[str, list[str]] = {}
    for item in rec.get("tasks") or ():
        if isinstance(item, dict) and (t_txt := str(item.get("text") or "")):
            tasks_by_sec.setdefault(str(item.get("section") or ""), []).append(t_txt)

    scored: list[tuple[tuple[int, int, int, int], str, int, str]] = []
    for idx, h in enumerate(headings):
        lvl = int(h.get("level") or 0)
        if lvl < 2:
            continue
        hid, title = str(h.get("id") or ""), str(h.get("title") or "")
        leaf_text, sec_bytes = _section_span_and_bytes(headings, starts, idx, lvl, body_txt, title)
        sec_tasks = " ".join(tasks_by_sec.get(hid, ()))
        f_combined = fold_ascii(" ".join((title, leaf_text, sec_tasks)))
        distinct_all = sum(1 for t in terms if t in f_combined)
        if distinct_all == 0:
            continue
        has_phrase = int(bool(phrase and phrase in f_combined))
        distinct_title = sum(1 for t in terms if t in fold_ascii(title))
        preview = leaf_text or (f"{title} {sec_tasks}".strip() if sec_tasks else title)
        needles = [phrase, *terms] if (phrase and phrase in fold_ascii(preview)) else terms
        scored.append(
            ((distinct_all, has_phrase, distinct_title, -idx), hid, sec_bytes, _center_snippet(preview, needles, width))
        )

    if not scored:
        return None
    scored.sort(key=lambda row: row[0], reverse=True)
    _, best_anc, best_bytes, best_snip = scored[0]
    seen_anc = {best_anc}
    extras: list[str] = []
    for _, hid, _, _ in scored[1:]:
        if hid and hid not in seen_anc:
            seen_anc.add(hid)
            extras.append(hid)
            if len(extras) == 2:
                break
    return best_snip, best_anc, best_bytes, extras


def _extract_match_context(rec: dict[str, Any], query_text: str, width: int = 240) -> tuple[str, str, int, list[str]]:
    raw_tokens = WORD_RE.findall(fold_ascii(query_text)) if query_text else []
    terms = [t for t in raw_tokens if len(t) >= 2] or raw_tokens
    phrase = " ".join(terms) if len(terms) >= 2 else ""
    if terms:
        if hit := _score_section_matches(rec, terms, phrase, width):
            return hit
        needles = [phrase, *terms] if phrase else terms
        for item in rec.get("tasks") or ():
            if isinstance(item, dict) and (txt := str(item.get("text") or "")):
                ft = fold_ascii(txt)
                if any(t in ft for t in terms):
                    return _center_snippet(txt, needles, width), "", 0, []
        if isinstance(txt := rec.get("text"), str) and txt:
            ft = fold_ascii(txt)
            if any(t in ft for t in terms):
                pick = [phrase, *terms] if (phrase and phrase in ft) else terms
                return _center_snippet(txt, pick, width), "", 0, []
    fallback = str(rec.get("description") or rec.get("title") or rec.get("text") or rec.get("ref") or "")
    return _center_snippet(fallback, terms, width), "", 0, []


def _summary_row(
    rec: dict[str, Any],
    *,
    snippet: str = "",
    anchor: str = "",
    section_bytes: int = 0,
    extra_anchors: Sequence[str] = (),
    score: float = 0.0,
) -> dict[str, Any]:
    desc = str(rec.get("description") or "")
    opt = {
        "type": rec.get("type"),
        "status": rec.get("status"),
        "superseded_by": rec.get("superseded_by"),
        "updated": models.effective_record_ts(rec),
        "score": score,
        "description": desc,
        "snippet": snippet if snippet != desc else "",
        "anchor": anchor,
        "section_bytes": section_bytes if (anchor and section_bytes > 0) else 0,
        "anchors": [anchor, *extra_anchors] if (anchor and extra_anchors) else [],
    }
    return {
        "ref": rec.get("ref", ""),
        "source": rec.get("source", ""),
        "kind": rec.get("kind", "memory"),
        "title": rec.get("title", ""),
        **{k: v for k, v in opt.items() if v},
        **({"bytes": len(txt.encode("utf-8"))} if isinstance(txt := rec.get("text"), str) else {}),
    }


def _field_matches(words: list[str], word_set: set[str], joined: str, kind: str, val: str) -> bool:
    if kind == "word":
        return val in word_set
    if kind == "prefix":
        return any(w.startswith(val) for w in words)
    return f" {val} " in f" {joined} "


def _ref_matches(ref: str, ref_prefix: str) -> bool:
    if not ref_prefix:
        return True
    if ref_prefix.endswith(".md"):
        return ref == ref_prefix
    return ref in {ref_prefix, f"{ref_prefix}.md", f"{ref_prefix}/index.md"} or ref.startswith(f"{ref_prefix}/")


def _sort_scan_matches(matches: list[tuple[float, str, str, dict[str, Any]]], *, has_clauses: bool) -> None:
    matches.sort(key=lambda x: x[2])
    matches.sort(key=lambda x: x[1], reverse=True)
    if has_clauses:
        matches.sort(key=lambda x: -x[0])
    else:
        matches.sort(key=lambda x: 0 if x[3].get("kind") == "note" else 1)


def _scope_coverage(scopes: Sequence[tuple[str, str, str]]) -> tuple[bool, bool, set[str]]:
    need_notes = not scopes or any(sk == "note" for sk, _, _ in scopes)
    broad_mem = not scopes or any(sk == "memory" and not ss for sk, ss, _ in scopes)
    explicit_mems = {ss for sk, ss, _ in scopes if sk == "memory" and ss}
    return need_notes, broad_mem, explicit_mems


def _select_scan_files(store: Store, spec: QuerySpec, mem_sources: list[str]) -> list[str]:
    files: list[str] = []
    need_notes, broad_mem, allowed_mems = _scope_coverage(spec.scopes)
    if need_notes and store.exists(NOTES_FILE):
        files.append(NOTES_FILE)
    if broad_mem or allowed_mems:
        files.extend(
            memory_file(src) for src in mem_sources if src not in spec.exclude and (broad_mem or src in allowed_mems)
        )
    return files


def _matches_filters(
    rec: dict[str, Any], rk: str, rs: str, rr: str, spec: QuerySpec, links_to_set: frozenset[str]
) -> tuple[bool, str]:
    if rs in spec.exclude:
        return False, ""
    if spec.scopes and not any(
        (not sk or rk == sk) and (not ss or rs == ss) and (not sp or _ref_matches(rr, sp)) for sk, ss, sp in spec.scopes
    ):
        return False, ""
    if (spec.rtype and str(rec.get("type") or "") != spec.rtype) or (
        spec.status and str(rec.get("status") or "") != spec.status
    ):
        return False, ""
    if (
        spec.exclude_closed_actions
        and rk == "note"
        and rs == "actions"
        and str(rec.get("status") or "") in _CLOSED_ACTION_STATUSES
    ):
        return False, ""
    if spec.tag and spec.tag not in (rec.get("tags") or ()):
        return False, ""
    sort_ts = models.ts_key(models.effective_record_ts(rec))
    if (spec.since_key and sort_ts < spec.since_key) or (spec.until_key and (not sort_ts or sort_ts > spec.until_key)):
        return False, ""
    if links_to_set and not any(
        isinstance(lk, dict)
        and isinstance(lk.get("to"), str)
        and any(t in links_to_set for t in refs.link_match_targets(str(lk.get("kind") or ""), str(lk["to"])))
        for lk in (rec.get("links") or ())
    ):
        return False, ""
    return True, sort_ts


def _score_record(rec: dict[str, Any], rk: str, rr: str, clauses: Sequence[tuple[str, str]]) -> float | None:
    if not clauses:
        return 0.0
    fields = (
        (10.0, WORD_RE.findall(fold_ascii(str(rec.get("title") or "")))),
        (5.0, WORD_RE.findall(fold_ascii(str(rec.get("description") or "")))),
        (3.0, WORD_RE.findall(fold_ascii(" ".join(str(x) for x in (rec.get("tags") or ()))))),
        (4.0, WORD_RE.findall(fold_ascii(" ".join(refs.record_aliases(rec))))),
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


def _scan_fallback(
    store: Store, spec: QuerySpec, mem_sources: list[str]
) -> tuple[list[tuple[dict[str, Any], float]], bool]:
    """Read-only JSONL fallback when `.bf/cache/index.sqlite3` is absent or stale (bounded top-K memory, zero disk mutation)."""
    clauses = index.parse_query_clauses(spec.query_text, fold=fold_ascii) if spec.query_text else []
    if spec.query_text and not clauses:
        return [], False
    links_to_set = frozenset(spec.links_to)
    matches: list[tuple[float, str, str, dict[str, Any]]] = []
    scanned = 0
    for path in _select_scan_files(store, spec, mem_sources):
        rk = "note" if path == NOTES_FILE else "memory"
        with suppress(FileNotFoundError), closing(iter_jsonl(store, path, check_duplicates=False)) as rows:
            for _, rec in rows:
                models.check_scan_limit(scanned := scanned + 1)
                rs, rr = str(rec.get("source") or ""), str(rec.get("ref") or "")
                ok, sort_ts = _matches_filters(rec, rk, rs, rr, spec, links_to_set)
                if not ok or (score := _score_record(rec, rk, rr, clauses)) is None:
                    continue
                matches.append((score, sort_ts, rr, rec))
                if spec.limit is not None and len(matches) > max(spec.limit * 4, 200):
                    _sort_scan_matches(matches, has_clauses=bool(clauses))
                    del matches[spec.limit + 1 :]
    _sort_scan_matches(matches, has_clauses=bool(clauses))
    trunc = spec.limit is not None and len(matches) > spec.limit
    picked = matches[: spec.limit] if spec.limit is not None else matches
    return [(rec, round(sc, 4)) for sc, _, _, rec in picked], trunc


def _classify_scope(cl: str, scope: str, mem_set: frozenset[str]) -> tuple[str, str, str, str]:
    if cl == "memories":
        return "memory", "", "", "scope 'memories'"
    if cl.startswith("memories/"):
        rest = cl.removeprefix("memories/")
        if "/" in rest:
            raise InputError(f"invalid scope {scope!r}")
        src = rest.removesuffix(".jsonl")
        if src == "_notes":
            return "note", "", "", "scope 'memories/_notes.jsonl'"
        if src not in mem_set:
            raise InputError(f"unknown memory source {src!r} in --scope")
        return "memory", src, "", f"memory source {src!r}"
    head = cl.split("/", 1)[0]
    if head in NOTE_DIRS:
        return "note", head, (cl if "/" in cl else ""), f"note scope {scope!r}"
    if "/" not in cl and cl in mem_set:
        return "memory", cl, "", f"memory source {cl!r}"
    raise InputError(f"unknown scope {scope!r}; expected a note folder/path or declared memory source")


def _resolve_scope(
    scope: str, kind: str, cfg: config.Config, mem_sources: list[str], *, view: config.ViewSpec | None = None
) -> tuple[str, str, str]:
    """Validate `--scope` + `--kind`, returning `(effective_kind, source_filter, ref_prefix)` or raising `InputError`."""
    cl = scope.strip().rstrip("/")
    if not cl:
        raise InputError("scope must be nonempty")
    as_input(relative, cl)
    if view is not None:
        mem_set = frozenset(view.sources)
    else:
        mem_set = frozenset(mem_sources) | {lp.ingest for lp in cfg.loops.values() if lp.ingest} | set(cfg.sources)
    eff_kind, src, pfx, label = _classify_scope(cl, scope, mem_set)
    if kind and kind != eff_kind:
        raise InputError(f"{label} conflicts with --kind {kind}")
    return eff_kind, src, pfx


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


def _normalize_links_to(store: Store, cfg: config.Config, raw: str, ctx: reader_io.ReadCtx) -> tuple[str, ...]:
    target = as_input(clean, raw.strip(), "--links-to")
    is_url = target.lower().startswith(("http://", "https://", "mailto:", "urn:"))
    bare = refs.strip_local_uri(target, strip_anchor=not is_url)
    if not bare:
        raise InputError("--links-to target must be nonempty")
    cands: list[str] = list(refs.alias_variants(bare))
    cands.extend(
        c
        for c in refs.note_candidates(bare)
        if c != bare and (ctx.view is None or ctx.view.allows_note(c)) and store.exists(c)
    )
    target_rec: dict[str, Any] | None = None
    note_cand = next(
        (
            c
            for c in cands
            if refs.is_allowed_note_path(c) and (ctx.view is None or ctx.view.allows_note(c)) and store.exists(c)
        ),
        "",
    )
    if note_cand:
        with suppress(Error, OSError):
            target_rec = markdown.compile_note(
                note_cand,
                store.read(note_cand, MAX_NOTE),
                brain_name=cfg.name,
                sibling_roots=config.sibling_rel_roots(store.root, cfg.brains),
            )
    elif (found_rec := reader_io.lookup_direct_record(store, bare, _ctx=ctx)) is not None:
        target_rec = found_rec[1]
    if target_rec is None and (al_hit := reader_io.find_by_alias(store, bare, _ctx=ctx)) is not None:
        target_rec = al_hit[1]
    if target_rec is not None:
        if isinstance(r := target_rec.get("ref"), str) and r:
            cands.append(r)
        for al in refs.record_aliases(target_rec):
            cands.extend(refs.alias_variants(refs.strip_local_uri(al, strip_anchor=False)))
    return tuple(dict.fromkeys(cands))


def _normalize_scopes(scope: str | Sequence[str]) -> tuple[str, ...]:
    items = (scope,) if isinstance(scope, str) and scope else (() if isinstance(scope, str) else tuple(scope))
    if any(not raw.strip() for raw in items):
        raise InputError("scope must be nonempty")
    if len(items) > _MAX_SCOPES:
        raise InputError(f"too many --scope values (max {_MAX_SCOPES})")
    return items


def _resolve_scopes(
    scopes: Sequence[str], kind: str, cfg: config.Config, mem_sources: list[str], *, view: config.ViewSpec | None = None
) -> tuple[tuple[str, str, str], ...]:
    if not scopes:
        return ((kind, "", ""),) if kind else ()
    return tuple(dict.fromkeys(_resolve_scope(sc, kind, cfg, mem_sources, view=view) for sc in scopes))


def validate_query_args(
    query_text: str | None = None,
    *,
    kind: str = "",
    scope: str | Sequence[str] = "",
    rtype: str = "",
    status: str = "",
    tag: str = "",
    since: str = "",
    until: str = "",
    links_to: str = "",
    exclude: Iterable[str] = (),
    limit: int = 20,
    all_items: bool = False,
) -> tuple[str, str, str, tuple[str, ...], set[str]]:
    """Validate brain-independent `bf query` arguments, returning `(clean_query, since_key, until_key, scopes, exclude_set)`."""
    raw_scopes = _normalize_scopes(scope)
    for flag, val in (("--type", rtype), ("--status", status), ("--tag", tag), ("--links-to", links_to)):
        if val and not val.strip():
            raise InputError(f"{flag} must be nonempty")
    q_clean = as_input(clean, query_text, "query") if query_text is not None else ""
    if q_clean:
        index.build_fts_query(q_clean)
    if not any((q_clean, kind, raw_scopes, rtype, status, tag, since, until, links_to)):
        raise InputError(
            "pass QUERY or at least one filter (--kind, --scope, --type, --status, --tag, --since, --until, --links-to)"
        )
    models.check_limit(limit, all_items=all_items)
    if kind not in {"", "note", "memory"}:
        raise InputError("kind must be 'note' or 'memory'")
    since_key = (
        models.ts_key(as_input(models.normalize_iso_date_or_time, since, "--since"), start_of_day=True) if since else ""
    )
    until_key = (
        models.ts_key(as_input(models.normalize_iso_date_or_time, until, "--until"), start_of_day=False)
        if until
        else ""
    )
    if since_key and until_key and since_key > until_key:
        raise InputError("--since must not be after --until")
    return q_clean, since_key, until_key, raw_scopes, _normalize_exclude(exclude)


def _check_scoped_index(
    rctx: reader_io.ReadCtx,
    store: Store,
    resolved_scopes: Sequence[tuple[str, str, str]],
    mem_sources: list[str],
    excl_set: set[str],
    cfg: config.Config,
) -> tuple[sqlite3.Connection | None, dict[str, tuple[int, int]], bool]:
    # Check freshness per source so one stale source does not invalidate others.
    need_notes, broad_mem, explicit_mems = _scope_coverage(resolved_scopes)
    sources = mem_sources if broad_mem else sorted(explicit_mems - excl_set)
    con = rctx.get_con(store)
    try:
        fresh_meta, _, stale_idx = index.partition_freshness(
            con,
            store,
            sources,
            include_notes=need_notes,
            exact_sources=broad_mem,
            ignore_sources=excl_set if broad_mem else (),
            brain_name=cfg.name,
            expected_fts_excluded=cfg.search_exclude,
        )
    except sqlite3.Error:
        rctx.close()
        return None, {}, True
    return con, fresh_meta, stale_idx


def _view_note_scopes(view: config.ViewSpec) -> list[tuple[str, str, str]]:
    return [("note", pat.split("/", 1)[0], "" if pat in NOTE_DIRS else pat) for pat in view.notes]


def _restrict_one_note_scope(ss: str, sp: str, view: config.ViewSpec, raw_label: str) -> list[tuple[str, str, str]]:
    if not sp:
        if not ss:
            out = _view_note_scopes(view)
        else:
            out = [
                ("note", ss, "" if pat == ss else pat) for pat in view.notes if pat == ss or pat.startswith(f"{ss}/")
            ]
        if not out:
            raise InputError(f"scope {raw_label!r} is outside view {view.name!r}")
        return out
    if view.allows_note(sp):
        return [("note", ss, sp)]
    narrowed = [
        ("note", ss, pat)
        for pat in view.notes
        if not sp.endswith(".md") and (pat == f"{sp}.md" or pat.startswith(f"{sp}/"))
    ]
    if not narrowed:
        raise InputError(f"scope {raw_label!r} is outside view {view.name!r}")
    return narrowed


def _restrict_scopes_to_view(
    resolved_scopes: tuple[tuple[str, str, str], ...],
    raw_scopes: tuple[str, ...],
    kind: str,
    view: config.ViewSpec,
) -> tuple[tuple[str, str, str], ...] | None:
    if not raw_scopes:
        if kind == "note":
            out = _view_note_scopes(view)
        elif kind == "memory":
            out = [("memory", s, "") for s in view.sources]
        else:
            out = [*_view_note_scopes(view), *(("memory", s, "") for s in view.sources)]
        return tuple(dict.fromkeys(out)) if out else None
    restricted: list[tuple[str, str, str]] = []
    for sk, ss, sp in resolved_scopes:
        if sk == "memory":
            if not ss:
                if not view.sources:
                    raise InputError(f"scope 'memories' is outside view {view.name!r}")
                restricted.extend(("memory", s, "") for s in view.sources)
            elif not view.allows_source(ss):
                raise InputError(f"scope {ss!r} is outside view {view.name!r}")
            else:
                restricted.append((sk, ss, sp))
        else:
            restricted.extend(_restrict_one_note_scope(ss, sp, view, sp or ss or "memories/_notes.jsonl"))
    return tuple(dict.fromkeys(restricted))


def _unbuilt_for_scopes(
    store: Store,
    cfg: config.Config,
    resolved_scopes: Sequence[tuple[str, str, str]],
    *,
    build_sig: str,
    notes_count: int | None = None,
    view: config.ViewSpec | None = None,
) -> list[str]:
    note_srcs = [ss for sk, ss, _ in resolved_scopes if sk == "note"]
    if resolved_scopes and not note_srcs:
        return []
    if view is not None:
        if not view.notes:
            return []
        v_dirs = view.note_folders()
        allowed_authored = [
            p for p in markdown.authored_notes(store, folders=v_dirs, skipped=[]) if view.allows_note(p)
        ]
        all_unbuilt = engine.unbuilt_note_dirs(
            store,
            folders=v_dirs,
            authored=allowed_authored,
            fast=False,
            cfg=cfg,
            build_sig=build_sig,
            allow_note=view.allows_note,
        )
    else:
        all_unbuilt = engine.unbuilt_note_dirs(store, fast=True, cfg=cfg, build_sig=build_sig, notes_count=notes_count)
    wanted = {ss for ss in note_srcs if ss in NOTE_DIRS} if note_srcs and all(note_srcs) else set()
    return [d for d in all_unbuilt if d in wanted] if wanted else all_unbuilt


def query(
    store: Store,
    query_text: str | None = None,
    *,
    kind: str = "",
    scope: str | Sequence[str] = "",
    rtype: str = "",
    status: str = "",
    tag: str = "",
    since: str = "",
    until: str = "",
    links_to: str = "",
    exclude: Iterable[str] = (),
    all_sources: bool = False,
    all_statuses: bool = False,
    limit: int = 20,
    all_items: bool = False,
    view: str = "",
) -> dict[str, Any]:
    """Read-only ranked BM25 FTS5 & structured query over notes and `memories/*.jsonl`."""
    q_clean, since_key, until_key, raw_scopes, excl_set = validate_query_args(
        query_text,
        kind=kind,
        scope=scope,
        rtype=rtype,
        status=status,
        tag=tag,
        since=since,
        until=until,
        links_to=links_to,
        exclude=exclude,
        limit=limit,
        all_items=all_items,
    )

    cfg = config.load(store)
    active_view = config.resolve_view(cfg, view)
    if active_view is not None:
        mem_sources = valid_memory_sources(store, allow_sources=active_view.sources)
        raw_resolved = _resolve_scopes(raw_scopes, kind, cfg, mem_sources, view=active_view) if raw_scopes else ()
        restricted = _restrict_scopes_to_view(raw_resolved, raw_scopes, kind, active_view)
        if restricted is None:
            return {
                "ok": True,
                "brain": cfg.name,
                "view": active_view.name,
                "engine": "fts5",
                **({"query": q_clean} if q_clean else {}),
                "count": 0,
                "truncated": False,
                "items": [],
            }
        resolved_scopes = restricted
        explicit_actions_scope = any(sk == "note" and ss == "actions" for sk, ss, _ in raw_resolved)
        default_excl: list[str] = []
    else:
        mem_sources = valid_memory_sources(store)
        resolved_scopes = _resolve_scopes(raw_scopes, kind, cfg, mem_sources)
        explicit_actions_scope = any(sk == "note" and ss == "actions" for sk, ss, _ in resolved_scopes)
        _, has_broad_mem, explicit_mems = _scope_coverage(resolved_scopes)
        default_excl = []
        if cfg.search_exclude and not all_sources and has_broad_mem:
            default_excl = sorted(set(cfg.search_exclude) - explicit_mems)
            excl_set.update(default_excl)

    exclude_closed_actions = not all_statuses and not status.strip() and not explicit_actions_scope and kind != "memory"

    _, has_broad_mem_f, explicit_mems_f = _scope_coverage(resolved_scopes)
    targeted_mems = (set(mem_sources) if has_broad_mem_f else (explicit_mems_f & set(mem_sources))) - excl_set
    needs_fts_scan = bool(q_clean) and bool(targeted_mems & set(cfg.search_exclude))

    hits: list[tuple[dict[str, Any], float]] = []
    trunc = False
    eng_name = "scan"
    with reader_io.ReadCtx(brain_name=cfg.name, view=active_view, mem_sources=mem_sources) as rctx:
        links_to_cands = _normalize_links_to(store, cfg, links_to, rctx) if links_to else ()
        spec = QuerySpec(
            query_text=q_clean,
            scopes=resolved_scopes,
            rtype=rtype.strip(),
            status=status.strip(),
            tag=tag.strip(),
            since_key=since_key,
            until_key=until_key,
            links_to=links_to_cands,
            exclude=frozenset(excl_set),
            exclude_closed_actions=exclude_closed_actions,
            limit=None if all_items else limit,
        )
        con, fresh_meta, stale_idx = _check_scoped_index(rctx, store, resolved_scopes, mem_sources, excl_set, cfg)
        build_sig = index.read_meta(con, "build_sig") if con is not None else ""
        notes_count = nc[0] if (nc := fresh_meta.get("_notes")) is not None else None
        if con is not None and not stale_idx and not needs_fts_scan:
            try:
                hits, trunc = index.search_fts(con, store, spec)
                eng_name = "fts5"
            except (sqlite3.Error, index.IndexStaleError, Error):
                stale_idx = True
    if eng_name != "fts5":
        hits, trunc = _scan_fallback(store, spec, mem_sources)
    if active_view is not None:
        hits = [(rec, score) for rec, score in hits if active_view.allows_record(rec)]

    items = [
        _summary_row(rec, snippet=snip, anchor=anc, section_bytes=sec_b, extra_anchors=extra_ancs, score=score)
        for rec, score in hits
        for snip, anc, sec_b, extra_ancs in (_extract_match_context(rec, q_clean) if q_clean else ("", "", 0, []),)
    ]
    unbuilt = _unbuilt_for_scopes(
        store, cfg, resolved_scopes, build_sig=build_sig, notes_count=notes_count, view=active_view
    )

    return {
        "ok": True,
        "brain": cfg.name,
        **({"view": active_view.name} if active_view is not None else {}),
        "engine": eng_name,
        **({"query": q_clean} if q_clean else {}),
        **({"excluded_count": len(default_excl)} if default_excl else {}),
        "count": len(items),
        "truncated": trunc,
        "items": items,
        **({"unbuilt_notes": unbuilt} if unbuilt else {}),
        **({"index_stale": True} if stale_idx else {}),
    }
