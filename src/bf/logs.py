"""Strictly read-only loop log inspection (`bf logs`) over private `logs/<loop>.jsonl` streams."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import suppress
from typing import Any

from bf import config, models
from bf.models import Error, InputError, clean, decode
from bf.storage import Store, private_dir

_MAX_LOG_READ_BYTES = 2 << 20


def validate_logs_args(
    loop: str = "", *, run_id: str = "", limit: int = 20, all_items: bool = False
) -> tuple[str, str]:
    """Validate brain-independent `bf logs` arguments, returning `(clean_loop, clean_run_id)`."""
    lp = loop.strip()
    if lp and not models.NAME_RE.fullmatch(lp):
        raise InputError("loop name must use lowercase letters, digits, and hyphens")
    rid = models.as_input(clean, run_id.strip(), "--run") if run_id else ""
    models.check_limit(limit, all_items=all_items)
    return lp, rid


def _is_error_log_entry(entry: Mapping[str, Any]) -> bool:
    sev = str(entry.get("severity") or "").upper()
    if sev in {"ERROR", "CRITICAL", "FATAL"}:
        return True
    if entry.get("error") or str(entry.get("message") or "") == "loop.failed":
        return True
    return type(ec := entry.get("exit_code")) is int and ec != 0


def _read_one_log_file(logs_dir: Store, loop_name: str, *, errors_only: bool, run_id: str) -> list[dict[str, Any]]:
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
    limit: int = 20,
    all_items: bool = False,
) -> dict[str, Any]:
    """Strictly read-only inspection of `logs/<loop>.jsonl` (or merged recent entries across `logs/*.jsonl`)."""
    lp, rid = validate_logs_args(loop, run_id=run_id, limit=limit, all_items=all_items)
    cfg = config.load(store)
    if lp and lp not in cfg.loops:
        raise InputError(f"unknown loop {lp!r} in bf.yaml")
    entries: list[dict[str, Any]] = []
    with suppress(FileNotFoundError):
        logs_dir = private_dir(store, "logs", create=False)
        if lp:
            entries = _read_one_log_file(logs_dir, lp, errors_only=errors_only, run_id=rid)
        else:
            _, log_files = logs_dir.subdirs("")
            multi: list[tuple[str, str, int, dict[str, Any]]] = []
            for leaf in log_files:
                if not leaf.endswith(".jsonl"):
                    continue
                stem = leaf[:-6]
                if not models.NAME_RE.fullmatch(stem):
                    continue
                for idx, item in enumerate(_read_one_log_file(logs_dir, stem, errors_only=errors_only, run_id=rid)):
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
