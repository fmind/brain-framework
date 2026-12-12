"""Leaf universal reference, link, tag, and URL parser/validator (breaks markdown <-> records coupling)."""

from __future__ import annotations

import posixpath
import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import parse_qsl, unquote, urlsplit

from bf import models
from bf.models import NOTE_DIRS, RESERVED_MEMORY_SOURCES, RESERVED_SOURCES, Error, clean, clean_env, invisible
from bf.storage import relative

META_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*\Z")
_SCHEME = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*):(.*)\Z")
URL_SCHEMES = frozenset({"https", "http", "mailto", "urn"})
_FORBIDDEN = frozenset({"javascript", "data", "file", "vbscript", "tel"})
_PRIVATE_LINK_ROOTS = frozenset({"logs", "memories"})
_PRIVATE_DOT_SEGMENTS = frozenset(
    {
        ".aws",
        ".bf",
        ".docker",
        ".ds_store",
        ".env",
        ".envrc",
        ".git",
        ".git-credentials",
        ".gnupg",
        ".hg",
        ".kube",
        ".mise.local.toml",
        ".netrc",
        ".npmrc",
        ".pgpass",
        ".private",
        ".pypirc",
        ".ssh",
        ".svn",
        ".vault-token",
        ".venv",
    }
)
_SAFE_DOTENV_TEMPLATES = frozenset({".env.example", ".env.sample", ".env.template"})
_PRIVATE_DOT_SUFFIXES = (".local", ".key", ".pem", ".p12", ".pfx", ".jks", ".secret", ".secrets")
_CONTROL_OR_SPACE = re.compile(r"[\x00-\x1f\x7f-\x9f\s]")
_NOTE_ROOT_PREFIXES = tuple(f"{folder}/" for folder in models.DEFAULT_NOTES)
_ACTION_IO_DIRS = frozenset(("inputs", "outputs"))


def _clean_vis(val: str, label: str) -> str:
    if invisible(out := clean(val, label)):
        raise Error(f"{label} contains invisible format characters")
    return out


def _has_dot_segment(path: str) -> bool:
    return any(part.startswith(".") for part in path.split("/") if part)


def _is_private_dot_segment(segment: str) -> bool:
    low = segment.lower()
    if not low.startswith("."):
        return False
    if low in _PRIVATE_DOT_SEGMENTS:
        return True
    if low.startswith(".env.") and low not in _SAFE_DOTENV_TEMPLATES:
        return True
    if low.startswith(".private."):
        return True
    return low.endswith(_PRIVATE_DOT_SUFFIXES) or ".local." in low


def _has_private_dot_segment(path: str) -> bool:
    return any(_is_private_dot_segment(part) for part in path.split("/") if part)


def _bad_rel(path: str) -> bool:
    try:
        relative(path)
    except Error:
        return True
    return False


def validate_url(url: str, label: str = "url") -> str:
    """Validate that `url` uses a lowercase allowed external scheme (`https://`, `http://`, `mailto:`, `urn:`) with host/body."""
    cleaned = _clean_vis(url, label)
    if _CONTROL_OR_SPACE.search(cleaned):
        raise Error(f"{label} must not contain whitespace or control characters")
    m = _SCHEME.match(cleaned)
    if not m or m[1] not in URL_SCHEMES:
        raise Error(f"{label} must use https://, http://, mailto:, or urn:")
    if m[1] in {"https", "http"}:
        try:
            netloc = urlsplit(cleaned).netloc
        except ValueError as err:
            raise Error(f"{label} must be a valid URL") from err
        if not m[2].startswith("//") or not netloc:
            raise Error(f"{label} must use https:// or http:// with a host")
    elif not m[2]:
        raise Error(f"{label} must be nonempty after {m[1]}:")
    return cleaned


def is_valid_record_id(rec_id: str) -> bool:
    """Return True if `rec_id` is nonempty and contains no whitespace, `#`, `//` prefix, invisible chars, or non-URL `?`."""
    is_http = rec_id.lower().startswith(("https://", "http://"))
    return bool(
        rec_id
        and not rec_id.startswith("//")
        and "#" not in rec_id
        and ("?" not in rec_id or is_http)
        and not _CONTROL_OR_SPACE.search(rec_id)
        and not invisible(rec_id)
    )


def parse_record_ref(ref: str) -> tuple[str, str] | None:
    """Return `(source, id)` when `ref` is a valid `<source>:<id>` record reference, else `None`."""
    src, sep, rec_id = ref.partition(":")
    if not sep or not is_valid_record_id(rec_id) or not models.NAME_RE.fullmatch(src) or src in RESERVED_MEMORY_SOURCES:
        return None
    return src, rec_id


def is_record_ref(ref: str) -> bool:
    return parse_record_ref(ref) is not None


def is_action_io_path(path: str) -> bool:
    """Return True if `path` is inside a private `actions/*/**/{inputs,outputs}` directory."""
    parts = path.split("/")
    return len(parts) >= 3 and parts[0].lower() == "actions" and any(p.lower() in _ACTION_IO_DIRS for p in parts[2:])


def is_allowed_note_path(path: str) -> bool:
    """Allowlist check: path must be normalized, dot-segment-free, and strictly inside fixed note directories."""
    if not path or _bad_rel(path) or _has_dot_segment(path):
        return False
    head, sep, _ = path.partition("/")
    return bool(sep) and head in NOTE_DIRS


def is_allowed_link_path(path: str) -> bool:
    """Allowlist check for same-brain file links: normalized, outside private/runtime roots and secret dotfiles."""
    if not path or _bad_rel(path) or _has_private_dot_segment(path):
        return False
    head = path.split("/", 1)[0]
    return head in NOTE_DIRS or head.lower() not in _PRIVATE_LINK_ROOTS


def _normalize_note_path(src: str, raw_path: str, *, relative_base: bool) -> str:
    if not raw_path:
        if not relative_base:
            raise Error(f"{src}: fragment-only link requires a target note path")
        return src
    if raw_path.startswith("/") or "\\" in raw_path or "" in raw_path.split("/"):
        raise Error(f"{src}: invalid relative or brain-root link path")
    if not relative_base or raw_path.startswith(_NOTE_ROOT_PREFIXES):
        if any(part in {".", ".."} for part in raw_path.split("/")):
            raise Error(f"{src}: brain-root path must not contain . or .. segments")
        out = raw_path
    else:
        resolved = posixpath.normpath(posixpath.join(posixpath.dirname(src), raw_path))
        if resolved == ".." or resolved.startswith("../"):
            raise Error(f"{src}: link leaves the brain")
        out = resolved
    if not is_allowed_link_path(out):
        raise Error(f"{src}: link target must be a non-private brain file")
    return out


def _unquote(val: str, src: str) -> str:
    try:
        dec = unquote(val, errors="strict")
    except UnicodeError as error:
        raise Error(f"{src}: link contains invalid UTF-8 percent-encoding") from error
    if dec:
        clean_env(dec, f"{src}: link")
        if invisible(dec):
            raise Error(f"{src}: link contains invisible format characters")
    return dec


def _split_target_parts(src: str, raw: str, msg: str) -> tuple[str, str]:
    head, has_hash, raw_frag = raw.partition("#")
    if _CONTROL_OR_SPACE.search(head) or (has_hash and not raw_frag):
        raise Error(f"{src}: {msg}")
    frag = clean(_unquote(raw_frag, src), "anchor") if raw_frag else ""
    return head, frag


def _parse_query(raw_query: str, src: str) -> dict[str, str]:
    if not raw_query:
        raise Error(f"{src}: invalid link query; use ?key=value or {{key=value}}")
    try:
        pairs = parse_qsl(raw_query, keep_blank_values=True, strict_parsing=True, max_num_fields=32, errors="strict")
    except ValueError:
        raise Error(f"{src}: invalid link query; use ?key=value or {{key=value}}") from None
    meta: dict[str, str] = {}
    for key, val in pairs:
        if not META_KEY_RE.fullmatch(key) or key in meta:
            raise Error(f"{src}: link query keys must be unique identifiers")
        meta[key] = _clean_vis(val, f"{src}: link parameter {key}")
    return meta


def _is_strict_note(path: str) -> bool:
    return ":" not in path and "?" not in path and is_allowed_note_path(path)


def is_cross_brain_note_path(path: str) -> bool:
    """Return True if `path` is a valid sibling note target (under concepts/, projects/, actions/, excluding action I/O)."""
    return _is_strict_note(path) and not is_action_io_path(path)


def record_link_problem(lnk: Mapping[str, Any]) -> str:
    """Return a sanitized error string if normalized link object `lnk` violates schema/confinement rules, else `''`."""
    kind, target, anchor = str(lnk.get("kind", "")), str(lnk.get("to", "")), str(lnk.get("anchor", ""))
    bad_ch = bool(_CONTROL_OR_SPACE.search(target))
    if kind == "url":
        try:
            validate_url(target, "url link")
        except Error as err:
            return str(err)
    elif kind == "record":
        if not is_record_ref(target):
            return f"record link {target!r} must use <source>:<id>"
        if anchor:
            return "record links do not support #anchor fragments"
    elif kind == "note":
        if bad_ch or not _is_strict_note(target):
            return f"note link {target!r} must target a note directory (concepts, projects, actions) without dotfiles"
    elif kind == "brain":
        sib_host, _, sib_path = target.removeprefix("bf://").partition("/")
        bad_brain = bad_ch or not target.startswith("bf://") or not models.NAME_RE.fullmatch(sib_host) or not sib_path
        if bad_brain or not is_cross_brain_note_path(sib_path):
            return f"cross-brain link {target!r} must target a sibling note under concepts/, projects/, or actions/"
    return ""


def _make_link(
    source_path: str,
    clean_sec: str,
    attr_meta: Mapping[str, str] | None,
    to: str,
    kind: str,
    anchor: str = "",
    q_meta: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    meta: dict[str, str] = dict(q_meta or {})
    for key, val in (attr_meta or {}).items():
        if not META_KEY_RE.fullmatch(key):
            raise Error(f"{source_path}: invalid link attribute {key!r}")
        cleaned = _clean_vis(val, f"{source_path}: link attribute {key}")
        if key in meta and meta[key] != cleaned:
            raise Error(f"{source_path}: conflicting link attribute {key!r}")
        meta[key] = cleaned
    return {"to": to, "kind": kind, "anchor": anchor, "meta": meta, "section": clean_sec}


def _canonical_rec(source_path: str, src_s: str, rid_s: str, err_lbl: str) -> str:
    ref = f"{src_s}:{rid_s}"
    if parse_record_ref(ref) is None:
        raise Error(f"{source_path}: invalid record reference {err_lbl!r}")
    return ref


def _parse_record_target(
    source_path: str, src_part: str, raw_id: str, err_lbl: str, *, raw_query: str = "", has_q: bool = False
) -> tuple[str, dict[str, str]]:
    is_http = raw_id.lower().startswith(("https://", "http://"))
    if has_q:
        if is_http:
            rec_id, q_meta = (f"{raw_id}?{raw_query}" if raw_query else f"{raw_id}?"), {}
        else:
            rec_id, q_meta = raw_id, _parse_query(raw_query, source_path)
    elif not is_http and "?" in raw_id:
        rec_id, _, q_part = raw_id.partition("?")
        q_meta = _parse_query(q_part, source_path)
    else:
        rec_id, q_meta = raw_id, {}
    if not rec_id:
        raise Error(f"{source_path}: record id must be nonempty")
    return _canonical_rec(source_path, src_part, rec_id, err_lbl), q_meta


def _parse_bf_path(
    source_path: str, raw_rest: str, uri_query: str, has_q: bool, *, is_local: bool
) -> tuple[str, dict[str, str]]:
    q_meta = _parse_query(uri_query, source_path) if has_q else {}
    rest = _unquote(raw_rest, source_path)
    if not rest or _CONTROL_OR_SPACE.search(rest):
        raise Error(f"{source_path}: expected bf:///path or bf://brain/path")
    if _bad_rel(rest) or (not is_local and _has_dot_segment(rest)):
        raise Error(f"{source_path}: invalid path in bf:// URI")
    sib_head = rest.split("/", 1)[0]
    if not is_local and (sib_head in RESERVED_SOURCES or sib_head.lower() in _PRIVATE_LINK_ROOTS):
        raise Error(f"{source_path}: private or runtime paths are not allowed in links")
    return rest, q_meta


def _parse_bf_uri(source_path: str, target: str, brain_name: str) -> tuple[str, str, str, dict[str, str]]:
    if not target.lower().startswith("bf://") or re.search(r"%(?![0-9a-fA-F]{2})", target):
        raise Error(f"{source_path}: invalid bf:// URI")
    head, anchor = _split_target_parts(source_path, target, "invalid bf:// URI or empty # fragment")
    try:
        has_q, uri = "?" in head, urlsplit(head)
    except ValueError as err:
        raise Error(f"{source_path}: invalid bf:// URI") from err
    _unquote(uri.netloc, source_path)
    raw_rest, netloc = uri.path.lstrip("/"), uri.netloc
    is_local = netloc in {"", brain_name}
    if netloc in RESERVED_MEMORY_SOURCES:
        raise Error(f"{source_path}: use bf:///{netloc}/... instead of bf://{netloc}/...")
    if not is_local and not models.NAME_RE.fullmatch(netloc):
        raise Error(f"{source_path}: invalid cross-brain name {netloc!r} in bf:// URI")
    src_part, sep, raw_id = raw_rest.partition(":")
    if sep and "/" not in src_part:
        if not is_local:
            raise Error(f"{source_path}: cross-brain links target sibling notes only (concepts/, projects/, actions/)")
        if not raw_id:
            raise Error(f"{source_path}: invalid record reference {raw_rest!r}")
        canon, q_meta = _parse_record_target(source_path, src_part, raw_id, raw_rest, raw_query=uri.query, has_q=has_q)
        return canon, "record", anchor, q_meta
    rest, q_meta = _parse_bf_path(source_path, raw_rest, uri.query, has_q, is_local=is_local)
    if is_local:
        if not is_allowed_link_path(rest):
            raise Error(f"{source_path}: link target must be a non-private brain file")
        return rest, "note", anchor, q_meta
    if not is_cross_brain_note_path(rest):
        raise Error(f"{source_path}: cross-brain links target sibling notes only (concepts/, projects/, actions/)")
    return f"bf://{netloc}/{rest}", "brain", anchor, q_meta


def _parse_record_scheme(
    source_path: str, target: str, raw_src: str, rhs: str, scheme: str
) -> tuple[str, str, str, dict[str, str]]:
    if rhs.startswith("//"):
        raise Error(f"{source_path}: unsupported link scheme {scheme}:")
    if not models.NAME_RE.fullmatch(raw_src) or not rhs:
        raise Error(f"{source_path}: invalid record reference {target!r}")
    rec_id, anchor = _split_target_parts(source_path, rhs, f"invalid record reference {target!r}")
    canon, q_meta = _parse_record_target(source_path, raw_src, rec_id, target)
    return canon, "record", anchor, q_meta


def parse_link(
    source_path: str,
    raw_target: str,
    brain_name: str,
    *,
    section: str = "",
    attr_meta: Mapping[str, str] | None = None,
    relative_base: bool = True,
    require_uri: bool = False,
) -> dict[str, Any]:
    """Normalize a Markdown, frontmatter, or record link into canonical `{to, kind, anchor, meta, section}`."""
    clean_sec = _clean_vis(section, f"{source_path}: link section") if section else ""
    if len(target := _clean_vis(raw_target, f"{source_path}: link target").strip()) > 8192:
        raise Error(f"{source_path}: link exceeds 8192 characters")

    scheme_m = _SCHEME.match(target)
    scheme = scheme_m[1].lower() if scheme_m else ""
    if scheme in URL_SCHEMES:
        validate_url(target, f"{source_path}: URL link")
        to, kind, anchor, q_meta = target, "url", "", {}
    elif scheme in _FORBIDDEN:
        raise Error(f"{source_path}: unsupported link scheme {scheme}:")
    elif scheme == "bf":
        to, kind, anchor, q_meta = _parse_bf_uri(source_path, target, brain_name)
    elif scheme and scheme_m is not None:
        to, kind, anchor, q_meta = _parse_record_scheme(source_path, target, scheme_m[1], scheme_m[2], scheme)
    else:
        if require_uri:
            raise Error(f"{source_path}: links must use <source>:<id>, bf://, or https:// URLs")
        raw_lhs, anchor = _split_target_parts(source_path, target, "invalid Markdown link target or trailing #")
        raw_p, has_q, raw_q = raw_lhs.partition("?")
        q_meta = _parse_query(raw_q, source_path) if has_q else {}
        dec_p = _unquote(raw_p, source_path)
        if _CONTROL_OR_SPACE.search(dec_p):
            raise Error(f"{source_path}: invalid Markdown link target or trailing #")
        if not dec_p and not anchor:
            raise Error(f"{source_path}: empty link target")
        to, kind = _normalize_note_path(source_path, dec_p, relative_base=relative_base), "note"
    return _make_link(source_path, clean_sec, attr_meta, to, kind, anchor, q_meta)


def add_link(seen: set[tuple[Any, ...]], out: list[dict[str, Any]], parsed: dict[str, Any]) -> None:
    """Append `parsed` link object to `out` when its normalized tuple key is unseen."""
    meta = parsed.get("meta") or {}
    key = (
        parsed["to"],
        parsed["kind"],
        parsed.get("anchor", ""),
        tuple(sorted(meta.items())),
        parsed.get("section", ""),
    )
    if key not in seen:
        seen.add(key)
        out.append(parsed)


def dedupe_typed_links(links: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop bare duplicate links when an otherwise identical link with metadata exists."""
    typed = {(it["to"], it["kind"], it.get("anchor", ""), it.get("section", "")) for it in links if it.get("meta")}
    return [
        it
        for it in links
        if it.get("meta") or (it["to"], it["kind"], it.get("anchor", ""), it.get("section", "")) not in typed
    ]


def strip_local_uri(ref_s: str, brain_name: str, *, strip_anchor: bool = True) -> str:
    """Strip optional `#anchor` and local `bf://<brain>/` or `bf:///` prefixes from a reference string."""
    bare = ref_s.partition("#")[0] if strip_anchor else ref_s
    for pfx in (f"bf://{brain_name}/", "bf:///"):
        if bare.startswith(pfx):
            return bare.removeprefix(pfx)
    return bare


def link_match_targets(kind: str, raw_to: str, brain_name: str) -> tuple[str, ...]:
    """Return canonical target(s) for link indexing and matching (keeping both URL#fragment and base URL)."""
    exact = strip_local_uri(raw_to, brain_name, strip_anchor=(kind != "url"))
    if not exact:
        return ()
    if kind == "url" and "#" in exact:
        base = exact.partition("#")[0]
        return (exact, base) if base else (exact,)
    return (exact,)


def alias_variants(value: str) -> tuple[str, ...]:
    """Return deduplicated `value` plus its case-insensitive `urn:`-toggled variant (skipping URL/bf schemes)."""
    if not value:
        return ()
    low = value.lower()
    if low.startswith("urn:"):
        bare = value[4:]
        return tuple(dict.fromkeys((value, bare, f"urn:{bare}"))) if bare else (value,)
    if low.startswith(("http://", "https://", "mailto:", "bf://")):
        return (value,)
    return (value, f"urn:{value}")


def record_aliases(rec: Mapping[str, Any]) -> tuple[str, ...]:
    """Return deduplicated non-empty `entity` and `aliases` strings from a note or memory record."""
    out: list[str] = []
    if isinstance(ent := rec.get("entity"), str) and ent:
        out.append(ent)
    if isinstance(raw_aliases := rec.get("aliases"), list):
        out.extend(al for al in raw_aliases if isinstance(al, str) and al)
    return tuple(dict.fromkeys(out))


def note_candidates(path: str) -> tuple[str, ...]:
    """Return allowed note-file candidates for `path` (`path`, `path.md`, `path/index.md`)."""
    if path.endswith(".md"):
        return (path,) if is_allowed_note_path(path) else ()
    return tuple(c for c in (path, f"{path}.md", f"{path}/index.md") if is_allowed_note_path(c))


def normalize_tags(raw_tags: object, label: str) -> list[str]:
    """Validate and deduplicate a list of string/numeric tags without spaces or slashes."""
    if not isinstance(raw_tags, list):
        raise Error(f"{label}: tags must be a list of strings")
    out, seen = [], set()
    for item in raw_tags:
        val = str(item) if type(item) in {int, float} else item
        if not isinstance(val, str) or not val.strip() or re.search(r"[/\\\s]", val) or invisible(val):
            raise Error(f"{label}: tags must be nonempty tokens without spaces, slashes, or invisible characters")
        clean(val, f"{label}: tag")
        if val not in seen:
            seen.add(val)
            out.append(val)
    return out
