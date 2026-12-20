"""Strictly read-only loop log inspection (`bf logs`) over private `logs/<loop>.jsonl` streams."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from typing import Any

from bf import config, models
from bf.models import Error, InputError, clean, decode, parse_iso_utc
from bf.storage import Store, private_dir

_MAX_LOG_READ_BYTES = 2 << 20


def parse_since_cutoff(raw: str, *, now: datetime | None = None) -> datetime | None:
    """Parse `--since` as either an explicit duration (`24h`, `7d`) or ISO date/timestamp."""
    cleaned = raw.strip()
    if not cleaned:
        return None
    instant = datetime.now(UTC) if now is None else now.astimezone(UTC)
    if len(cleaned) <= 32 and models.DURATION_RE.fullmatch(cleaned):
        secs = models.as_input(models.parse_duration, cleaned, "--since", maximum=365 * 86_400)
        return instant - timedelta(seconds=secs)
    norm = models.as_input(models.normalize_iso_date_or_time, cleaned, "--since")
    iso_val = f"{norm}T00:00:00Z" if len(norm) == 10 else norm
    return parse_iso_utc(iso_val)


def validate_logs_args(
    loop: str = "", *, run_id: str = "", since: str = "", limit: int = 20, all_items: bool = False
) -> tuple[str, str]:
    """Validate brain-independent `bf logs` arguments, returning `(clean_loop, clean_run_id)`."""
    lp = loop.strip()
    if lp and not models.NAME_RE.fullmatch(lp):
        raise InputError("loop name must use lowercase letters, digits, and hyphens")
    rid = models.as_input(clean, run_id.strip(), "--run") if run_id else ""
    if since:
        parse_since_cutoff(since)
    models.check_limit(limit, all_items=all_items)
    return lp, rid


def _is_error_log_entry(entry: Mapping[str, Any]) -> bool:
    if str(entry.get("message") or "") in {"loop.skipped", "loop.deferred"}:
        return False
    sev = str(entry.get("severity") or "").upper()
    if sev in {"ERROR", "CRITICAL", "FATAL"}:
        return True
    if entry.get("error") or str(entry.get("message") or "") == "loop.failed":
        return True
    return type(ec := entry.get("exit_code")) is int and ec not in {0, models.EXIT_SKIPPED, models.EXIT_TEMPFAIL}


def _matches_since(entry: Mapping[str, Any], cutoff: datetime | None) -> bool:
    if cutoff is None:
        return True
    ts_raw = str(entry.get("time") or entry.get("ended") or entry.get("started") or "")
    ts_dt = parse_iso_utc(ts_raw)
    return ts_dt is not None and ts_dt >= cutoff


def _read_one_log_file(
    logs_dir: Store, loop_name: str, *, errors_only: bool, run_id: str, cutoff: datetime | None
) -> list[dict[str, Any]]:
    leaf = f"{loop_name}.jsonl"
    try:
        raw, _ = logs_dir.read_tail(leaf, _MAX_LOG_READ_BYTES, label=f"logs/{leaf}")
    except FileNotFoundError:
        return []
    entries: list[dict[str, Any]] = []
    for raw_ln in raw.split(b"\n"):
        if not (stripped := raw_ln.strip()):
            continue
        with suppress(Error):
            parsed = decode(stripped, f"logs/{leaf}", check_duplicates=False)
            if not isinstance(parsed, dict):
                continue
            item = dict(parsed)
            item.setdefault("loop", loop_name)
            if run_id and str(item.get("run") or "") != run_id:
                continue
            if not _matches_since(item, cutoff):
                continue
            if errors_only and not _is_error_log_entry(item):
                continue
            entries.append(item)
    return entries


def read_logs(
    store: Store,
    loop: str = "",
    *,
    errors_only: bool = False,
    run_id: str = "",
    since: str = "",
    limit: int = 20,
    all_items: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Strictly read-only inspection of `logs/<loop>.jsonl` (or merged recent entries across `logs/*.jsonl`)."""
    lp, rid = validate_logs_args(loop, run_id=run_id, since=since, limit=limit, all_items=all_items)
    cutoff = parse_since_cutoff(since, now=now) if since else None
    cfg = config.load(store)
    if lp and lp not in cfg.loops:
        raise InputError(f"unknown loop {lp!r} in bf.yaml")
    entries: list[dict[str, Any]] = []
    with suppress(FileNotFoundError):
        logs_dir = private_dir(store, "logs", create=False)
        if lp:
            entries = _read_one_log_file(logs_dir, lp, errors_only=errors_only, run_id=rid, cutoff=cutoff)
        else:
            _, log_files = logs_dir.subdirs("")
            multi: list[tuple[str, str, int, dict[str, Any]]] = []
            for leaf in log_files:
                if not leaf.endswith(".jsonl"):
                    continue
                stem = leaf[:-6]
                if not models.NAME_RE.fullmatch(stem):
                    continue
                for idx, item in enumerate(
                    _read_one_log_file(logs_dir, stem, errors_only=errors_only, run_id=rid, cutoff=cutoff)
                ):
                    multi.append((str(item.get("time") or ""), stem, idx, item))
            multi.sort(key=lambda row: (row[0], row[1], row[2]))
            entries = [row[3] for row in multi]
    total = len(entries)
    truncated = (not all_items) and total > limit
    selected = entries[-limit:] if truncated else entries
    items = [redacted for item in selected if isinstance(redacted := models.redact_value(item), dict)]
    return {
        "ok": True,
        "brain": cfg.name,
        **({"loop": lp} if lp else {}),
        "count": len(items),
        "total": total,
        "truncated": truncated,
        "items": items,
    }
