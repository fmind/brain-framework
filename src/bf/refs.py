"""Leaf universal reference, link, tag, and URL parser/validator (breaks markdown <-> records coupling)."""

from __future__ import annotations

import posixpath
import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import unquote, urlsplit

from bf import models
from bf.models import NOTE_DIRS, RESERVED_MEMORY_SOURCES, Error, clean, clean_env, invisible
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


_QUERY_ERR = "query parameters (?...) are not supported on note or record links; use {to, rel} in frontmatter links:"
_BF_URI_ERR = "bf:// URIs are not supported; use relative paths, /<folder>/<note>.md, or <source>:<id>"


def reject_bf_uri(val: str, label: str) -> None:
    """Reject legacy `bf://` URIs in identifier or metadata fields."""
    if val.strip().lower().startswith("bf://"):
        raise Error(f"{label}: {_BF_URI_ERR}")


def _match_sibling_root(resolved: str, sibling_roots: Mapping[str, str] | None) -> tuple[str, str] | None:
    if not sibling_roots:
        return None
    matches = [
        (len(rel_root), alias, rel_root)
        for alias, rel_root in sibling_roots.items()
        if rel_root != "." and (resolved == rel_root or resolved.startswith(f"{rel_root}/"))
    ]
    if not matches:
        return None
    _, alias, rel_root = max(matches)
    rest = "" if resolved == rel_root else resolved.removeprefix(f"{rel_root}/")
    return alias, rest


def _resolve_sibling_target(src: str, alias: str, sib_rest: str, brain_name: str) -> tuple[str, str]:
    if alias == brain_name:
        if not is_allowed_link_path(sib_rest):
            raise Error(f"{src}: link target must be a non-private brain file")
        return sib_rest, "note"
    if not sib_rest or _bad_rel(sib_rest) or _has_dot_segment(sib_rest) or not is_cross_brain_note_path(sib_rest):
        raise Error(f"{src}: cross-brain links target sibling notes only (concepts/, projects/, actions/)")
    return f"{alias}/{sib_rest}", "brain"


def _normalize_slash_path(src: str, dec_p: str, *, allow_root_slash: bool) -> tuple[str, str]:
    if not allow_root_slash:
        raise Error(f"{src}: prose links must use relative paths instead of leading '/'")
    rest = dec_p[1:]
    if not rest or dec_p.startswith("//") or "\\" in dec_p or "" in rest.split("/"):
        raise Error(f"{src}: invalid relative or brain-root link path")
    if any(part in {".", ".."} for part in rest.split("/")):
        raise Error(f"{src}: brain-root path must not contain . or .. segments")
    if not is_allowed_link_path(rest):
        raise Error(f"{src}: link target must be a non-private brain file")
    return rest, "note"


def _normalize_brain_root_prefix(
    src: str, raw_path: str, *, relative_base: bool, allow_brain_root_unprefixed: bool
) -> tuple[str, str]:
    if relative_base and not allow_brain_root_unprefixed:
        folder = raw_path.split("/", 1)[0]
        raise Error(f"{src}: prose links must use relative paths instead of brain-root '{folder}/...'")
    if any(part in {".", ".."} for part in raw_path.split("/")):
        raise Error(f"{src}: brain-root path must not contain . or .. segments")
    if not is_allowed_link_path(raw_path):
        raise Error(f"{src}: link target must be a non-private brain file")
    return raw_path, "note"


def _normalize_note_path(
    src: str,
    raw_path: str,
    brain_name: str,
    *,
    relative_base: bool,
    allow_root_slash: bool,
    allow_brain_root_unprefixed: bool,
    sibling_roots: Mapping[str, str] | None,
) -> tuple[str, str]:
    if not raw_path:
        if not relative_base:
            raise Error(f"{src}: fragment-only link requires a target note path")
        return src, "note"
    if raw_path.startswith("/"):
        return _normalize_slash_path(src, raw_path, allow_root_slash=allow_root_slash)
    if "\\" in raw_path or "" in raw_path.split("/"):
        raise Error(f"{src}: invalid relative or brain-root link path")
    if raw_path.startswith(_NOTE_ROOT_PREFIXES):
        return _normalize_brain_root_prefix(
            src, raw_path, relative_base=relative_base, allow_brain_root_unprefixed=allow_brain_root_unprefixed
        )
    if not relative_base and sibling_roots and "/" in raw_path:
        head, _, sib_rest = raw_path.partition("/")
        if head in sibling_roots:
            return _resolve_sibling_target(src, head, sib_rest, brain_name)
    resolved = posixpath.normpath(posixpath.join(posixpath.dirname(src) if relative_base else "", raw_path))
    if resolved == ".." or resolved.startswith("../"):
        hit = _match_sibling_root(resolved, sibling_roots)
        if hit is None:
            raise Error(f"{src}: link leaves the brain")
        return _resolve_sibling_target(src, hit[0], hit[1], brain_name)
    if not is_allowed_link_path(resolved):
        raise Error(f"{src}: link target must be a non-private brain file")
    return resolved, "note"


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
        sib_host, _, sib_path = target.partition("/")
        bad_brain = bad_ch or "?" in target or not sib_path or not models.NAME_RE.fullmatch(sib_host)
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
) -> dict[str, Any]:
    meta: dict[str, str] = {}
    for key, val in (attr_meta or {}).items():
        if not META_KEY_RE.fullmatch(key):
            raise Error(f"{source_path}: invalid link attribute {key!r}")
        meta[key] = _clean_vis(val, f"{source_path}: link attribute {key}")
    return {"to": to, "kind": kind, "anchor": anchor, "meta": meta, "section": clean_sec}


def _canonical_rec(source_path: str, src_s: str, rid_s: str, err_lbl: str) -> str:
    ref = f"{src_s}:{rid_s}"
    if parse_record_ref(ref) is None:
        raise Error(f"{source_path}: invalid record reference {err_lbl!r}")
    return ref


def _parse_record_target(source_path: str, src_part: str, raw_id: str, err_lbl: str) -> str:
    is_http = raw_id.lower().startswith(("https://", "http://"))
    if not is_http and "?" in raw_id:
        raise Error(f"{source_path}: {_QUERY_ERR}")
    if not raw_id:
        raise Error(f"{source_path}: record id must be nonempty")
    return _canonical_rec(source_path, src_part, raw_id, err_lbl)


def _parse_record_scheme(source_path: str, target: str, raw_src: str, rhs: str, scheme: str) -> tuple[str, str, str]:
    if rhs.startswith("//"):
        raise Error(f"{source_path}: unsupported link scheme {scheme}:")
    if not models.NAME_RE.fullmatch(raw_src) or not rhs:
        raise Error(f"{source_path}: invalid record reference {target!r}")
    rec_id, anchor = _split_target_parts(source_path, rhs, f"invalid record reference {target!r}")
    canon = _parse_record_target(source_path, raw_src, rec_id, target)
    return canon, "record", anchor


def _allows_uri_or_path(target: str, sibling_roots: Mapping[str, str] | None) -> bool:
    if target.startswith(("/", "../")) or target.startswith(_NOTE_ROOT_PREFIXES):
        return True
    return bool(sibling_roots and "/" in target and target.split("/", 1)[0] in sibling_roots)


def parse_link(
    source_path: str,
    raw_target: str,
    brain_name: str,
    *,
    section: str = "",
    attr_meta: Mapping[str, str] | None = None,
    relative_base: bool = True,
    require_uri: bool = False,
    allow_root_slash: bool = True,
    allow_brain_root_unprefixed: bool = True,
    sibling_roots: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Normalize a Markdown, frontmatter, or record link into canonical `{to, kind, anchor, meta, section}`."""
    clean_sec = _clean_vis(section, f"{source_path}: link section") if section else ""
    if len(target := _clean_vis(raw_target, f"{source_path}: link target").strip()) > 8192:
        raise Error(f"{source_path}: link exceeds 8192 characters")

    scheme_m = _SCHEME.match(target)
    scheme = scheme_m[1].lower() if scheme_m else ""
    if scheme in URL_SCHEMES:
        validate_url(target, f"{source_path}: URL link")
        to, kind, anchor = target, "url", ""
    elif scheme in _FORBIDDEN:
        raise Error(f"{source_path}: unsupported link scheme {scheme}:")
    elif scheme == "bf":
        raise Error(f"{source_path}: {_BF_URI_ERR}")
    elif scheme and scheme_m is not None:
        to, kind, anchor = _parse_record_scheme(source_path, target, scheme_m[1], scheme_m[2], scheme)
    else:
        if require_uri and not _allows_uri_or_path(target, sibling_roots):
            raise Error(f"{source_path}: links must use a note path, <source>:<id>, or https:// URL")
        raw_lhs, anchor = _split_target_parts(source_path, target, "invalid Markdown link target or trailing #")
        if "?" in raw_lhs:
            raise Error(f"{source_path}: {_QUERY_ERR}")
        dec_p = _unquote(raw_lhs, source_path)
        if _CONTROL_OR_SPACE.search(dec_p):
            raise Error(f"{source_path}: invalid Markdown link target or trailing #")
        if not dec_p and not anchor:
            raise Error(f"{source_path}: empty link target")
        to, kind = _normalize_note_path(
            source_path,
            dec_p,
            brain_name,
            relative_base=relative_base,
            allow_root_slash=allow_root_slash,
            allow_brain_root_unprefixed=allow_brain_root_unprefixed,
            sibling_roots=sibling_roots,
        )
    return _make_link(source_path, clean_sec, attr_meta, to, kind, anchor)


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


def strip_local_uri(ref_s: str, brain_name: str = "", *, strip_anchor: bool = True) -> str:
    """Strip optional `#anchor` and single leading `/` bundle-root prefix from a reference string."""
    _ = brain_name
    bare = ref_s.partition("#")[0] if strip_anchor else ref_s
    return bare[1:] if bare.startswith("/") and not bare.startswith("//") else bare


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
    if low.startswith(("http://", "https://", "mailto:")):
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
