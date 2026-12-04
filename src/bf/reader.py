"""Strictly read-only target resolution (`bf read`) for notes, `#anchor` sections, `source:id` records, aliases, and `bf://` URIs."""

from __future__ import annotations

import sqlite3
import sys
from collections.abc import Callable, Sequence
from contextlib import closing, suppress
from typing import Any, Literal, overload
from urllib.parse import quote, urlsplit

from bf import config, index, markdown, models, records, refs
from bf.models import MAX_NOTE, NOTES_FILE, Error, InputError, clean, decode, terminal
from bf.storage import Store

_DROP_RECORD_KEYS = ("text", "links", "headings", "tasks", "attributes", "description", "aliases", "tags", "sha256")


def _as_input[T](fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    try:
        return fn(*args, **kwargs)
    except Error as error:
        raise InputError(str(error)) from error


def find_record_scan(store: Store, source: str, ref: str) -> tuple[str, dict[str, Any]] | None:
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


def find_by_alias(store: Store, identity: str) -> tuple[str, dict[str, Any]] | None:
    """Resolve `identity` via `aliases` or `entity` (per-source SQLite index when fresh, else JSONL scan)."""
    reserved = models.RESERVED_SOURCES | frozenset(models.DEFAULT_NOTES)
    with suppress(Error):
        reserved = config.load(store).reserved_sources
    mem_sources = records.valid_memory_sources(store, reserved=reserved)
    candidates = set(refs.alias_variants(identity))
    needles = [models.encode(c).rstrip(b"\n") for c in candidates]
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
            con.close()

    scanned = 0
    groups = ([NOTES_FILE],) if store.exists(NOTES_FILE) else ()
    for group in (*groups, [records.memory_file(s) for s in mem_sources]):
        hit_pair, scanned = _scan_alias_files(store, group, candidates, needles, scanned=scanned)
        if hit_pair is not None:
            return hit_pair
    return None


def _binary_search_text(cand: dict[str, Any], holder: dict[str, Any], max_bytes: int) -> bool:
    val = str(holder["text"])
    lo, hi, best = 0, len(val), ""
    while lo <= hi:
        holder["text"] = val[: (mid := (lo + hi) // 2)]
        if len(terminal(cand)) <= max_bytes:
            best, lo = val[:mid], mid + 1
        else:
            hi = mid - 1
    holder["text"] = best
    return len(terminal(cand)) <= max_bytes


def _cap_json_bytes(out: dict[str, Any], max_bytes: int) -> dict[str, Any]:
    if len(terminal(out)) <= max_bytes:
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
        and _binary_search_text(cand, holder, max_bytes)
    ):
        return cand
    # Drop heavy optional fields inside record, never record itself.
    rec_d = cand.get("record")
    target_map: dict[str, Any] = rec_d if isinstance(rec_d, dict) else cand
    drop_keys = _DROP_RECORD_KEYS if isinstance(rec_d, dict) else ("text", "heading", "anchor")
    for drop_k in drop_keys:
        if len(terminal(cand)) <= max_bytes:
            return cand
        target_map.pop(drop_k, None)
    if len(terminal(cand)) > max_bytes:
        raise InputError(f"--max-bytes {max_bytes} is too small for JSON envelope")
    return cand


def _cap_raw_bytes(text: str, max_bytes: int, *, warn: bool = False) -> str:
    raw_b = text.encode("utf-8")
    if len(raw_b) <= max_bytes:
        return text
    if warn:
        sys.stderr.write(f"bf: warning: truncated output to {max_bytes} bytes\n")
    return raw_b[:max_bytes].decode("utf-8", errors="ignore")


def _read_note_file(
    store: Store,
    cfg: config.Config,
    to: str,
    *,
    anchor: str,
    fmt: str,
    max_bytes: int | None,
    warn_raw_trunc: bool,
) -> dict[str, Any] | str:
    if not store.exists(to) and not to.endswith(".md"):
        for cand in (f"{to}.md", f"{to}/index.md"):
            if refs.is_allowed_note_path(cand, cfg.notes) and store.exists(cand):
                to = cand
                break
    if not store.exists(to):
        raise Error(f"note {to} not found")
    raw_bytes = store.read(to, MAX_NOTE)
    text = raw_bytes.decode("utf-8").removeprefix("\ufeff")
    is_note = markdown.is_authored_note(store, to, cfg.notes)
    if anchor:
        if not is_note:
            raise Error(f"{to}: missing anchor #{anchor}")
        sec = markdown.compile_note_section(to, raw_bytes, anchor, brain_name=cfg.name, note_dirs=cfg.notes)
        if fmt == "raw":
            raw_sec = str(sec["text"])
            return _cap_raw_bytes(raw_sec, max_bytes, warn=warn_raw_trunc) if max_bytes is not None else raw_sec
        out = {"ok": True, "brain": cfg.name, "kind": "section", "ref": to, "path": to, **sec}
        return _cap_json_bytes(out, max_bytes) if max_bytes is not None else out
    if fmt == "raw":
        return _cap_raw_bytes(text, max_bytes, warn=warn_raw_trunc) if max_bytes is not None else text
    if not is_note:
        out = {"ok": True, "brain": cfg.name, "kind": "file", "ref": to, "path": to, "text": text}
        return _cap_json_bytes(out, max_bytes) if max_bytes is not None else out
    comp = markdown.compile_note(to, raw_bytes, brain_name=cfg.name, note_dirs=cfg.notes)
    out = {"ok": True, "brain": cfg.name, "kind": "note", "ref": to, "path": to, "record": comp}
    return _cap_json_bytes(out, max_bytes) if max_bytes is not None else out


def validate_read_args(raw_target: str, *, fmt: str = "json", max_bytes: int | None = None) -> str:
    """Validate brain-independent `bf read` arguments and return the stripped, control-free target."""
    if fmt not in {"json", "raw", "text"}:
        raise InputError("format must be 'json', 'raw', or 'text'")
    if max_bytes is not None and (type(max_bytes) is not int or max_bytes < 1):
        raise InputError("--max-bytes must be at least 1")
    if not (target := raw_target.strip()):
        raise InputError("target is required; use bf status for brain overview")
    target = _as_input(clean, target, "target")
    if target.startswith("#"):
        raise InputError("target cannot be a bare #anchor fragment; include a note path or alias")
    return target


def _format_record_output(
    store: Store,
    cfg: config.Config,
    hp: str,
    hr: dict[str, Any],
    default_ref: str,
    *,
    anchor: str,
    fmt: str,
    max_bytes: int | None,
    warn_raw_trunc: bool,
) -> dict[str, Any] | str:
    rk, rr = str(hr.get("kind", "memory")), str(hr.get("ref", default_ref))
    if rk == "note" and refs.is_allowed_note_path(rr, cfg.notes) and store.exists(rr):
        return _read_note_file(
            store, cfg, rr, anchor=anchor, fmt=fmt, max_bytes=max_bytes, warn_raw_trunc=warn_raw_trunc
        )
    if anchor:
        raise InputError("JSON records do not support #fragments")
    if fmt == "raw":
        txt = str(hr.get("text") or "")
        return _cap_raw_bytes(txt, max_bytes, warn=warn_raw_trunc) if max_bytes is not None else txt
    env = {"ok": True, "brain": cfg.name, "kind": rk, "ref": rr, "path": hp, "record": hr}
    return _cap_json_bytes(env, max_bytes) if max_bytes is not None else env


def _read_cross_brain(
    store: Store,
    cfg: config.Config,
    target: str,
    to: str,
    anchor: str,
    *,
    fmt: str,
    max_bytes: int | None,
    warn_raw_trunc: bool,
) -> dict[str, Any] | str:
    host, _, rest = to.removeprefix("bf://").partition("/")
    uri = urlsplit(target.partition("#")[0]) if target.lower().startswith("bf://") else None
    raw_r = uri.path.lstrip("/") if uri else ""
    http_q = uri.query if uri and raw_r.partition(":")[2].lower().startswith(("https://", "http://")) else ""
    fwd = (
        (f"{raw_r}?{http_q}" if http_q else raw_r)
        if uri and refs.is_record_ref(raw_r, models.RESERVED_SOURCES)
        else quote(rest, safe="/:@")
    )
    sub = f"bf:///{fwd}" + (f"#{quote(anchor, safe='')}" if anchor else "")
    sib = config.resolve_brain(store, cfg, host)
    return read_target(sib, sub, fmt=fmt, max_bytes=max_bytes, warn_raw_trunc=warn_raw_trunc)


def _lookup_direct_record(store: Store, cfg: config.Config, to: str) -> tuple[str, dict[str, Any]] | None:
    parsed_r = refs.parse_record_ref(to, cfg.reserved_sources)
    if parsed_r is None:
        return None
    rec_path = records.memory_file(parsed_r[0])
    found: tuple[str, dict[str, Any]] | None = None
    if (con := index.open_readonly(store)) is not None:
        try:
            if index.is_source_fresh(con, store, parsed_r[0], rec_path):
                found = (rec_path, hit_r) if (hit_r := index.lookup_ref(con, store, to)) else ("", {})
        except (sqlite3.Error, index.IndexStaleError, Error):
            found = None
        finally:
            con.close()
    if found is None:
        return find_record_scan(store, parsed_r[0], to)
    return found if found[0] else None


def _read_record_target(
    store: Store,
    cfg: config.Config,
    to: str,
    anchor: str,
    *,
    fmt: str,
    max_bytes: int | None,
    warn_raw_trunc: bool,
) -> dict[str, Any] | str:
    if not anchor and (found := _lookup_direct_record(store, cfg, to)) is not None:
        return _format_record_output(
            store, cfg, found[0], found[1], to, anchor="", fmt=fmt, max_bytes=max_bytes, warn_raw_trunc=warn_raw_trunc
        )
    if (alias_hit := find_by_alias(store, to)) is not None:
        return _format_record_output(
            store,
            cfg,
            alias_hit[0],
            alias_hit[1],
            to,
            anchor=anchor,
            fmt=fmt,
            max_bytes=max_bytes,
            warn_raw_trunc=warn_raw_trunc,
        )
    if anchor:
        raise InputError("JSON records do not support #fragments")
    raise Error(f"record {to} not found")


@overload
def read_target(
    store: Store,
    raw_target: str,
    *,
    fmt: Literal["raw", "text"],
    max_bytes: int | None = None,
    warn_raw_trunc: bool = False,
    color: bool = False,
) -> str: ...
@overload
def read_target(
    store: Store,
    raw_target: str,
    *,
    fmt: Literal["json"] = "json",
    max_bytes: int | None = None,
    warn_raw_trunc: bool = False,
    color: bool = False,
) -> dict[str, Any]: ...
@overload
def read_target(
    store: Store,
    raw_target: str,
    *,
    fmt: str = "json",
    max_bytes: int | None = None,
    warn_raw_trunc: bool = False,
    color: bool = False,
) -> dict[str, Any] | str: ...
def read_target(
    store: Store,
    raw_target: str,
    *,
    fmt: str = "json",
    max_bytes: int | None = None,
    warn_raw_trunc: bool = False,
    color: bool = False,
) -> dict[str, Any] | str:
    """Strictly read-only allowlisted resolver for notes, `#anchor` sections, `source:id` records, aliases, or `bf://` URIs."""
    target = validate_read_args(raw_target, fmt=fmt, max_bytes=max_bytes)
    if fmt == "text":
        from bf.render_text import format_read_text

        res_doc = read_target(store, raw_target, fmt="json", max_bytes=None, warn_raw_trunc=False)
        rendered = format_read_text(res_doc, color=color)
        return _cap_raw_bytes(rendered, max_bytes, warn=warn_raw_trunc) if max_bytes is not None else rendered
    cfg = config.load(store)

    # Resolve bare alias (with optional #anchor) before path/URI parsing.
    al_head, has_al_hash, al_anchor = target.partition("#")
    if al_head and "/" not in al_head and ":" not in al_head and "?" not in al_head and not al_head.endswith(".md"):
        if has_al_hash and not al_anchor:
            raise InputError("invalid empty #anchor fragment")
        if alias_hit := find_by_alias(store, al_head):
            return _format_record_output(
                store,
                cfg,
                alias_hit[0],
                alias_hit[1],
                al_head,
                anchor=al_anchor,
                fmt=fmt,
                max_bytes=max_bytes,
                warn_raw_trunc=warn_raw_trunc,
            )
        raise Error(f"target {target} not found")

    parsed = _as_input(refs.parse_link, "target", target, cfg.name, note_dirs=cfg.notes, relative_base=False)
    kind, to, anchor = str(parsed["kind"]), str(parsed["to"]), str(parsed["anchor"])
    if kind == "brain":
        return _read_cross_brain(
            store, cfg, target, to, anchor, fmt=fmt, max_bytes=max_bytes, warn_raw_trunc=warn_raw_trunc
        )
    if kind == "url":
        if (hit := find_by_alias(store, to)) is None:
            raise InputError("external URLs are not read offline; pass a note path, source:id, alias, or bf:// URI")
        return _format_record_output(
            store, cfg, hit[0], hit[1], to, anchor=anchor, fmt=fmt, max_bytes=max_bytes, warn_raw_trunc=warn_raw_trunc
        )
    if kind == "record":
        return _read_record_target(store, cfg, to, anchor, fmt=fmt, max_bytes=max_bytes, warn_raw_trunc=warn_raw_trunc)
    if not refs.is_allowed_note_path(to, cfg.notes):
        raise InputError(f"{to}: only configured note directories are readable via bf read")
    return _read_note_file(store, cfg, to, anchor=anchor, fmt=fmt, max_bytes=max_bytes, warn_raw_trunc=warn_raw_trunc)
