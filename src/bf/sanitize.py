"""Unicode/terminal sanitization and secret redaction primitives."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Collection, Iterable
from typing import Literal

CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
TEXT_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
_ASCII_TEXT_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
LINE_SEPS = frozenset(("\u2028", "\u2029"))

_PEM_TAG = r"[A-Z0-9 ]{0,40}(?:PRIVATE KEY|PRIVATE KEY BLOCK)-----"
PEM_BEG_RE = re.compile(rf"-----BEGIN {_PEM_TAG}")
PEM_END_RE = re.compile(rf"-----END {_PEM_TAG}")
_PEM_BODY = rf"(?:(?!-----(?:BEGIN|END) {_PEM_TAG})[\s\S]){{0,65536}}"


class PemFilter:
    """Stateful multi-line PEM private-key suppressor used by `proc.drain_tail`."""

    __slots__ = ("in_pem", "max_bytes", "pem_bytes")

    def __init__(self, max_bytes: int = 16384) -> None:
        self.in_pem = False
        self.pem_bytes = 0
        self.max_bytes = max_bytes

    def filter_line(self, text: str, nbytes: int, *, oversized: bool = False) -> Literal["pass", "drop", "redact"]:
        """Classify one line: `'drop'` (suppress), `'redact'` (emit `[REDACTED]`), or `'pass'` (normal processing)."""
        begs = [m.start() for m in PEM_BEG_RE.finditer(text)]
        ends = [m.start() for m in PEM_END_RE.finditer(text)]
        last_beg, last_end = (begs[-1] if begs else -1), (ends[-1] if ends else -1)
        if self.in_pem:
            self.pem_bytes += nbytes
            if last_end > last_beg:
                self.in_pem, self.pem_bytes = False, 0
                return "drop"
            if last_beg > last_end:
                self.pem_bytes = 0
                return "drop"
            if oversized or self.pem_bytes <= self.max_bytes:
                return "drop"
            self.in_pem, self.pem_bytes = False, 0
        if begs:
            if last_beg > last_end:
                self.in_pem, self.pem_bytes = True, 0
            return "redact"
        return "pass"

    def scan_dropped(self, text: str) -> bool:
        """Track PEM markers across discarded chunks of an oversized line; return True when entering a new PEM block."""
        begs = [m.start() for m in PEM_BEG_RE.finditer(text)]
        ends = [m.start() for m in PEM_END_RE.finditer(text)]
        if not begs and not ends:
            return False
        last_beg, last_end = (begs[-1] if begs else -1), (ends[-1] if ends else -1)
        if last_beg > last_end:
            entered = not self.in_pem
            self.in_pem, self.pem_bytes = True, 0
            return entered
        if last_end > last_beg:
            self.in_pem, self.pem_bytes = False, 0
        return False


_KV_KEY = (
    r"(?i:(?<![A-Za-z0-9_-])(?=[A-Za-z0-9_-]{1,128}(?:\\?[\"'])?\s*[:=])"
    r"(?:(?:[A-Za-z0-9_-]{0,64}?(?:password|passwd|passphrase|secret|private[_-]?key|api[_-]?key"
    r"|access[_-]?key|credential[s]?|authorization|cookie)(?:[_-][A-Za-z0-9_-]{1,64}+)?)"
    r"|(?:(?:[A-Za-z0-9_-]{1,64}?[_-])?(?:token|jwt)))(?![A-Za-z0-9_-]))"
)
_KV_VAL = r'(?:\\?"(?:[^"\\\r\n]|\\.){1,8192}"?|\\?\'(?:[^\'\\\r\n]|\\.){1,8192}\'?|[^\s"\',;}{\]]{1,8192})'
_SECRET_RE = re.compile(
    r"(?i:\bbearer\s+[A-Za-z0-9._~+/=-]{8,}"
    r"|\b(?:proxy[_-]?)?authorization(?:\\?[\"'])?\s*[:=]\s*(?:\\?[\"'])?[A-Za-z0-9._-]+\s+[A-Za-z0-9._~+/=,-]{8,}(?:\\?[\"'])?"
    r"|\b(?:set-)?cookie(?:\\?[\"'])?\s*[:=]\s*(?:\\?[\"'])?[^\r\n\"']{6,2048}(?:\\?[\"'])?)"
    r"|(?<=://)[^/\s:@]{0,128}:[^/\s@]{1,4096}(?=@)"
    r"|(?:gh[pousr]_|github_pat_|glpat-|AKIA|ASIA|AIza|ya29\.|sk-|sk_live_|sk_test_|rk_live_|whsec_|xox[baprs]-|npm_|pypi-|hf_)[A-Za-z0-9._-]{8,}"
    r"|\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"
    rf"|-----BEGIN {_PEM_TAG}{_PEM_BODY}(?:-----END {_PEM_TAG})?"
    rf"|{_KV_KEY}(?:\\?[\"'])?\s*[:=]\s*{_KV_VAL}"
)
KV_KEY_RE = re.compile(
    r"(?i)(?:password|passwd|passphrase|secret|private[_-]?key|api[_-]?key|access[_-]?key|credential|authorization|cookie|token|jwt)"
)


def is_invisible_char(ch: str) -> bool:
    """Return True for Unicode format controls (`Cf`), Variation Selectors, and Tags (`U+E0000..U+E01EF`)."""
    code = ord(ch)
    if code < 0x80:
        return False
    return unicodedata.category(ch) == "Cf" or 0xFE00 <= code <= 0xFE0F or 0xE0000 <= code <= 0xE01EF


def invisible(value: str) -> bool:
    """Return True if `value` contains any invisible Unicode format, tag, or variation-selector character."""
    return not value.isascii() and any(is_invisible_char(ch) for ch in value)


def escape_char(ch: str) -> str:
    """Encode `ch` as UTF-16BE `\\uXXXX` escapes."""
    units = ch.encode("utf-16-be").hex()
    return "".join(f"\\u{units[i : i + 4]}" for i in range(0, len(units), 4))


def printable(text: str) -> str:
    """Escape C0/C1 controls, Unicode line/paragraph separators, and invisible format/tag chars for safe terminals."""
    if text.isascii() and not CONTROL_RE.search(text):
        return text
    out: list[str] = []
    for ch in text:
        code = ord(ch)
        if code < 0x20 or 0x7F <= code <= 0x9F or ch in LINE_SEPS or is_invisible_char(ch):
            out.append(escape_char(ch))
        else:
            out.append(ch)
    return "".join(out)


def strip_unsafe_text(value: str) -> str:
    """Strip C0/C1 terminal controls (keeping `\\t`, `\\n`) and invisible format/tag chars; normalize `\\r`/Zl/Zp."""
    if value.isascii() and "\r" not in value and _ASCII_TEXT_CTRL.search(value) is None:
        return value
    norm = value.replace("\r\n", "\n").replace("\r", "\n")
    out: list[str] = []
    for ch in norm:
        code = ord(ch)
        if ch in LINE_SEPS:
            out.append("\n")
        elif ch in {"\t", "\n"}:
            out.append(ch)
        elif code < 0x20 or 0x7F <= code <= 0x9F or is_invisible_char(ch):
            continue
        else:
            out.append(ch)
    return "".join(out)


def normalize_secrets(secrets: Iterable[str] = ()) -> tuple[str, ...]:
    """Return unique secret strings of length `>= 8`, sorted longest-first for greedy redaction."""
    return tuple(sorted({s for s in secrets if len(s) >= 8}, key=len, reverse=True))


def redact_secrets(text: str, *, secrets: Collection[str] = ()) -> str:
    """Scrub exact secret literals (`len >= 8`) first, then common tokens, private keys, JWTs, and URL credentials."""
    out = text
    for secret in normalize_secrets(secrets):
        if secret in out:
            out = out.replace(secret, "[REDACTED]")
    return _SECRET_RE.sub("[REDACTED]", out)


def redact_truncated_prefix(text: str, keep_chars: int, *, secrets: Collection[str] = ()) -> str:
    """Redact `text` and drop its trailing `keep_chars` safety margin in original-character coordinates."""
    cut = len(text) - keep_chars
    if cut <= 0:
        return ""
    spans: list[tuple[int, int]] = [m.span() for m in _SECRET_RE.finditer(text)]
    for secret in normalize_secrets(secrets):
        pos = 0
        while (idx := text.find(secret, pos)) != -1:
            spans.append((idx, idx + len(secret)))
            pos = idx + len(secret)
    if not spans:
        return text[:cut].rstrip()
    spans.sort()
    merged: list[tuple[int, int]] = []
    for s, e in spans:
        if s >= cut:
            break
        if merged and s <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))
    out: list[str] = []
    cur = 0
    for s, e in merged:
        if s > cur:
            out.append(text[cur:s])
        out.append("[REDACTED]")
        cur = min(e, cut)
    if cur < cut:
        out.append(text[cur:cut])
    return "".join(out).rstrip()
