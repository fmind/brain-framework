"""Token-lean Markdown URL stripping (`--no-urls`) and block-level filtering (`--match`) for `bf read`."""

from __future__ import annotations

import itertools
import re
from collections.abc import Sequence
from dataclasses import dataclass, field

from bf import index
from bf.index import WORD_RE
from bf.markdown_syntax import parse_attr_block, step_fence
from bf.query import fold_ascii

_AUTOLINK_RE = re.compile(r"<(?:https?://|mailto:)[^>\s]+>", re.IGNORECASE)
_REF_DEF_RE = re.compile(r"^ {0,3}\[(?!\^)([^\]]+)\]:[ \t]+\S")
_ATTR_HEAD_RE = re.compile(r"^\{:?([^{}\r\n]+)\}")
_ATX_HEADING_RE = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+|$)")
_SETEXT_RE = re.compile(r"^ {0,3}(=+|-+)[ \t]*$")
_LIST_ITEM_RE = re.compile(r"^([ \t]*)(?:[-*+]|\d+[.)])[ \t]+")
_TABLE_SEP_RE = re.compile(r"^ {0,3}\|?[\s:]*-{3,}[\s:]*(?:\|[\s:]*-{3,}[\s:]*)+\|?[ \t]*$")
_PUNCT_AFTER = frozenset(".,;:!?)")


@dataclass(frozen=True, slots=True)
class _Block:
    kind: str
    text: str
    level: int = 0
    group: int = 0


def _scan_code_span(line: str, start: int) -> int:
    """Return index immediately past a CommonMark backtick code span, or past the opening run if unclosed."""
    n = len(line)
    end_open = start
    while end_open < n and line[end_open] == "`":
        end_open += 1
    ticks = end_open - start
    pos = end_open
    while pos < n:
        if line[pos] == "`":
            run_end = pos
            while run_end < n and line[run_end] == "`":
                run_end += 1
            if run_end - pos == ticks:
                return run_end
            pos = run_end
        else:
            pos += 1
    return end_open


def _find_bracket_close(line: str, open_idx: int) -> int:
    """Find matching `]` for `[` at `open_idx`, skipping escapes and inline code spans; return `-1` if unclosed."""
    n = len(line)
    pos, depth = open_idx + 1, 1
    while pos < n:
        ch = line[pos]
        if ch == "\\" and pos + 1 < n:
            pos += 2
        elif ch == "`":
            pos = _scan_code_span(line, pos)
        elif ch == "[":
            depth += 1
            pos += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                return pos
            pos += 1
        else:
            pos += 1
    return -1


def _scan_inline_dest(line: str, open_paren: int) -> int:
    """Find matching `)` for an inline Markdown link destination starting at `open_paren`, or `-1` if invalid."""
    n = len(line)
    pos = open_paren + 1
    while pos < n and line[pos] in " \t":
        pos += 1
    if pos < n and line[pos] == "<":
        end_ang = line.find(">", pos + 1)
        if end_ang == -1:
            return -1
        pos = end_ang + 1
    depth = 1
    quote = ""
    while pos < n:
        ch = line[pos]
        if ch == "\\" and pos + 1 < n:
            pos += 2
            continue
        if quote:
            if ch == quote:
                quote = ""
        elif ch in {'"', "'"}:
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return pos
        pos += 1
    return -1


def _skip_link_attr(line: str, pos: int) -> int:
    if (
        pos < len(line)
        and line[pos] == "{"
        and (m := _ATTR_HEAD_RE.match(line[pos:]))
        and parse_attr_block(m.group(1).strip(), "read", strict=False) is not None
    ):
        return pos + m.end()
    return pos


def _try_strip_link(line: str, start: int, ref_defs: set[str]) -> tuple[str, int] | None:
    bracket = start + 1 if line[start] == "!" else start
    close_b = _find_bracket_close(line, bracket)
    if close_b == -1:
        return None
    label = line[bracket + 1 : close_b]
    after = close_b + 1
    if after < len(line) and line[after] == "(":
        close_p = _scan_inline_dest(line, after)
        if close_p == -1:
            return None
        return label, _skip_link_attr(line, close_p + 1)
    if after < len(line) and line[after] == "[" and (ref_end := line.find("]", after + 1)) != -1:
        ref_key = (line[after + 1 : ref_end] or label).strip().lower()
        if ref_key in ref_defs:
            return label, _skip_link_attr(line, ref_end + 1)
    return None


def _strip_line_urls(line: str, ref_defs: set[str]) -> str:
    out: list[str] = []
    pos, n = 0, len(line)
    while pos < n:
        ch = line[pos]
        if ch == "`":
            end = _scan_code_span(line, pos)
            out.append(line[pos:end])
            pos = end
        elif ch == "<" and (m := _AUTOLINK_RE.match(line, pos)):
            pos = m.end()
            prev_space = bool(out) and out[-1].endswith(" ")
            if prev_space and pos < n and line[pos] == " ":
                pos += 1
            elif prev_space and (pos == n or line[pos] in _PUNCT_AFTER):
                out[-1] = out[-1][:-1]
        elif (ch == "[" or (ch == "!" and pos + 1 < n and line[pos + 1] == "[")) and (
            hit := _try_strip_link(line, pos, ref_defs)
        ) is not None:
            out.append(hit[0])
            pos = hit[1]
        else:
            out.append(ch)
            pos += 1
    return "".join(out).rstrip() if out else ""


def strip_markdown_urls(text: str) -> str:
    """Strip inline Markdown link targets, reference definitions, and URL autolinks while preserving code spans/fences."""
    if not text:
        return text
    had_trailing_nl = text.endswith("\n")
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if had_trailing_nl and lines and lines[-1] == "":
        lines.pop()

    ref_defs: set[str] = set()
    fence = ""
    for ln in lines:
        fence, in_fence = step_fence(fence, ln)
        if not in_fence and (m := _REF_DEF_RE.match(ln)):
            ref_defs.add(m.group(1).strip().lower())

    out_lines: list[str] = []
    fence = ""
    dropped_ref = False
    for ln in lines:
        fence, in_fence = step_fence(fence, ln)
        if in_fence:
            out_lines.append(ln)
            dropped_ref = False
        elif _REF_DEF_RE.match(ln):
            dropped_ref = True
        else:
            if dropped_ref and not ln.strip() and out_lines and not out_lines[-1].strip():
                dropped_ref = False
                continue
            dropped_ref = False
            out_lines.append(_strip_line_urls(ln, ref_defs))

    while out_lines and not out_lines[-1].strip() and dropped_ref:
        out_lines.pop()
    result = "\n".join(out_lines)
    return f"{result}\n" if had_trailing_nl and result else result


def _is_table_start(lines: Sequence[str], idx: int) -> bool:
    return idx + 1 < len(lines) and "|" in lines[idx] and bool(_TABLE_SEP_RE.match(lines[idx + 1]))


def _consume_fence(lines: Sequence[str], idx: int, fence: str) -> tuple[_Block, int]:
    buf = [lines[idx]]
    idx += 1
    while idx < len(lines) and fence:
        fence, _ = step_fence(fence, lines[idx])
        buf.append(lines[idx])
        idx += 1
    return _Block("fence", "\n".join(buf)), idx


def _consume_table(lines: Sequence[str], idx: int, group: int) -> tuple[list[_Block], int]:
    out = [_Block("table_header", f"{lines[idx]}\n{lines[idx + 1]}", group=group)]
    idx += 2
    while idx < len(lines):
        ln = lines[idx]
        if not ln.strip() or "|" not in ln or _ATX_HEADING_RE.match(ln) or step_fence("", ln)[0]:
            break
        out.append(_Block("table_row", ln, group=group))
        idx += 1
    return out, idx


def _consume_list(lines: Sequence[str], idx: int, group: int) -> tuple[list[_Block], int]:
    out: list[_Block] = []
    while idx < len(lines) and (m := _LIST_ITEM_RE.match(lines[idx])):
        base_indent = len(m.group(1).expandtabs(4))
        item_lines = [lines[idx]]
        idx += 1
        while idx < len(lines):
            nxt = lines[idx]
            if not nxt.strip():
                break
            nxt_indent = len(nxt[: len(nxt) - len(nxt.lstrip(" \t"))].expandtabs(4))
            if nxt_indent <= base_indent and (
                _LIST_ITEM_RE.match(nxt) or _ATX_HEADING_RE.match(nxt) or step_fence("", nxt)[0]
            ):
                break
            if nxt_indent <= base_indent and _is_table_start(lines, idx):
                break
            item_lines.append(nxt)
            idx += 1
        out.append(_Block("list_item", "\n".join(item_lines), group=group))
    return out, idx


def _consume_paragraph(lines: Sequence[str], idx: int) -> tuple[_Block, int]:
    buf = [lines[idx]]
    idx += 1
    while idx < len(lines):
        ln = lines[idx]
        if (
            not ln.strip()
            or _ATX_HEADING_RE.match(ln)
            or step_fence("", ln)[0]
            or _LIST_ITEM_RE.match(ln)
            or _is_table_start(lines, idx)
        ):
            break
        buf.append(ln)
        idx += 1
    return _Block("paragraph", "\n".join(buf)), idx


def _split_blocks(text: str) -> list[_Block]:
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    blocks: list[_Block] = []
    idx, n, group = 0, len(lines), 0
    while idx < n:
        ln = lines[idx]
        if not ln.strip():
            idx += 1
            continue
        fence, _ = step_fence("", ln)
        if fence:
            blk, idx = _consume_fence(lines, idx, fence)
            blocks.append(blk)
        elif m := _ATX_HEADING_RE.match(ln):
            blocks.append(_Block("heading", ln, level=len(m.group(1))))
            idx += 1
        elif _is_table_start(lines, idx):
            group += 1
            t_blks, idx = _consume_table(lines, idx, group)
            blocks.extend(t_blks)
        elif _LIST_ITEM_RE.match(ln):
            group += 1
            l_blks, idx = _consume_list(lines, idx, group)
            blocks.extend(l_blks)
        elif idx + 1 < n and not ln.lstrip().startswith(">") and _SETEXT_RE.match(lines[idx + 1]):
            lvl = 1 if "=" in lines[idx + 1] else 2
            blocks.append(_Block("heading", f"{ln}\n{lines[idx + 1]}", level=lvl))
            idx += 2
        else:
            blk, idx = _consume_paragraph(lines, idx)
            blocks.append(blk)
    return blocks


def _tokenize_block(text: str) -> tuple[list[str], set[str], str]:
    words = WORD_RE.findall(fold_ascii(text))
    return words, set(words), " ".join(words)


def _clause_matches(words: list[str], word_set: set[str], joined: str, kind: str, val: str) -> bool:
    if kind == "word":
        return val in word_set
    if kind == "prefix":
        return any(w.startswith(val) for w in words)
    return f" {val} " in f" {joined} "


def _matches_all(toks: tuple[list[str], set[str], str], clauses: Sequence[tuple[str, str]]) -> bool:
    return all(_clause_matches(*toks, ck, cv) for ck, cv in clauses)


def _matches_any(toks: tuple[list[str], set[str], str], clauses: Sequence[tuple[str, str]]) -> bool:
    return any(_clause_matches(*toks, ck, cv) for ck, cv in clauses)


def _emit_stack(stack: Sequence[tuple[int, int, str]], emitted: set[int], out: list[_Block]) -> None:
    for h_idx, h_lvl, h_txt in stack:
        if h_idx not in emitted:
            emitted.add(h_idx)
            out.append(_Block("heading", h_txt, level=h_lvl))


def _join_blocks(out_blocks: Sequence[_Block]) -> str:
    if not out_blocks:
        return ""
    parts = [out_blocks[0].text]
    for prev, cur in itertools.pairwise(out_blocks):
        sep = "\n" if (prev.group and prev.group == cur.group) else "\n\n"
        parts.append(sep)
        parts.append(cur.text)
    return "".join(parts)


@dataclass
class _MatchWalk:
    clauses: Sequence[tuple[str, str]]
    heading_stack: list[tuple[int, int, str]] = field(default_factory=list)
    active_tbl: tuple[int, int, str] | None = None
    pending_heading: tuple[int, list[tuple[int, int, str]]] | None = None
    pending_tbl: tuple[int, int, str, list[tuple[int, int, str]]] | None = None
    emitted_ctx: set[int] = field(default_factory=set)
    out_blocks: list[_Block] = field(default_factory=list)
    match_count: int = 0

    def flush_table(self) -> None:
        if self.pending_tbl is None:
            return
        t_idx, t_grp, t_txt, t_stack = self.pending_tbl
        self.pending_tbl = None
        if t_idx not in self.emitted_ctx:
            _emit_stack(t_stack, self.emitted_ctx, self.out_blocks)
            self.emitted_ctx.add(t_idx)
            self.out_blocks.append(_Block("table_header", t_txt, group=t_grp))
            self.match_count += 1

    def flush_heading(self) -> None:
        if self.pending_heading is None:
            return
        h_idx, h_stack = self.pending_heading
        self.pending_heading = None
        if h_idx not in self.emitted_ctx:
            _emit_stack(h_stack, self.emitted_ctx, self.out_blocks)
            self.match_count += 1

    def on_heading(self, idx: int, blk: _Block) -> None:
        self.flush_table()
        self.active_tbl = None
        if self.pending_heading is not None and any(lvl >= blk.level for _, lvl, _ in self.heading_stack):
            self.flush_heading()
        while self.heading_stack and self.heading_stack[-1][1] >= blk.level:
            self.heading_stack.pop()
        self.heading_stack.append((idx, blk.level, blk.text))
        h_toks = _tokenize_block(blk.text)
        stack_toks = _tokenize_block("\n".join(t for _, _, t in self.heading_stack))
        if _matches_any(h_toks, self.clauses) and _matches_all(stack_toks, self.clauses):
            self.pending_heading = (idx, list(self.heading_stack))

    def on_table_header(self, idx: int, blk: _Block) -> None:
        self.flush_table()
        self.active_tbl = (idx, blk.group, blk.text)
        th_toks = _tokenize_block(blk.text)
        ctx_txt = "\n".join(t for _, _, t in self.heading_stack)
        comb_th = _tokenize_block(f"{ctx_txt}\n{blk.text}") if ctx_txt else th_toks
        if _matches_any(th_toks, self.clauses) and _matches_all(comb_th, self.clauses):
            self.pending_tbl = (idx, blk.group, blk.text, list(self.heading_stack))

    def on_body(self, blk: _Block) -> None:
        if blk.kind != "table_row":
            self.flush_table()
            self.active_tbl = None
        blk_toks = _tokenize_block(blk.text)
        if not _matches_any(blk_toks, self.clauses):
            return
        ctx_parts = [t for _, _, t in self.heading_stack]
        if blk.kind == "table_row" and self.active_tbl is not None:
            ctx_parts.append(self.active_tbl[2])
        comb_toks = _tokenize_block("\n".join((*ctx_parts, blk.text))) if ctx_parts else blk_toks
        if not _matches_all(comb_toks, self.clauses):
            return
        self.pending_heading = None
        self.pending_tbl = None
        _emit_stack(self.heading_stack, self.emitted_ctx, self.out_blocks)
        if blk.kind == "table_row" and self.active_tbl is not None and self.active_tbl[0] not in self.emitted_ctx:
            self.emitted_ctx.add(self.active_tbl[0])
            self.out_blocks.append(_Block("table_header", self.active_tbl[2], group=self.active_tbl[1]))
        self.out_blocks.append(blk)
        self.match_count += 1


def filter_matching_blocks(text: str, query_text: str) -> tuple[str, int]:
    """Filter Markdown/text blocks matching `query_text` (accent-folded AND), preserving enclosing headings and table headers."""
    clauses = index.parse_query_clauses(query_text, fold=fold_ascii)
    if not clauses or not text.strip():
        return "", 0
    walk = _MatchWalk(clauses)
    for idx, blk in enumerate(_split_blocks(text)):
        if blk.kind == "heading":
            walk.on_heading(idx, blk)
        elif blk.kind == "table_header":
            walk.on_table_header(idx, blk)
        else:
            walk.on_body(blk)
    walk.flush_table()
    walk.flush_heading()
    return _join_blocks(walk.out_blocks), walk.match_count
