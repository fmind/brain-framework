"""Token-lean Markdown URL stripping (`--no-urls`), deterministic link IDs (`--link-ids`/`--links`), and block-level filtering (`--match`) for `bf read`."""

from __future__ import annotations

import itertools
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field

from bf import index
from bf.index import WORD_RE
from bf.markdown_syntax import step_fence
from bf.query import fold_ascii

MAX_LINK_SPEC_IDS = 10_000

_AUTOLINK_RE = re.compile(r"<(?:https?://|mailto:)[^>\s]+>", re.IGNORECASE)
_REF_DEF_RE = re.compile(r"^ {0,3}\[(?!\^)([^\]]+)\]:[ \t]+(\S.*)$")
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


@dataclass(frozen=True, slots=True)
class _LineScanIndex:
    """Precomputed O(N) bracket, paren, code-span, and delimiter lookup tables for a single line."""

    code_end: dict[int, int]
    bracket_close: dict[int, int]
    paren_close: dict[int, int]
    next_non_ws: list[int]
    next_gt: list[int]
    next_dq: list[int]
    next_sq: list[int]
    next_rb: list[int]


def _next_unescaped_table(line: str, target: str) -> list[int]:
    n = len(line)
    out = [-1] * (n + 1)
    nxt = -1
    i = n - 1
    while i >= 0:
        if line[i] == target:
            bs = 0
            j = i - 1
            while j >= 0 and line[j] == "\\":
                bs += 1
                j -= 1
            if bs % 2 == 0:
                nxt = i
        out[i] = nxt
        i -= 1
    return out


def _next_non_ws_table(line: str) -> list[int]:
    n = len(line)
    out = [n] * (n + 1)
    nxt = n
    for i in range(n - 1, -1, -1):
        if line[i] not in " \t":
            nxt = i
        out[i] = nxt
    return out


def _build_code_end_map(line: str) -> dict[int, int]:
    runs: list[tuple[int, int, int]] = []
    pos, n = 0, len(line)
    while pos < n:
        if line[pos] == "`":
            end = pos
            while end < n and line[end] == "`":
                end += 1
            runs.append((pos, end, end - pos))
            pos = end
        else:
            pos += 1
    last_by_len: dict[int, int] = {}
    code_end: dict[int, int] = {}
    for start, end, length in reversed(runs):
        if (close_end := last_by_len.get(length)) is not None:
            code_end[start] = close_end
        else:
            code_end[start] = end
        last_by_len[length] = end
    return code_end


def _build_bracket_close(line: str, code_end: Mapping[int, int]) -> dict[int, int]:
    bracket_close: dict[int, int] = {}
    b_stack: list[int] = []
    pos, n = 0, len(line)
    while pos < n:
        ch = line[pos]
        if ch == "\\" and pos + 1 < n:
            pos += 2
        elif ch == "`":
            pos = code_end.get(pos, pos + 1)
        elif ch == "[":
            b_stack.append(pos)
            pos += 1
        elif ch == "]":
            if b_stack:
                bracket_close[b_stack.pop()] = pos
            pos += 1
        else:
            pos += 1
    return bracket_close


def _build_paren_close(
    line: str, code_end: Mapping[int, int], next_dq: Sequence[int], next_sq: Sequence[int]
) -> dict[int, int]:
    paren_close: dict[int, int] = {}
    p_stack: list[int] = []
    pos, n = 0, len(line)
    while pos < n:
        ch = line[pos]
        if ch == "\\" and pos + 1 < n:
            pos += 2
        elif ch == "`" and not p_stack:
            pos = code_end.get(pos, pos + 1)
        elif ch in {'"', "'"} and p_stack and pos > 0 and line[pos - 1] in " \t":
            q_end = (next_dq if ch == '"' else next_sq)[pos + 1]
            pos = q_end + 1 if q_end != -1 else pos + 1
        elif ch == "(":
            p_stack.append(pos)
            pos += 1
        elif ch == ")":
            if p_stack:
                paren_close[p_stack.pop()] = pos
            pos += 1
        else:
            pos += 1
    return paren_close


def _build_line_index(line: str) -> _LineScanIndex:
    code_end = _build_code_end_map(line)
    next_non_ws = _next_non_ws_table(line)
    next_gt = _next_unescaped_table(line, ">")
    next_dq = _next_unescaped_table(line, '"')
    next_sq = _next_unescaped_table(line, "'")
    next_rb = _next_unescaped_table(line, "]")
    bracket_close = _build_bracket_close(line, code_end)
    paren_close = _build_paren_close(line, code_end, next_dq, next_sq)
    return _LineScanIndex(code_end, bracket_close, paren_close, next_non_ws, next_gt, next_dq, next_sq, next_rb)


def _scan_inline_dest_indexed(line: str, open_paren: int, idx: _LineScanIndex) -> int:
    n = len(line)
    pos = idx.next_non_ws[open_paren + 1]
    if pos < n and line[pos] == "<":
        end_ang = idx.next_gt[pos + 1]
        if end_ang == -1:
            return -1
        tail = idx.next_non_ws[end_ang + 1]
        if tail < n and line[tail] == ")":
            return tail
        if tail < n and line[tail] in {'"', "'"}:
            q_table = idx.next_dq if line[tail] == '"' else idx.next_sq
            q_end = q_table[tail + 1]
            if q_end != -1:
                after_q = idx.next_non_ws[q_end + 1]
                if after_q < n and line[after_q] == ")":
                    return after_q
        return -1
    return idx.paren_close.get(open_paren, -1)


def _extract_inline_target(raw_inner: str) -> str:
    """Extract the link destination from inside `(...)` or after `[id]:`, handling `<...>` and optional titles."""
    inner = raw_inner.strip()
    if not inner:
        return ""
    if inner.startswith("<"):
        end_ang = inner.find(">", 1)
        return inner[1:end_ang].strip() if end_ang != -1 else ""
    depth, pos, n = 0, 0, len(inner)
    while pos < n:
        ch = inner[pos]
        if ch == "\\" and pos + 1 < n:
            pos += 2
            continue
        if ch in " \t" and depth == 0:
            return inner[:pos]
        if ch == "(":
            depth += 1
        elif ch == ")" and depth > 0:
            depth -= 1
        pos += 1
    return inner


def _parse_ref_def(line: str) -> tuple[str, str] | None:
    if (m := _REF_DEF_RE.match(line)) is None:
        return None
    key = str(m.group(1)).strip().lower()
    target = _extract_inline_target(m.group(2))
    return (key, target) if target else None


def _split_md_lines(text: str) -> tuple[list[str], bool]:
    had_trailing_nl = text.endswith("\n")
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if had_trailing_nl and lines and lines[-1] == "":
        lines.pop()
    return lines, had_trailing_nl


def _collect_ref_defs(lines: Sequence[str]) -> dict[str, str]:
    ref_defs: dict[str, str] = {}
    fence = ""
    for ln in lines:
        fence, in_fence = step_fence(fence, ln)
        if not in_fence and (parsed := _parse_ref_def(ln)) is not None:
            ref_defs.setdefault(parsed[0], parsed[1])
    return ref_defs


def extract_ref_defs(markdown_body: str) -> dict[str, str]:
    """Collect `[id]: target` reference link definitions outside code fences (first definition wins)."""
    if not markdown_body:
        return {}
    return _collect_ref_defs(_split_md_lines(markdown_body)[0])


def _try_parse_link(
    line: str, start: int, ref_defs: Mapping[str, str], idx: _LineScanIndex
) -> tuple[bool, str, str, int] | None:
    is_img = line[start] == "!"
    bracket = start + 1 if is_img else start
    close_b = idx.bracket_close.get(bracket, -1)
    if close_b == -1:
        return None
    label = line[bracket + 1 : close_b]
    after = close_b + 1
    if after < len(line) and line[after] == "(":
        close_p = _scan_inline_dest_indexed(line, after, idx)
        if close_p == -1:
            return None
        target = _extract_inline_target(line[after + 1 : close_p])
        return is_img, label, target, close_p + 1
    if after < len(line) and line[after] == "[" and (ref_end := idx.next_rb[after + 1]) != -1:
        ref_key = (line[after + 1 : ref_end] or label).strip().lower()
        if ref_key in ref_defs:
            return is_img, label, ref_defs[ref_key], ref_end + 1
    return None


def _strip_line_urls(line: str, ref_defs: Mapping[str, str]) -> str:
    idx = _build_line_index(line)
    out: list[str] = []
    pos, n = 0, len(line)
    while pos < n:
        ch = line[pos]
        if ch == "`":
            end = idx.code_end.get(pos, pos + 1)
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
            hit := _try_parse_link(line, pos, ref_defs, idx)
        ) is not None:
            out.append(hit[1])
            pos = hit[3]
        else:
            out.append(ch)
            pos += 1
    return "".join(out).rstrip() if out else ""


def _rewrite_md_lines(
    text: str,
    line_fn: Callable[[str, Mapping[str, str]], str],
    *,
    ref_defs: Mapping[str, str] | None = None,
) -> str:
    if not text:
        return text
    lines, had_trailing_nl = _split_md_lines(text)
    defs = ref_defs if ref_defs is not None else _collect_ref_defs(lines)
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
            out_lines.append(line_fn(ln, defs))

    while out_lines and not out_lines[-1].strip() and dropped_ref:
        out_lines.pop()
    result = "\n".join(out_lines)
    return f"{result}\n" if had_trailing_nl and result else result


def strip_markdown_urls(text: str) -> str:
    """Strip inline Markdown link targets, reference definitions, and URL autolinks while preserving code spans/fences."""
    return _rewrite_md_lines(text, _strip_line_urls)


def _iter_line_targets(line: str, ref_defs: Mapping[str, str]) -> Iterator[str]:
    idx = _build_line_index(line)
    pos, n = 0, len(line)
    while pos < n:
        ch = line[pos]
        if ch == "`":
            pos = idx.code_end.get(pos, pos + 1)
        elif ch == "<" and (m := _AUTOLINK_RE.match(line, pos)):
            yield m.group(0)[1:-1]
            pos = m.end()
        elif (ch == "[" or (ch == "!" and pos + 1 < n and line[pos + 1] == "[")) and (
            hit := _try_parse_link(line, pos, ref_defs, idx)
        ) is not None:
            if hit[2]:
                yield hit[2]
            pos = hit[3]
        else:
            pos += 1


def _iter_body_targets(markdown_body: str, *, ref_defs: Mapping[str, str] | None = None) -> Iterator[str]:
    if not markdown_body:
        return
    lines, _ = _split_md_lines(markdown_body)
    defs = ref_defs if ref_defs is not None else _collect_ref_defs(lines)
    fence = ""
    for ln in lines:
        fence, in_fence = step_fence(fence, ln)
        if not in_fence and not _REF_DEF_RE.match(ln):
            yield from _iter_line_targets(ln, defs)


def extract_link_map(markdown_body: str) -> dict[str, str]:
    """Assign deterministic 1-based string IDs (`"1"`..`"N"`) in first-appearance order across `markdown_body`, deduplicating targets."""
    seen: set[str] = set()
    link_map: dict[str, str] = {}
    for target in _iter_body_targets(markdown_body):
        if target not in seen:
            seen.add(target)
            link_map[str(len(link_map) + 1)] = target
    return link_map


def extract_used_link_ids(
    markdown_body: str,
    link_map: Mapping[str, str],
    *,
    ref_defs: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Return the subset of `link_map` appearing in `markdown_body`, keeping canonical note-wide IDs in order."""
    target_to_id: dict[str, str] = {}
    for lid, tgt in link_map.items():
        target_to_id.setdefault(tgt, lid)
    used = {
        lid
        for target in _iter_body_targets(markdown_body, ref_defs=ref_defs)
        if (lid := target_to_id.get(target)) is not None
    }
    return {lid: tgt for lid, tgt in link_map.items() if lid in used}


def _replace_line_urls_with_ids(line: str, ref_defs: Mapping[str, str], target_to_id: Mapping[str, str]) -> str:
    idx = _build_line_index(line)
    out: list[str] = []
    pos, n = 0, len(line)
    while pos < n:
        ch = line[pos]
        if ch == "`":
            end = idx.code_end.get(pos, pos + 1)
            out.append(line[pos:end])
            pos = end
        elif ch == "<" and (m := _AUTOLINK_RE.match(line, pos)):
            lid = target_to_id.get(m.group(0)[1:-1])
            out.append(f"[{lid}]" if lid is not None else m.group(0))
            pos = m.end()
        elif (ch == "[" or (ch == "!" and pos + 1 < n and line[pos + 1] == "[")) and (
            hit := _try_parse_link(line, pos, ref_defs, idx)
        ) is not None:
            is_img, label, target, end_pos = hit
            lid = target_to_id.get(target) if target else None
            out.append(f"{'!' if is_img else ''}[{label}][{lid}]" if lid is not None else line[pos:end_pos])
            pos = end_pos
        else:
            out.append(ch)
            pos += 1
    return "".join(out).rstrip() if out else ""


def replace_markdown_urls_with_ids(
    markdown_body: str,
    link_map: Mapping[str, str],
    *,
    ref_defs: Mapping[str, str] | None = None,
) -> str:
    """Replace Markdown link targets, reference links, and autolinks with `[label][N]` / `![alt][N]` / `[N]` using `link_map`."""
    if not markdown_body:
        return markdown_body
    target_to_id: dict[str, str] = {}
    for lid, tgt in link_map.items():
        target_to_id.setdefault(tgt, lid)
    return _rewrite_md_lines(
        markdown_body,
        lambda ln, defs: _replace_line_urls_with_ids(ln, defs, target_to_id),
        ref_defs=ref_defs,
    )


def _parse_pos_int(raw: str, tok: str) -> int:
    if not (raw.isascii() and raw.isdigit()):
        raise ValueError(f"invalid link ID {tok!r}; expected positive integer or start-end range")
    val = int(raw)
    if val < 1:
        raise ValueError(f"link ID must be >= 1, got {tok!r}")
    return val


def _parse_link_token(tok: str) -> range:
    if "-" not in tok:
        num = _parse_pos_int(tok, tok)
        return range(num, num + 1)
    parts = tok.split("-")
    if len(parts) != 2:
        raise ValueError(f"invalid link ID range {tok!r}")
    lo, hi = _parse_pos_int(parts[0], tok), _parse_pos_int(parts[1], tok)
    if lo > hi:
        raise ValueError(f"reversed link ID range {tok!r}: start exceeds end")
    if hi - lo + 1 > MAX_LINK_SPEC_IDS:
        raise ValueError(f"link ID range {tok!r} exceeds maximum of {MAX_LINK_SPEC_IDS:,} IDs")
    return range(lo, hi + 1)


def parse_link_spec(spec: str) -> set[int] | None:
    """Parse `--links SPEC` (`'all'` -> `None`, or positive IDs/ranges like `'1,4,10-12'`), raising `ValueError` on invalid specs."""
    raw = spec.strip()
    if not raw:
        raise ValueError("--links must be 'all' or comma-separated positive IDs/ranges (e.g. 1,4,10-12)")
    if raw.lower() == "all":
        return None
    ids: set[int] = set()
    for part in raw.split(","):
        tok = part.strip()
        if not tok:
            raise ValueError(f"empty item in --links spec {spec!r}")
        rng = _parse_link_token(tok)
        if len(ids) + len(rng) > MAX_LINK_SPEC_IDS and len(ids | set(rng)) > MAX_LINK_SPEC_IDS:
            raise ValueError(f"--links selection exceeds maximum of {MAX_LINK_SPEC_IDS:,} IDs")
        ids.update(rng)
    return ids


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
    words = [str(w) for w in WORD_RE.findall(fold_ascii(text))]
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
    matched_idxs: set[int] = field(default_factory=set)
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
            self.matched_idxs.add(t_idx)
            self.match_count += 1

    def flush_heading(self) -> None:
        if self.pending_heading is None:
            return
        h_idx, h_stack = self.pending_heading
        self.pending_heading = None
        if h_idx not in self.emitted_ctx:
            _emit_stack(h_stack, self.emitted_ctx, self.out_blocks)
            self.matched_idxs.add(h_idx)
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

    def on_body(self, idx: int, blk: _Block) -> None:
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
        self.matched_idxs.add(idx)
        self.match_count += 1


def _expand_context_indices(blocks: Sequence[_Block], matched: set[int], context: int) -> set[int]:
    if context <= 0 or not matched:
        return set(matched)
    selected = set(matched)
    n = len(blocks)
    for m_idx in matched:
        if blocks[m_idx].kind in {"heading", "table_header"}:
            continue
        for step_dir in (-1, 1):
            cur = m_idx + step_dir
            taken = 0
            while 0 <= cur < n and taken < context:
                kind = blocks[cur].kind
                if kind == "heading":
                    break
                if kind != "table_header":
                    selected.add(cur)
                    taken += 1
                cur += step_dir
    return selected


def _emit_selected_blocks(blocks: Sequence[_Block], selected: set[int]) -> list[_Block]:
    emitted_ctx: set[int] = set()
    final_blocks: list[_Block] = []
    heading_stack: list[tuple[int, int, str]] = []
    active_tbl: tuple[int, int, str] | None = None
    for idx, blk in enumerate(blocks):
        if blk.kind == "heading":
            active_tbl = None
            while heading_stack and heading_stack[-1][1] >= blk.level:
                heading_stack.pop()
            heading_stack.append((idx, blk.level, blk.text))
            if idx in selected:
                _emit_stack(heading_stack, emitted_ctx, final_blocks)
            continue
        if blk.kind == "table_header":
            active_tbl = (idx, blk.group, blk.text)
            if idx in selected and idx not in emitted_ctx:
                _emit_stack(heading_stack, emitted_ctx, final_blocks)
                emitted_ctx.add(idx)
                final_blocks.append(blk)
            continue
        if blk.kind != "table_row":
            active_tbl = None
        if idx not in selected:
            continue
        _emit_stack(heading_stack, emitted_ctx, final_blocks)
        if blk.kind == "table_row" and active_tbl is not None and active_tbl[0] not in emitted_ctx:
            emitted_ctx.add(active_tbl[0])
            final_blocks.append(_Block("table_header", active_tbl[2], group=active_tbl[1]))
        final_blocks.append(blk)
    return final_blocks


def filter_matching_blocks(text: str, query_text: str, *, context: int = 0) -> tuple[str, int]:
    """Filter Markdown/text blocks matching `query_text` (accent-folded AND), preserving enclosing headings and table headers."""
    clauses = index.parse_query_clauses(query_text, fold=fold_ascii)
    if not clauses or not text.strip():
        return "", 0
    blocks = _split_blocks(text)
    walk = _MatchWalk(clauses)
    for idx, blk in enumerate(blocks):
        if blk.kind == "heading":
            walk.on_heading(idx, blk)
        elif blk.kind == "table_header":
            walk.on_table_header(idx, blk)
        else:
            walk.on_body(idx, blk)
    walk.flush_table()
    walk.flush_heading()
    if context <= 0 or walk.match_count == 0:
        return _join_blocks(walk.out_blocks), walk.match_count
    selected = _expand_context_indices(blocks, walk.matched_idxs, context)
    return _join_blocks(_emit_selected_blocks(blocks, selected)), walk.match_count
