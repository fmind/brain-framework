"""Private append-only event log (`.bf/state/events.jsonl`): crash-tolerant tail scans, dedupe, and compaction."""

from __future__ import annotations

import os
from collections.abc import Collection, Mapping, Sequence
from contextlib import suppress
from datetime import datetime
from typing import Any

from bf import models
from bf.models import Error, clean, decode, encode, now_utc
from bf.storage import Store, append_regular, pread_exact, private_dir, tail_lines, writer

MAX_EVENTS = 10_000
COMPACT_BYTES = 16 << 20
MAX_EVENTS_FILE = 32 << 20
MAX_EVENT_LINE = 1 << 20
MAX_EMIT_BATCH = 4 << 20
MAX_EMIT_EVENTS = 1_000
EVENTS_FILE = "events.jsonl"
STATE_PARTS = (".bf", "state")


def state_dir(store: Store, *, create: bool = True) -> Store:
    return private_dir(store, *STATE_PARTS, create=create)


def _parse_event(raw: bytes) -> dict[str, Any] | None:
    with suppress(Error):
        stripped = raw.strip()
        if stripped and isinstance(
            parsed := decode(stripped, f".bf/state/{EVENTS_FILE}", check_duplicates=False), dict
        ):
            seq = parsed.get("seq")
            if type(seq) is int and seq > 0:
                return dict(parsed)
    return None


def _tail_from_fd(fd: int, size: int, span: int) -> tuple[bytes, int]:
    off = max(0, size - span)
    raw = pread_exact(fd, size - off, off)
    return (raw.split(b"\n", 1)[1] if b"\n" in raw else b"") if off else raw, off


def _latest_seq_fd(fd: int, size: int) -> tuple[int, bool]:
    dirty = False
    for span in (65536, MAX_EVENTS_FILE):
        tail, off = _tail_from_fd(fd, size, span)
        dirty = bool((tail and not tail.endswith(b"\n")) or (not tail and off > 0))
        for ln in reversed(tail.splitlines()):
            if ln.strip():
                if parsed := _parse_event(ln):
                    return int(parsed["seq"]), dirty
                dirty = True
        if off == 0:
            break
    else:
        dirty = True
    return 0, dirty


def _first_seq_fd(fd: int, size: int) -> int:
    min_off = max(0, size - MAX_EVENTS_FILE)
    head = pread_exact(fd, min(size - min_off, 65536), min_off)
    if min_off > 0:
        head = head.split(b"\n", 1)[1] if b"\n" in head else b""
    for ln in head.splitlines():
        if ln.strip() and (parsed := _parse_event(ln)):
            return int(parsed["seq"])
    if size - min_off > 65536:
        tail, _ = _tail_from_fd(fd, size, MAX_EVENTS_FILE)
        for ln in tail.splitlines():
            if ln.strip() and (parsed := _parse_event(ln)):
                return int(parsed["seq"])
    return 0


def _event_tail(st_dir: Store) -> tuple[int, bool]:
    with suppress(FileNotFoundError), st_dir.open_for_reads(EVENTS_FILE) as (fd, info):
        if info.st_size <= 0:
            return 0, False
        return _latest_seq_fd(fd, info.st_size)
    return 0, False


def event_bounds(store: Store) -> tuple[int, int]:
    """Strictly read-only single-fd `(first_seq, latest_seq)` bounds of surviving events in `.bf/state/events.jsonl`."""
    with suppress(FileNotFoundError):
        st_dir = state_dir(store, create=False)
        with st_dir.open_for_reads(EVENTS_FILE) as (fd, info):
            if info.st_size <= 0:
                return 0, 0
            latest, _ = _latest_seq_fd(fd, info.st_size)
            if latest <= 0:
                return 0, 0
            first = _first_seq_fd(fd, info.st_size)
            return (first or latest), latest
    return 0, 0


def latest_event_seq(store: Store) -> int:
    """Return the highest valid `seq` recorded in `.bf/state/events.jsonl` (`0` when absent or empty)."""
    with suppress(FileNotFoundError):
        return _event_tail(state_dir(store, create=False))[0]
    return 0


def _scan_events_backward(fd: int, size: int, floor: int) -> tuple[list[dict[str, Any]], list[int]]:
    # Scan backward from EOF so steady-state reads stay O(delta).
    min_off = max(0, size - MAX_EVENTS_FILE)
    pos = size
    carry = b""
    rev_matched: list[dict[str, Any]] = []
    rev_sizes: list[int] = []
    done = False
    while pos > min_off and not done:
        step = min(65536, pos - min_off)
        pos -= step
        buf = pread_exact(fd, step, pos) + carry
        lines = buf.splitlines()
        if pos > min_off:
            carry = lines[0] if lines else buf
            lines = lines[1:]
        else:
            carry = b""
            if min_off > 0 and lines:
                lines = lines[1:]
        for ln in reversed(lines):
            if parsed := _parse_event(ln):
                if int(parsed["seq"]) <= floor:
                    done = True
                    break
                rev_matched.append(parsed)
                rev_sizes.append(len(ln) + 1)
    rev_matched.reverse()
    rev_sizes.reverse()
    return rev_matched, rev_sizes


def read_events_window(
    store: Store, *, after_seq: int = 0, heal_cursor: bool = True
) -> tuple[list[dict[str, Any]], int, int, list[int]]:
    """Read valid events from `.bf/state/events.jsonl` on one fd, returning `(events, latest_seq, first_seq, line_bytes)`."""
    with suppress(FileNotFoundError):
        st_dir = state_dir(store, create=False)
        with st_dir.open_for_reads(EVENTS_FILE) as (fd, info):
            size = info.st_size
            if size <= 0:
                return [], 0, 0, []
            latest, _ = _latest_seq_fd(fd, size)
            if latest <= 0:
                return [], 0, 0, []
            first = _first_seq_fd(fd, size) or latest
            floor = 0 if (heal_cursor and after_seq > latest) else after_seq
            if floor >= latest:
                return [], latest, first, []
            if floor > 0:
                evs, sizes = _scan_events_backward(fd, size, floor)
                return evs, latest, first, sizes
            tail, _ = _tail_from_fd(fd, size, MAX_EVENTS_FILE)
            all_events: list[dict[str, Any]] = []
            all_sizes: list[int] = []
            for ln in tail.splitlines():
                if parsed := _parse_event(ln):
                    all_events.append(parsed)
                    all_sizes.append(len(ln) + 1)
            return all_events, latest, first, all_sizes
    return [], 0, 0, []


def read_events_meta(
    store: Store, *, after_seq: int = 0, heal_cursor: bool = True
) -> tuple[list[dict[str, Any]], int, int]:
    """Read valid events from `.bf/state/events.jsonl` on a single fd, returning `(events, latest_seq, first_seq)`."""
    evs, latest, first, _ = read_events_window(store, after_seq=after_seq, heal_cursor=heal_cursor)
    return evs, latest, first


def read_events(store: Store, *, after_seq: int = 0) -> tuple[list[dict[str, Any]], int]:
    """Read valid events from `.bf/state/events.jsonl` with crash-tail tolerance and cursor self-healing."""
    evs, latest, _ = read_events_meta(store, after_seq=after_seq, heal_cursor=True)
    return evs, latest


def _valid_events_tail(st_dir: Store, span: int = MAX_EVENTS_FILE) -> list[bytes]:
    tail, _ = st_dir.read_tail(EVENTS_FILE, span, label=f".bf/state/{EVENTS_FILE}")
    return [ln if ln.endswith(b"\n") else ln + b"\n" for ln in tail.splitlines(keepends=True) if _parse_event(ln)]


def _maybe_compact_events(st_dir: Store, size_after: int, prev_seq: int, seq: int) -> None:
    stride = min(1000, max(200, MAX_EVENTS // 10))
    crossed = seq > MAX_EVENTS and (prev_seq // stride) < (seq // stride)
    if size_after > COMPACT_BYTES or crossed:
        all_lines = _valid_events_tail(st_dir, COMPACT_BYTES)
        if len(all_lines) > MAX_EVENTS or size_after > COMPACT_BYTES:
            kept = tail_lines(all_lines, MAX_EVENTS, COMPACT_BYTES >> 1)
            st_dir.write(EVENTS_FILE, b"".join(kept), mode=0o600, durable=True)


def _scan_dedupe_lines(
    lines: Sequence[bytes],
    wanted_keys: set[tuple[str, str, str]],
    ids: set[str],
    id_needles: list[bytes] | None,
    src_needles: list[bytes],
    existing_by_key: dict[tuple[str, str, str], dict[str, Any]],
) -> bool:
    for ln in reversed(lines):
        if id_needles is not None:
            if not any(n in ln for n in id_needles):
                continue
        elif not any(s in ln for s in src_needles):
            continue
        if (
            (parsed := _parse_event(ln))
            and isinstance(pd := parsed.get("data"), dict)
            and isinstance(mid := pd.get("id"), str)
            and mid in ids
        ):
            key = (str(parsed.get("source") or ""), str(parsed.get("kind") or ""), mid)
            if key in wanted_keys:
                existing_by_key.setdefault(key, parsed)
                if len(existing_by_key) == len(wanted_keys):
                    return True
    return False


def _find_dedupe_hits(
    st_dir: Store, wanted_keys: set[tuple[str, str, str]]
) -> dict[tuple[str, str, str], dict[str, Any]]:
    existing_by_key: dict[tuple[str, str, str], dict[str, Any]] = {}
    if not wanted_keys:
        return existing_by_key
    sources = {src for src, _, _ in wanted_keys}
    ids = {mid for _, _, mid in wanted_keys}
    src_needles = [encode(s).rstrip(b"\n") for s in sources]
    id_needles = [encode(wid).rstrip(b"\n") for wid in ids] if len(ids) <= 16 else None
    chunk_needles = id_needles if id_needles is not None else src_needles
    with suppress(FileNotFoundError), st_dir.open_for_reads(EVENTS_FILE) as (fd, info):
        size = info.st_size
        if size <= 0:
            return existing_by_key
        min_off = max(0, size - MAX_EVENTS_FILE)
        pos = size
        carry = b""
        while pos > min_off:
            step = min(65536, pos - min_off)
            pos -= step
            buf = pread_exact(fd, step, pos) + carry
            if pos > min_off:
                nl = buf.find(b"\n")
                if nl < 0:
                    carry = buf
                    continue
                carry = buf[:nl]
                segment = buf[nl + 1 :]
            else:
                carry = b""
                if min_off > 0:
                    nl = buf.find(b"\n")
                    segment = buf[nl + 1 :] if nl >= 0 else b""
                else:
                    segment = buf
            if not segment or not any(n in segment for n in chunk_needles):
                continue
            if _scan_dedupe_lines(segment.splitlines(), wanted_keys, ids, id_needles, src_needles, existing_by_key):
                break
    return existing_by_key


def _plan_events(
    prev_seq: int,
    existing_by_key: dict[tuple[str, str, str], dict[str, Any]],
    prepared: Sequence[tuple[str, str, Any, bool]],
    *,
    ts: str,
    return_existing: bool = False,
) -> tuple[list[dict[str, Any]], list[bytes], int, bool]:
    """Plan new/deduped events in one shared pass used by both locked writes and `dry_run` previews."""
    seq = prev_seq
    batch_bytes: list[bytes] = []
    written_events: list[dict[str, Any]] = []
    deduped_any = False
    for src, ev_k, safe_data, dedupe in prepared:
        if dedupe and isinstance(safe_data, dict) and isinstance(msg_id := safe_data.get("id"), str) and msg_id:
            dk = (src, ev_k, msg_id)
            if dk in existing_by_key:
                deduped_any = True
                if return_existing and len(prepared) == 1 and existing_by_key[dk]:
                    return [existing_by_key[dk]], [], seq, True
                continue
            existing_by_key[dk] = {}
        seq += 1
        event = {
            "seq": seq,
            "id": f"evt-{seq}-{os.urandom(4).hex()}",
            "time": ts,
            "kind": ev_k,
            "source": src,
            "data": safe_data,
        }
        if len(raw_line := encode(event)) > MAX_EVENT_LINE:
            raise Error(f".bf/state/{EVENTS_FILE}: event exceeds {MAX_EVENT_LINE} bytes")
        batch_bytes.append(raw_line)
        written_events.append(event)
        if dedupe and isinstance(safe_data, dict) and isinstance(msg_id := safe_data.get("id"), str) and msg_id:
            existing_by_key[(src, ev_k, msg_id)] = event
    return written_events, batch_bytes, seq, deduped_any


def append_mixed_events_locked(
    st_dir: Store,
    prepared: Sequence[tuple[str, str, Any, bool]],
    *,
    ts: str,
    return_existing: bool = False,
) -> tuple[list[dict[str, Any]], bool]:
    """Append mixed `(source, kind, safe_data, dedupe)` items in one combined dedupe scan + single durable write."""
    wanted_keys: set[tuple[str, str, str]] = {
        (src, ev_k, sd["id"])
        for src, ev_k, sd, dedupe in prepared
        if dedupe and isinstance(sd, dict) and isinstance(sd.get("id"), str) and sd["id"]
    }
    prev_seq, dirty = _event_tail(st_dir)
    if dirty:
        st_dir.write(EVENTS_FILE, b"".join(_valid_events_tail(st_dir)), mode=0o600, durable=True)
        prev_seq = _event_tail(st_dir)[0]

    existing_by_key = _find_dedupe_hits(st_dir, wanted_keys) if wanted_keys else {}
    written_events, batch_bytes, seq, deduped_any = _plan_events(
        prev_seq, existing_by_key, prepared, ts=ts, return_existing=return_existing
    )
    if batch_bytes:
        size_after = append_regular(
            st_dir, EVENTS_FILE, b"".join(batch_bytes), label=f".bf/state/{EVENTS_FILE}", durable=True
        )
        _maybe_compact_events(st_dir, size_after, prev_seq, seq)
    return written_events, deduped_any


def _append_events_batch(
    store: Store,
    source: str,
    entries: Sequence[tuple[str, Mapping[str, Any]]],
    *,
    dedupe: bool = False,
    dry_run: bool = False,
    now: datetime | None = None,
    secrets: Collection[str] = (),
    return_existing: bool = False,
) -> tuple[list[dict[str, Any]], bool]:
    """Atomically append one or more validated events to `.bf/state/events.jsonl` under `write.lock`."""
    if not entries:
        return [], False
    clean(source, "event source")
    if not models.NAME_RE.fullmatch(source):
        raise Error("event source must start with a lowercase letter and use lowercase letters, digits, or '-'")
    prepared: list[tuple[str, str, Any, bool]] = []
    for ev_k, payload in entries:
        clean(ev_k, "event kind")
        if not models.EVENT_KIND_RE.fullmatch(ev_k):
            raise Error(
                "event kind must start with a lowercase letter and use lowercase letters, digits, '.', '_', or '-'"
            )
        prepared.append((source, ev_k, models.redact_value(dict(payload), secrets=secrets), dedupe))

    ts = now_utc(now)
    if dry_run:
        wanted_keys: set[tuple[str, str, str]] = {
            (src, ev_k, sd["id"])
            for src, ev_k, sd, dedupe in prepared
            if dedupe and isinstance(sd, dict) and isinstance(sd.get("id"), str) and sd["id"]
        }
        prev_seq = 0
        existing_by_key: dict[tuple[str, str, str], dict[str, Any]] = {}
        with suppress(FileNotFoundError):
            st_dir = state_dir(store, create=False)
            prev_seq = _event_tail(st_dir)[0]
            if wanted_keys:
                existing_by_key = _find_dedupe_hits(st_dir, wanted_keys)
        preview, _, _, deduped_any = _plan_events(
            prev_seq, existing_by_key, prepared, ts=ts, return_existing=return_existing
        )
        return preview, deduped_any

    with writer(store):
        st_dir = state_dir(store)
        return append_mixed_events_locked(st_dir, prepared, ts=ts, return_existing=return_existing)


def append_event(
    store: Store,
    kind: str,
    source: str,
    data: Mapping[str, Any] | None = None,
    *,
    dedupe: bool = False,
    dry_run: bool = False,
    now: datetime | None = None,
    secrets: Collection[str] = (),
) -> tuple[dict[str, Any], bool]:
    """Append (or dry-run validate) one durable event in `.bf/state/events.jsonl`; return `(event_dict, was_deduped)`."""
    events, deduped = _append_events_batch(
        store,
        source,
        [(kind, dict(data or {}))],
        dedupe=dedupe,
        dry_run=dry_run,
        now=now,
        secrets=secrets,
        return_existing=True,
    )
    return events[0], deduped


def parse_emitted_event(raw_line: bytes, default_kind: str, label: str) -> tuple[str, dict[str, Any]]:
    """Parse one emitted JSONL line into `(event_kind, payload_dict)` without duplicating `kind` inside `data`."""
    parsed = decode(raw_line, label)
    if not isinstance(parsed, dict):
        raise Error(f"{label}: emitted event must be a JSON object")
    payload = dict(parsed)
    raw_k = payload.pop("kind", None)
    if raw_k is not None and not isinstance(raw_k, str):
        raise Error(f"{label}: event kind must be a string")
    ev_kind = models.clean(raw_k or default_kind, f"{label} kind")
    if not models.EVENT_KIND_RE.fullmatch(ev_kind):
        raise Error(f"{label}: invalid event kind")
    return ev_kind, payload


def emit_output_events(
    store: Store,
    name: str,
    default_kind: str,
    out_bytes: bytes,
    *,
    now: datetime | None = None,
    secrets: Collection[str] = (),
) -> int:
    """Validate all JSONL stdout events first (bounded by bytes and count), batch-append deduped events."""
    if len(out_bytes) > MAX_EMIT_BATCH:
        raise Error(f"loops.{name}: emitted output exceeds {MAX_EMIT_BATCH} bytes")
    label = f"loops.{name}"
    parsed_evs: list[tuple[str, dict[str, Any]]] = []
    for idx, raw_ln in enumerate(out_bytes.splitlines(), 1):
        if not (stripped := raw_ln.strip()):
            continue
        if len(parsed_evs) >= MAX_EMIT_EVENTS:
            raise Error(f"loops.{name}: emitted output exceeds {MAX_EMIT_EVENTS} events")
        parsed_evs.append(parse_emitted_event(stripped, default_kind, f"{label} line {idx}"))
    if not parsed_evs:
        return 0
    written, _ = _append_events_batch(store, name, parsed_evs, dedupe=True, now=now, secrets=secrets)
    return len(written)
