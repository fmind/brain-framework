"""Low-level Markdown preprocessing and CommonMark AST body extraction."""

from __future__ import annotations

import html
import re
import unicodedata
from dataclasses import dataclass, field
from functools import cache
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from markdown_it import MarkdownIt

from bf import models
from bf.models import Error, clean, clean_text, invisible, strip_unsafe_text
from bf.yaml_io import yaml_object

FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")
_CONFLICT_OPEN = re.compile(r"^<{7,}(?: |$)")
_CONFLICT_OTHER = re.compile(r"^(?:>{7,}|\|{7,})(?: |$)")
_BAD_ATTR = re.compile(r"\{#[A-Za-z0-9_.-]+\?[^}\r\n]+\}")
_ATTR_TOK = re.compile(
    r"""(?P<id>#[A-Za-z0-9_.-]+)|(?P<cls>\.[A-Za-z0-9_.-]+)|(?P<key>[A-Za-z_][A-Za-z0-9_.-]*)=(?:"(?P<dq>(?:[^"\\]|\\.)*)"|'(?P<sq>(?:[^'\\]|\\.)*)'|(?P<uq>[^\s"']+))|(?P<bad>\S+)"""
)
_HTML_TAG = re.compile(r"<[^<>]+>")
_FOOTNOTE_DEF = re.compile(r"^ {0,3}\[\^([^\s\]]+)\]:[ \t]*(.*)$")
_SLUG_DROP = re.compile(r"[^\w\s-]", re.UNICODE)
_SLUG_DASH = re.compile(r"[-\s]+")
_TASK = re.compile(r"^\[([ xX])\]\s+(\S[\s\S]*)$")
_TASK_PREFIX = re.compile(r"^\[([ xX])\]\s+")
_ATTR_TAIL = re.compile(r"(?:^|\s)\{:?([^{}\r\n]++)\}\s*$")
_ATTR_HEAD = re.compile(r"^\{:?([^{}\r\n]++)\}")
_FOOTNOTE_REF = re.compile(r"\[\^([^\s\]]+)\]")


@dataclass(frozen=True)
class ParsedHeading:
    id: str
    title: str
    level: int
    meta: dict[str, str]
    start_line: int


@dataclass
class _BodyWalkState:
    headings: list[ParsedHeading] = field(default_factory=list)
    raw_links: list[tuple[str, dict[str, str], str]] = field(default_factory=list)
    tasks: list[dict[str, Any]] = field(default_factory=list)
    heading_ids: set[str] = field(default_factory=set)
    plain_lines: list[str] = field(default_factory=list)
    footnote_secs: dict[str, str] = field(default_factory=dict)
    list_item_stack: list[list[Any]] = field(default_factory=list)
    cur_sec: str = ""
    blockquote_depth: int = 0


@cache
def _md_parser() -> MarkdownIt:
    from markdown_it import MarkdownIt

    return MarkdownIt("commonmark").enable("table").enable("strikethrough")


def step_fence(fence: str, line: str) -> tuple[str, bool]:
    """Update active CommonMark code fence state for one line, returning `(next_fence, in_fence)`."""
    if match := FENCE.fullmatch(line):
        if fence and match[1][0] == fence[0] and len(match[1]) >= len(fence) and not match[2].strip():
            return "", True
        if not fence and not (match[1][0] == "`" and "`" in match[2]):
            return match[1], True
    return fence, bool(fence)


def split_frontmatter(path: str, data: bytes, *, parse_yaml: bool) -> tuple[dict[str, object], str]:
    """Decode UTF-8 Markdown, split optional YAML frontmatter, and reject merge conflicts or invalid attr_list syntax."""
    if len(data) > models.MAX_NOTE:
        raise Error(f"{path}: note exceeds {models.MAX_NOTE} bytes")
    try:
        text = data.decode("utf-8").removeprefix("\ufeff")
    except UnicodeError as error:
        raise Error(f"{path}: note is not UTF-8") from error
    if parse_yaml:
        clean_text(text, path)
    lines = [ln for ln in re.findall(r"[^\r\n]*(?:\r\n?|\n|$)", text) if ln]
    offset, frontmatter, fence = 0, {}, ""
    if lines and lines[0].rstrip("\r\n") == "---":
        if (end := next((i for i, ln in enumerate(lines[1:], 1) if ln.rstrip("\r\n") == "---"), None)) is None:
            if parse_yaml:
                raise Error(f"{path}: unclosed YAML frontmatter")
        else:
            offset = end + 1
            frontmatter = yaml_object("".join(lines[1:end]).encode(), path, line=2) if parse_yaml else {}
    for num, line in enumerate(lines[offset:], offset + 1):
        fence, in_fence = step_fence(fence, stripped := line.rstrip("\r\n"))
        if not in_fence:
            if _CONFLICT_OPEN.match(stripped) or _CONFLICT_OTHER.match(stripped):
                raise Error(f"{path}: line {num}: unresolved merge conflict marker")
            if _BAD_ATTR.search(stripped):
                raise Error(f"{path}: line {num}: invalid attr_list syntax; separate #id and attributes with spaces")
    return frontmatter, "".join(lines[offset:])


def slugify(title: str) -> str:
    """Convert a heading title into a deterministic ASCII slug."""
    folded = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode("ascii").lower()
    cleaned = _SLUG_DROP.sub("", folded).strip()
    return _SLUG_DASH.sub("-", cleaned).strip("-") or "section"


def parse_attr_block(raw_inner: str, path: str, *, strict: bool = True) -> tuple[str, dict[str, str]] | None:
    """Parse `attr_list` inner text (`#id .cls key=val key="v"`), returning `(explicit_id, meta)` or `None` if not attrs."""
    explicit_id = ""
    classes: list[str] = []
    meta: dict[str, str] = {}
    found_any = False
    for m in _ATTR_TOK.finditer(raw_inner):
        if m.group("bad") is not None:
            if strict and m.group("bad").startswith("#"):
                raise Error(f"{path}: invalid attr_list syntax; separate #id and attributes with spaces")
            return None
        found_any = True
        if raw_id := m.group("id"):
            explicit_id = raw_id[1:]
        elif raw_cls := m.group("cls"):
            classes.append(raw_cls[1:])
        elif key := m.group("key"):
            val = (
                m.group("dq")
                if m.group("dq") is not None
                else (m.group("sq") if m.group("sq") is not None else m.group("uq"))
            )
            val = re.sub(r'\\(["\'\\])', r"\1", val or "").strip()
            if val:
                meta[key] = clean(strip_unsafe_text(val), f"{path}: attribute {key}")
    if not found_any:
        return None
    if classes:
        meta["class"] = " ".join(classes)
    return explicit_id, meta


def strip_html(raw: str) -> str:
    """Strip HTML comments and tags in a single pass (avoids quadratic backtracking on unclosed `<!--`)."""
    if "<!--" in raw:
        chunks: list[str] = []
        pos = 0
        while (start := raw.find("<!--", pos)) != -1:
            chunks.append(raw[pos:start])
            end = raw.find("-->", start + 4)
            if end == -1:
                chunks.append(raw[start:])
                pos = len(raw)
                break
            pos = end + 3
        if pos < len(raw):
            chunks.append(raw[pos:])
        raw = "".join(chunks)
    return html.unescape(_HTML_TAG.sub("", raw))


def _consume_footnote_body(lines: list[str], start: int, first: str, main_lines: list[str]) -> tuple[str, int]:
    fn_lines = [first]
    main_lines.append("")
    i, n = start, len(lines)
    while i < n:
        nxt = lines[i]
        if nxt.startswith(("    ", "\t")):
            fn_lines.append(nxt[4:] if nxt.startswith("    ") else nxt[1:])
            main_lines.append("")
            i += 1
        elif not nxt.strip():
            j = i + 1
            while j < n and not lines[j].strip():
                j += 1
            if j < n and lines[j].startswith(("    ", "\t")):
                fn_lines.extend([""] * (j - i))
                main_lines.extend([""] * (j - i))
                i = j
            else:
                break
        else:
            break
    return "\n".join(fn_lines), i


def extract_footnotes(body: str) -> tuple[str, list[tuple[str, str]]]:
    """Extract Markdown footnote definitions (`[^id]: ...`) outside fences while preserving exact line numbers."""
    lines = body.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    main_lines: list[str] = []
    footnotes: list[tuple[str, str]] = []
    fence = ""
    i, n = 0, len(lines)
    while i < n:
        ln = lines[i]
        fence, in_fence = step_fence(fence, ln)
        if not in_fence and (m := _FOOTNOTE_DEF.match(ln)):
            fn_text, i = _consume_footnote_body(lines, i + 1, m.group(2), main_lines)
            footnotes.append((m.group(1), fn_text))
        else:
            main_lines.append(ln)
            i += 1
    return "\n".join(main_lines), footnotes


def _consume_link_attrs(children: list[Any], idx: int, path: str, parts: list[str]) -> tuple[dict[str, str], int]:
    if idx + 1 >= len(children) or children[idx + 1].type != "text":
        return {}, idx
    nxt_text = children[idx + 1].content
    if (m := _ATTR_HEAD.match(nxt_text)) and (
        parsed_a := parse_attr_block(m.group(1).strip(), path, strict=False)
    ) is not None:
        if remainder := nxt_text[m.end() :]:
            parts.append(remainder)
        return parsed_a[1], idx + 1
    return {}, idx


def render_inline(
    children: list[Any],
    path: str,
    active_sec: str,
    raw_links: list[tuple[str, dict[str, str], str]],
) -> tuple[str, str, dict[str, str]]:
    """Render CommonMark inline tokens to plain text, extract links + `{...}` link attrs, and strip trailing `{...}`."""
    parts: list[str] = []
    idx, n = 0, len(children)
    link_stack: list[str] = []
    while idx < n:
        tok = children[idx]
        ttype = tok.type
        if ttype in {"text", "code_inline"}:
            parts.append(tok.content)
        elif ttype in {"softbreak", "hardbreak"}:
            parts.append(" ")
        elif ttype == "html_inline":
            parts.append(strip_html(tok.content))
        elif ttype == "image" and tok.content:
            parts.append(tok.content)
        elif ttype == "link_open":
            link_stack.append(str(tok.attrGet("href") or ""))
        elif ttype == "link_close":
            href = link_stack.pop() if link_stack else ""
            link_meta, idx = _consume_link_attrs(children, idx, path, parts)
            if href:
                raw_links.append((href, link_meta, active_sec))
        idx += 1

    text = re.sub(r"\s+", " ", strip_unsafe_text("".join(parts))).strip()
    explicit_id, tail_meta = "", {}
    # Check last child is text so trailing inline code is not parsed as attrs.
    if (
        (m := _ATTR_TAIL.search(text))
        and children
        and children[-1].type == "text"
        and (parsed_t := parse_attr_block(m.group(1).strip(), path, strict=True)) is not None
    ):
        explicit_id, tail_meta = parsed_t
        text = text[: m.start()].strip()
    return text, explicit_id, tail_meta


def _resolve_heading_id(explicit_id: str, title: str, heading_ids: set[str], path: str) -> str:
    if explicit_id:
        if explicit_id.endswith(".md") or invisible(explicit_id):
            raise Error(f"{path}: invalid heading anchor #{explicit_id}")
        if explicit_id in heading_ids:
            raise Error(f"{path}: duplicate heading anchor #{explicit_id}")
        return explicit_id
    base_slug = slugify(title)
    hid, suffix = base_slug, 1
    while hid in heading_ids:
        hid = f"{base_slug}_{suffix}"
        suffix += 1
    return hid


def _handle_heading(tokens: list[Any], idx: int, state: _BodyWalkState, path: str) -> None:
    tok = tokens[idx]
    level = int(tok.tag[1])
    start_line = tok.map[0] if tok.map else 0
    inline_tok = tokens[idx + 1] if idx + 1 < len(tokens) and tokens[idx + 1].type == "inline" else None
    children = list(inline_tok.children or ()) if inline_tok is not None else []
    heading_links: list[tuple[str, dict[str, str], str]] = []
    title, explicit_id, h_meta = render_inline(children, path, "", heading_links)
    if state.blockquote_depth == 0:
        hid = _resolve_heading_id(explicit_id, title, state.heading_ids, path)
        state.heading_ids.add(hid)
        state.headings.append(ParsedHeading(hid, title, level, h_meta, start_line))
        state.cur_sec = hid
    for href, lmeta, _ in heading_links:
        state.raw_links.append((href, lmeta, state.cur_sec))
    if title:
        state.plain_lines.append(title)


def _truncate_task_text(text: str, limit: int = 512) -> str:
    """Trim task text to at most `limit` characters without chopping mid-word when whitespace exists."""
    cleaned = text.strip()
    if len(cleaned) <= limit:
        return cleaned
    if cleaned[limit].isspace():
        return cleaned[:limit].rstrip()
    parts = cleaned[:limit].rsplit(None, 1)
    return parts[0] if len(parts) == 2 and parts[0] else cleaned[:limit]


def _handle_inline(tok: Any, state: _BodyWalkState, path: str) -> None:
    children = list(tok.children or ())
    for fn_ref in _FOOTNOTE_REF.finditer(tok.content or ""):
        state.footnote_secs.setdefault(fn_ref.group(1), state.cur_sec)
    text, _, tail_meta = render_inline(children, path, state.cur_sec, state.raw_links)
    has_plain_box = bool(children) and children[0].type == "text" and bool(_TASK_PREFIX.match(children[0].content))
    if (
        state.blockquote_depth == 0
        and state.list_item_stack
        and not state.list_item_stack[-1][0]
        and has_plain_box
        and (tm := _TASK.match(text))
        and (t_body := _truncate_task_text(tm[2]))
    ):
        task_obj: dict[str, Any] = {"text": t_body, "done": tm[1] != " ", "section": state.cur_sec, "meta": tail_meta}
        state.list_item_stack[-1][0] = True
        state.list_item_stack[-1][1] = task_obj
        state.tasks.append(task_obj)
    elif state.list_item_stack and not state.list_item_stack[-1][0]:
        state.list_item_stack[-1][0] = True
    elif state.list_item_stack and state.list_item_stack[-1][1] is not None and not text and tail_meta:
        state.list_item_stack[-1][1]["meta"].update(tail_meta)
    if text:
        state.plain_lines.append(text)


def _append_block_lines(raw_text: str, plain_lines: list[str], *, as_html: bool = False) -> None:
    cleaned = strip_unsafe_text(strip_html(raw_text) if as_html else raw_text).strip()
    if cleaned:
        plain_lines.extend(ln.strip() for ln in cleaned.splitlines() if ln.strip())


def _parse_footnotes(fn_defs: list[tuple[str, str]], state: _BodyWalkState, path: str) -> None:
    for fn_label, fn_body in fn_defs:
        if not fn_body.strip():
            continue
        fn_sec = state.footnote_secs.get(fn_label, state.cur_sec)
        for ft in _md_parser().parse(fn_body):
            if ft.type == "inline":
                ft_txt, _, _ = render_inline(list(ft.children or ()), path, fn_sec, state.raw_links)
                if ft_txt:
                    state.plain_lines.append(ft_txt)
            elif ft.type in {"fence", "code_block", "html_block"}:
                _append_block_lines(ft.content, state.plain_lines, as_html=ft.type == "html_block")


def parse_body(
    path: str, body: str
) -> tuple[str, list[ParsedHeading], list[tuple[str, dict[str, str], str]], list[dict[str, Any]], set[str]]:
    """Single stateless CommonMark AST walk extracting plain text, exact-line headings, links, and tasks."""
    if not body.strip():
        return "", [], [], [], set()
    main_body, fn_defs = extract_footnotes(body)
    tokens = _md_parser().parse(main_body)
    state = _BodyWalkState()
    idx, total = 0, len(tokens)
    while idx < total:
        tok = tokens[idx]
        ttype = tok.type
        if ttype == "blockquote_open":
            state.blockquote_depth += 1
        elif ttype == "blockquote_close":
            state.blockquote_depth = max(0, state.blockquote_depth - 1)
        elif ttype == "list_item_open":
            state.list_item_stack.append([False, None])
        elif ttype == "list_item_close" and state.list_item_stack:
            state.list_item_stack.pop()
        elif ttype == "heading_open":
            _handle_heading(tokens, idx, state, path)
            idx += 2  # Skip inline token; loop advances past heading_close.
        elif ttype == "inline":
            _handle_inline(tok, state, path)
        elif ttype in {"fence", "code_block", "html_block"}:
            _append_block_lines(tok.content, state.plain_lines, as_html=ttype == "html_block")
        idx += 1

    _parse_footnotes(fn_defs, state, path)
    plain = "\n".join(ln for ln in state.plain_lines if ln)
    return plain, state.headings, state.raw_links, state.tasks, state.heading_ids
