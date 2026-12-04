"""Batch envelope decoding, link normalization, and record preparation for `bf ingest`."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from bf import models, refs
from bf.models import DEFAULT_NOTES, Error, clean, decode, encode, sanitize_record_strings


def _parse_incomplete_flag(inc: object, label: str) -> tuple[bool, int]:
    if isinstance(inc, dict) and set(inc) == {"missed"} and type(m := inc["missed"]) is int and m >= 0:
        return m > 0, m
    if inc is None or isinstance(inc, bool):
        return bool(inc), 0
    raise Error(f"{label}.incomplete: expected a boolean or {{'missed': non-negative integer}}")


def _parse_envelope_dict(whole: dict[str, Any], label: str) -> tuple[list[dict[str, Any]], bool, int]:
    if "id" not in whole and set(whole) == {"incomplete"}:
        inc_flag, missed = _parse_incomplete_flag(whole.get("incomplete"), label)
        return [], inc_flag, missed
    if "records" not in whole or "id" in whole:
        return [dict(whole)], False, 0
    if extra := sorted(set(whole) - {"records", "incomplete"}):
        raise Error(f"{label}: unknown batch envelope keys {', '.join(extra)}")
    if not isinstance(recs := whole["records"], list) or not all(isinstance(x, dict) for x in recs):
        raise Error(f"{label}.records: expected a JSON array of record objects")
    inc_flag, missed = _parse_incomplete_flag(whole.get("incomplete"), label)
    return [dict(x) for x in recs], inc_flag, missed


def _try_decode_whole_object(text: str, label: str) -> dict[str, Any] | None:
    try:
        whole = decode(text, label)
    except Error as err:
        if "duplicate key" in str(err) or "must be finite" in str(err):
            raise
        return None
    return whole if isinstance(whole, dict) else None


def parse_batch(data: bytes, label: str = "input") -> tuple[list[dict[str, Any]], bool, int]:
    """Parse JSON array, `{"records": [...], "incomplete"?}` envelope, single object, or streaming JSONL with `{"incomplete": ...}` trailer."""
    if len(data) > models.MAX_BATCH:
        raise Error(f"{label} exceeds {models.MAX_BATCH} bytes; split the batch")
    try:
        text = data.decode("utf-8").removeprefix("\ufeff").strip()
    except UnicodeDecodeError as error:
        raise Error(f"{label} is not valid UTF-8") from error
    if not text:
        return [], False, 0
    if text.startswith("["):
        if not isinstance(parsed := decode(text, label), list) or not all(isinstance(x, dict) for x in parsed):
            raise Error(f"{label}: expected a JSON array of record objects")
        return [dict(x) for x in parsed], False, 0
    if text.startswith("{") and (whole := _try_decode_whole_object(text, label)) is not None:
        return _parse_envelope_dict(whole, label)
    items: list[dict[str, Any]] = []
    incomplete = False
    missed_total = 0
    for num, ln in enumerate(text.replace("\r\n", "\n").replace("\r", "\n").split("\n"), 1):
        if stripped := ln.strip():
            line_lbl = f"{label} line {num}"
            if not isinstance(parsed := decode(stripped, line_lbl), dict):
                raise Error(f"{line_lbl}: expected a JSON object")
            if "id" not in parsed and set(parsed) == {"incomplete"}:
                line_inc, line_missed = _parse_incomplete_flag(parsed.get("incomplete"), line_lbl)
                incomplete = incomplete or line_inc
                missed_total += line_missed
            else:
                items.append(dict(parsed))
    return items, incomplete, missed_total


def parse_batch_envelope(data: bytes, label: str = "input") -> tuple[list[dict[str, Any]], bool]:
    """Parse a JSON array, `{"records": [...], "incomplete"?}` envelope, single object, or JSONL."""
    items, incomplete, _ = parse_batch(data, label)
    return items, incomplete


def _unpack_link_dict(
    item: dict[str, Any], label: str, roots: tuple[str, ...]
) -> tuple[str, str, dict[str, str], bool, str]:
    if extra := sorted(set(item) - {"to", "kind", "anchor", "meta", "section"}):
        raise Error(f"{label}.links: unknown link keys {', '.join(extra)}; put metadata under 'meta'")
    for field_key in ("kind", "anchor", "section"):
        if item.get(field_key) is not None and not isinstance(item[field_key], str):
            raise Error(f"{label}.links: {field_key} must be a string")
    meta = {} if item.get("meta") is None else item["meta"]
    if not isinstance(meta, dict) or not all(isinstance(x, str) for kv in meta.items() for x in kv):
        raise Error(f"{label}.links: link meta must map strings to strings")
    tgt, frag = str(item["to"]), str(item.get("anchor") or "")
    if frag and "#" in tgt and tgt.partition("#")[2] != frag:
        raise Error(f"{label}.links: conflicting #anchor on target")
    tgt = f"{tgt}#{frag}" if frag and "#" not in tgt else tgt
    return tgt, str(item.get("section") or ""), meta, not tgt.startswith(roots), str(item.get("kind") or "")


def normalize_record_links(
    raw_links: object, label: str, brain_name: str, note_dirs: Iterable[str] = DEFAULT_NOTES
) -> list[dict[str, Any]]:
    if raw_links is None:
        return []
    if not isinstance(raw_links, list):
        raise Error(f"{label}.links must be a list")
    dirs = tuple(note_dirs)
    roots = tuple(f"{folder}/" for folder in dirs)
    out: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()
    for item in raw_links:
        if isinstance(item, str):
            if not item.strip():
                raise Error(f"{label}.links entries must be nonempty link targets")
            tgt, sec, meta, req, kind = item, "", None, not item.startswith(roots), ""
        elif isinstance(item, dict) and isinstance(item.get("to"), str):
            tgt, sec, meta, req, kind = _unpack_link_dict(item, label, roots)
        else:
            raise Error(f"{label}.links entries must be target strings or link objects")
        parsed = refs.parse_link(
            label, tgt, brain_name, note_dirs=dirs, section=sec, attr_meta=meta, relative_base=False, require_uri=req
        )
        if kind and parsed["kind"] != kind:
            raise Error(f"{label}.links: link kind {kind!r} does not match target")
        if prob := refs.record_link_problem(parsed, note_dirs=dirs):
            raise Error(f"{label}: {prob}")
        refs.add_link(seen, out, parsed)
    return refs.dedupe_typed_links(out)


def _validate_record_id(raw: dict[str, Any], label: str) -> str:
    raw_id_orig = raw.get("id")
    if not isinstance(raw_id_orig, str):
        raise Error(f"{label}: missing required string 'id'")
    if models.invisible(raw_id_orig):
        raise Error(f"{label}.id must contain no invisible format characters")
    rec_id = clean(models.strip_unsafe_text(raw_id_orig), f"{label}.id")
    is_http_id = rec_id.lower().startswith(("https://", "http://"))
    if (
        any(ch.isspace() for ch in rec_id)
        or "#" in rec_id
        or rec_id.startswith("//")
        or ("?" in rec_id and not is_http_id)
    ):
        raise Error(f"{label}.id must contain no whitespace, '#', '//' prefix, or non-URL '?'")
    return rec_id


def _normalize_optional_record_fields(rec: dict[str, Any], label: str) -> None:
    if (txt := rec.get("text")) is None:
        rec["text"] = ""
    elif not isinstance(txt, str) or len(txt) > 4 << 20:
        raise Error(f"{label}.text {'exceeds 4 MiB' if isinstance(txt, str) else 'must be a string'}")
    if "url" in rec:
        if not isinstance(rec["url"], str):
            raise Error(f"{label}.url must be a string")
        if rec["url"]:
            rec["url"] = refs.validate_url(rec["url"], f"{label}.url")
        else:
            rec.pop("url")
    for field_name in ("created", "updated"):
        if field_name in rec:
            if not isinstance(val := rec[field_name], str):
                raise Error(f"{label}.{field_name} must be an ISO 8601 date or timestamp string")
            if not val:
                del rec[field_name]
            else:
                rec[field_name] = models.normalize_iso_date_or_time(val, f"{label}.{field_name}")
    if "stale_after" in rec and rec["stale_after"] is not None:
        rec["stale_after"] = models.validate_stale_after(rec["stale_after"], f"{label}.stale_after")


def prepare_record(
    raw: dict[str, Any], source: str, idx: int, brain_name: str, note_dirs: Iterable[str]
) -> dict[str, Any]:
    label = f"{source}[{idx}]"
    rec_id = _validate_record_id(raw, label)
    rec = sanitize_record_strings(dict(raw))
    if not isinstance(raw_title := rec.get("title"), str):
        raise Error(f"{label}: missing required string 'title'")
    exp_ref = f"{source}:{rec_id}"
    rec["id"] = rec_id
    rec["title"] = clean(models.strip_unsafe_text(raw_title), f"{label}.title")
    for key, exp in (("source", source), ("ref", exp_ref), ("kind", "memory")):
        if key in rec and rec[key] != exp:
            raise Error(f"{label}.{key} must {'equal' if key == 'kind' else 'match'} {exp!r}")
    rec["source"], rec["ref"], rec["kind"] = source, exp_ref, "memory"
    _normalize_optional_record_fields(rec, label)
    rec["tags"] = refs.normalize_tags(rec["tags"], label) if rec.get("tags") is not None else []
    rec["links"] = normalize_record_links(rec.get("links"), label, brain_name, note_dirs)
    rec.pop("ingested_at", None)
    encode(rec)
    return rec
