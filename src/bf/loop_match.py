"""Pure-Python event predicate matching, trailing-edge debounce, and pending-event filtering."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from bf import events, models
from bf.config import EventMatch
from bf.storage import Store

type EventsTuple = tuple[list[dict[str, Any]], int, int]


def _resolve_dot_path(obj: Mapping[str, Any], path: str) -> tuple[bool, Any]:
    cur: Any = obj
    for part in path.split("."):
        if isinstance(cur, Mapping) and part in cur:
            cur = cur[part]
        else:
            return False, None
    return True, cur


def _scalar_eq(actual: Any, expected: Any) -> bool:
    if isinstance(actual, bool) or isinstance(expected, bool):
        return type(actual) is type(expected) and actual == expected
    return actual == expected


def match_event_where(ev: Mapping[str, Any], where: Mapping[str, Any]) -> bool:
    """Evaluate declarative dot-path predicates (`exact`, `{in}`, `{exists}`, `{prefix}`) against one event."""
    for path_key, pred in where.items():
        found, val = _resolve_dot_path(ev, path_key)
        if isinstance(pred, Mapping):
            if "exists" in pred:
                if bool(pred["exists"]) != found:
                    return False
            elif "in" in pred:
                if not found or not any(_scalar_eq(val, cand) for cand in pred["in"]):
                    return False
            elif "prefix" in pred and (
                not found or not isinstance(val, str) or not val.startswith(str(pred["prefix"]))
            ):
                return False
        else:
            if not found or not _scalar_eq(val, pred):
                return False
    return True


def rule_matches(ev: Mapping[str, Any], rule: EventMatch, *, self_name: str = "") -> bool:
    """Return True if event `ev` matches subscription `rule`, skipping self-loop lifecycle echo."""
    if (
        self_name
        and not rule.source
        and ev.get("source") == self_name
        and ev.get("kind") in {"loop.succeeded", "loop.failed"}
    ):
        return False
    if rule.kind and ev.get("kind") != rule.kind:
        return False
    if rule.source and ev.get("source") != rule.source:
        return False
    return not rule.where or match_event_where(ev, rule.where)


def event_debounce_remaining(
    matched_evs: Sequence[Mapping[str, Any]],
    rules: Sequence[EventMatch],
    now: datetime,
    *,
    self_name: str = "",
) -> float:
    """Return earliest remaining trailing-edge debounce seconds across per-debounce groups (`0.0` when any group is ready)."""
    if not matched_evs or not rules:
        return 0.0
    by_debounce: dict[int, list[datetime]] = {}
    for ev in matched_evs:
        matching_rules = [r for r in rules if rule_matches(ev, r, self_name=self_name)]
        if not matching_rules:
            continue
        deb = min(r.debounce for r in matching_rules)
        if deb <= 0:
            return 0.0
        if (dt := models.parse_iso_utc(str(ev.get("time") or ""))) is not None:
            by_debounce.setdefault(deb, []).append(dt.astimezone(UTC))
    if not by_debounce:
        return 0.0
    utc_now = now.astimezone(UTC)
    waits: list[float] = []
    for deb, times in by_debounce.items():
        first_dt, last_dt = min(times), max(times)
        trailing = last_dt + timedelta(seconds=deb)
        max_wait = first_dt + timedelta(seconds=min(deb * 4, 3600))
        ready_at = min(trailing, max_wait)
        waits.append(min(float(deb), max(0.0, (ready_at - utc_now).total_seconds())))
    return min(waits)


def pending_events(
    store: Store,
    last_seq: int,
    rules: Sequence[EventMatch],
    *,
    self_name: str = "",
    events_data: EventsTuple | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Return `(matching_events, latest_seq)` since `last_seq` from `.bf/state/events.jsonl` in pure Python."""
    if not rules:
        return [], 0
    if events_data is not None:
        all_evs, latest, _ = events_data
        floor = 0 if (latest and last_seq > latest) else last_seq
        cands = [ev for ev in all_evs if int(ev["seq"]) > floor]
    else:
        cands, latest = events.read_events(store, after_seq=last_seq)
    if not cands:
        return [], latest
    matched = [ev for ev in cands if any(rule_matches(ev, rule, self_name=self_name) for rule in rules)]
    return matched, latest
