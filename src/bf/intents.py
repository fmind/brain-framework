"""Signed action intent and approval queue stored in `.bf/state/intents.json` (`0600`)."""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from bf import config, events, models, timers
from bf.events import state_dir
from bf.models import Error, InputError, as_input, clean, decode, digest, encode, now_utc, parse_iso_utc
from bf.storage import Store, writer

INTENTS_FILE = "intents.json"
_INTENTS_VERSION = 1
_MAX_INTENTS_BYTES = 2 << 20
_MAX_INTENTS = 500
_MAX_TITLE_CHARS = 256
_INTENT_ID_RE = re.compile(r"^[1-9][0-9]{0,15}\Z")
_SHA_PREFIX_RE = re.compile(r"^[0-9a-f]{7,64}\Z")
_STATUS_CHOICES = frozenset(("pending", "approved", "rejected", "expired", "all"))


def _clean_title(raw: str) -> str:
    cleaned = " ".join(models.strip_unsafe_text(raw).split())
    if not cleaned:
        raise InputError("--title must be nonempty")
    return cleaned[:_MAX_TITLE_CHARS]


def _check_intent_id(raw_id: str) -> str:
    iid = raw_id.strip()
    if not _INTENT_ID_RE.fullmatch(iid):
        raise InputError("intent id must be a positive integer")
    return iid


def _intent_digest(kind: str, data: Mapping[str, Any]) -> str:
    return digest(encode({"kind": kind, "data": dict(data)}))


def _effective_status(item: Mapping[str, Any], now: datetime) -> str:
    st = str(item.get("status") or "pending")
    if st == "pending":
        exp = parse_iso_utc(str(item.get("expires_at") or ""))
        if exp is not None and exp <= now:
            return "expired"
    return st


def _read_store(store: Store) -> tuple[int, list[dict[str, Any]]]:
    try:
        raw = state_dir(store, create=False).read(INTENTS_FILE, _MAX_INTENTS_BYTES, private=True)
    except FileNotFoundError:
        return 1, []
    parsed = decode(raw, f".bf/state/{INTENTS_FILE}")
    if not isinstance(parsed, dict):
        raise Error(f".bf/state/{INTENTS_FILE}: expected a JSON object")
    nxt = parsed.get("next_id", 1)
    if type(nxt) is not int or nxt < 1:
        raise Error(f".bf/state/{INTENTS_FILE}: invalid next_id")
    raw_items = parsed.get("items", [])
    if not isinstance(raw_items, list):
        raise Error(f".bf/state/{INTENTS_FILE}: items must be a JSON array")
    return nxt, [dict(it) for it in raw_items if isinstance(it, dict)]


def _save_store(store: Store, next_id: int, items: list[dict[str, Any]]) -> None:
    payload = encode({"version": _INTENTS_VERSION, "next_id": next_id, "items": items})
    if len(payload) > _MAX_INTENTS_BYTES:
        raise Error(f".bf/state/{INTENTS_FILE}: exceeds {_MAX_INTENTS_BYTES} bytes")
    state_dir(store, create=True).write(INTENTS_FILE, payload, mode=0o600, durable=True)


def _check_view_intent_allowed(cfg: config.Config, kind: str, view: str) -> str:
    active_name = config.active_view_name(view)
    if not active_name:
        return ""
    spec = config.resolve_view(cfg, active_name)
    if spec is None or kind not in spec.allow_intents:
        raise InputError(f"view {active_name!r} does not allow proposing intent kind {kind!r}")
    return active_name


def _proposed_event_payload(intent: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": str(intent["id"]),
        "kind": str(intent["kind"]),
        "source": str(intent["source"]),
        "title": str(intent["title"]),
        "sha256": str(intent["sha256"]),
        "expires_at": str(intent["expires_at"]),
    }
    if nb := intent.get("not_before"):
        out["not_before"] = str(nb)
    return out


def propose_intent(
    store: Store,
    kind: str,
    title: str,
    *,
    source: str = "bf",
    data: Mapping[str, Any] | None = None,
    expires: str = "7d",
    at: str = "",
    in_dur: str = "",
    dedupe_key: str = "",
    view: str = "",
    dry_run: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Propose a pending SHA-256-sealed action intent and emit `intent.proposed`."""
    as_input(clean, kind, "intent kind")
    if not models.EVENT_KIND_RE.fullmatch(kind):
        raise InputError("intent kind must match ^[a-z][a-z0-9._-]{0,127}$")
    src = source.strip() or "bf"
    if not models.NAME_RE.fullmatch(src):
        raise InputError("--source must use lowercase letters, digits, and hyphens")
    cfg = config.load(store)
    _check_view_intent_allowed(cfg, kind, view)
    title_clean = _clean_title(title)
    safe_data = models.sanitize_record_strings(dict(data or {}), label="intent")
    redacted_data = models.redact_value(safe_data)
    if not isinstance(redacted_data, dict):
        raise InputError("intent data must be a JSON object")
    if at and in_dur:
        raise InputError("specify at most one of --at or --in")
    instant = datetime.now(UTC) if now is None else now.astimezone(UTC)
    exp_s = as_input(models.parse_duration, expires, "--expires", maximum=365 * 86_400)
    expires_at = now_utc(instant + timedelta(seconds=exp_s))
    not_before = timers.resolve_fire_at(at=at, in_dur=in_dur, now=instant) if (at or in_dur) else ""
    d_key = as_input(clean, dedupe_key.strip(), "--dedupe-key") if dedupe_key.strip() else ""
    sha = _intent_digest(kind, redacted_data)
    stamp = now_utc(instant)

    if dry_run:
        preview = {
            "id": "dry-run",
            "kind": kind,
            "source": src,
            "title": title_clean,
            "data": redacted_data,
            "sha256": sha,
            "status": "pending",
            "created": stamp,
            "updated": stamp,
            "expires_at": expires_at,
            **({"not_before": not_before} if not_before else {}),
            **({"dedupe_key": d_key} if d_key else {}),
        }
        return {"ok": True, "brain": cfg.name, "intent": preview, "deduped": False, "dry_run": True}

    with writer(store):
        next_id, items = _read_store(store)
        if d_key:
            for existing in items:
                if existing.get("dedupe_key") == d_key and _effective_status(existing, instant) == "pending":
                    return {"ok": True, "brain": cfg.name, "intent": existing, "deduped": True, "dry_run": False}
        if len(items) >= _MAX_INTENTS:
            raise Error(f".bf/state/{INTENTS_FILE}: exceeds {_MAX_INTENTS} intents; run bf intent prune")
        intent: dict[str, Any] = {
            "id": str(next_id),
            "kind": kind,
            "source": src,
            "title": title_clean,
            "data": redacted_data,
            "sha256": sha,
            "status": "pending",
            "created": stamp,
            "updated": stamp,
            "expires_at": expires_at,
            **({"not_before": not_before} if not_before else {}),
            **({"dedupe_key": d_key} if d_key else {}),
        }
        if len(encode(intent)) > events.MAX_EVENT_LINE - 1024:
            raise Error(f".bf/state/{INTENTS_FILE}: intent exceeds {events.MAX_EVENT_LINE - 1024} bytes")
        items.append(intent)
        _save_store(store, next_id + 1, items)
        events.append_event(store, "intent.proposed", src, _proposed_event_payload(intent), now=instant, locked=True)
    return {"ok": True, "brain": cfg.name, "intent": intent, "deduped": False, "dry_run": False}


def list_intents(
    store: Store,
    brain_name: str,
    *,
    status: str = "pending",
    kind: str = "",
    limit: int = 20,
    all_items: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Strictly read-only listing of action intents filtered by status and kind."""
    st_filter = status.strip().lower() or "pending"
    if st_filter not in _STATUS_CHOICES:
        raise InputError(f"--status must be one of: {', '.join(sorted(_STATUS_CHOICES))}")
    if kind and not models.EVENT_KIND_RE.fullmatch(kind):
        raise InputError("--kind must match ^[a-z][a-z0-9._-]{0,127}$")
    models.check_limit(limit, all_items=all_items, label="--limit")
    instant = datetime.now(UTC) if now is None else now.astimezone(UTC)
    _, items = _read_store(store)
    matched: list[dict[str, Any]] = []
    for item in items:
        eff = _effective_status(item, instant)
        if st_filter != "all" and eff != st_filter:
            continue
        if kind and item.get("kind") != kind:
            continue
        matched.append({**item, "status": eff})
    total = len(matched)
    truncated = (not all_items) and total > limit
    selected = matched[-limit:] if truncated else matched
    out = [redacted for it in selected if isinstance(redacted := models.redact_value(it), dict)]
    return {
        "ok": True,
        "brain": brain_name,
        "count": len(out),
        "total": total,
        "truncated": truncated,
        "items": out,
    }


def show_intent(store: Store, brain_name: str, intent_id: str, *, now: datetime | None = None) -> dict[str, Any]:
    """Strictly read-only lookup of a single action intent by ID."""
    iid = _check_intent_id(intent_id)
    instant = datetime.now(UTC) if now is None else now.astimezone(UTC)
    _, items = _read_store(store)
    for item in items:
        if str(item.get("id") or "") == iid:
            shown = {**item, "status": _effective_status(item, instant)}
            return {"ok": True, "brain": brain_name, "intent": models.redact_value(shown)}
    raise Error(f"intent {iid!r} not found")


def _check_approvable(item: Mapping[str, Any], iid: str, sha256_prefix: str, instant: datetime) -> None:
    eff = _effective_status(item, instant)
    if eff != "pending":
        raise InputError(f"intent {iid!r} is {eff} and cannot be approved")
    if sha256_prefix:
        pfx = sha256_prefix.strip().lower()
        if not _SHA_PREFIX_RE.fullmatch(pfx):
            raise InputError("--sha256 must be 7 to 64 lowercase hex characters")
        if not str(item.get("sha256") or "").startswith(pfx):
            raise InputError(f"intent {iid!r} sha256 does not match prefix {pfx!r}")


def approve_intent(
    store: Store,
    brain_name: str,
    intent_id: str,
    *,
    sha256_prefix: str = "",
    reason: str = "",
    at: str = "",
    in_dur: str = "",
    dry_run: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Approve a pending intent (verifying optional SHA-256 prefix) and emit or schedule `intent.approved`."""
    iid = _check_intent_id(intent_id)
    if at and in_dur:
        raise InputError("specify at most one of --at or --in")
    instant = datetime.now(UTC) if now is None else now.astimezone(UTC)
    override_nb = timers.resolve_fire_at(at=at, in_dur=in_dur, now=instant) if (at or in_dur) else ""
    clean_reason = " ".join(models.strip_unsafe_text(reason).split())[:256] if reason else ""

    if dry_run:
        _, items = _read_store(store)
        target = next((it for it in items if str(it.get("id") or "") == iid), None)
        if target is None:
            raise Error(f"intent {iid!r} not found")
        _check_approvable(target, iid, sha256_prefix, instant)
        eff_nb = override_nb or str(target.get("not_before") or "")
        return {
            "ok": True,
            "brain": brain_name,
            "intent": {**target, "status": "approved", **({"not_before": eff_nb} if eff_nb else {})},
            "scheduled": bool(eff_nb and (nb_dt := parse_iso_utc(eff_nb)) is not None and nb_dt > instant),
            "dry_run": True,
        }

    with writer(store):
        next_id, items = _read_store(store)
        idx = next((i for i, it in enumerate(items) if str(it.get("id") or "") == iid), None)
        if idx is None:
            raise Error(f"intent {iid!r} not found")
        target = dict(items[idx])
        _check_approvable(target, iid, sha256_prefix, instant)
        eff_nb = override_nb or str(target.get("not_before") or "")
        target["status"] = "approved"
        target["updated"] = now_utc(instant)
        if eff_nb:
            target["not_before"] = eff_nb
        if clean_reason:
            target["reason"] = clean_reason
        payload: dict[str, Any] = {
            "id": iid,
            "kind": str(target["kind"]),
            "source": str(target["source"]),
            "title": str(target["title"]),
            "sha256": str(target["sha256"]),
            "data": target.get("data") or {},
            **({"reason": clean_reason} if clean_reason else {}),
        }
        if len(encode(payload)) > events.MAX_EVENT_LINE - 512:
            raise Error(
                f".bf/state/{INTENTS_FILE}: intent approval payload exceeds {events.MAX_EVENT_LINE - 512} bytes"
            )
        items[idx] = target
        _save_store(store, next_id, items)
        nb_dt = parse_iso_utc(eff_nb) if eff_nb else None
        scheduled = bool(nb_dt is not None and nb_dt > instant)
        if scheduled:
            timers.schedule_timer(
                store,
                "intent.approved",
                str(target["source"]),
                payload,
                fire_at=eff_nb,
                timer_id=f"intent-{iid}",
                dedupe=True,
                now=instant,
                locked=True,
            )
        else:
            events.append_event(
                store, "intent.approved", str(target["source"]), payload, dedupe=True, now=instant, locked=True
            )
    return {"ok": True, "brain": brain_name, "intent": target, "scheduled": scheduled, "dry_run": False}


def reject_intent(
    store: Store,
    brain_name: str,
    intent_id: str,
    *,
    reason: str = "",
    dry_run: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Reject a pending intent and emit `intent.rejected`."""
    iid = _check_intent_id(intent_id)
    instant = datetime.now(UTC) if now is None else now.astimezone(UTC)
    clean_reason = " ".join(models.strip_unsafe_text(reason).split())[:256] if reason else ""
    if dry_run:
        _, items = _read_store(store)
        target = next((it for it in items if str(it.get("id") or "") == iid), None)
        if target is None:
            raise Error(f"intent {iid!r} not found")
        if (eff := _effective_status(target, instant)) != "pending":
            raise InputError(f"intent {iid!r} is {eff} and cannot be rejected")
        return {"ok": True, "brain": brain_name, "intent": {**target, "status": "rejected"}, "dry_run": True}

    with writer(store):
        next_id, items = _read_store(store)
        idx = next((i for i, it in enumerate(items) if str(it.get("id") or "") == iid), None)
        if idx is None:
            raise Error(f"intent {iid!r} not found")
        target = dict(items[idx])
        if (eff := _effective_status(target, instant)) != "pending":
            raise InputError(f"intent {iid!r} is {eff} and cannot be rejected")
        target["status"] = "rejected"
        target["updated"] = now_utc(instant)
        if clean_reason:
            target["reason"] = clean_reason
        items[idx] = target
        _save_store(store, next_id, items)
        payload = {
            "id": iid,
            "kind": str(target["kind"]),
            "source": str(target["source"]),
            "title": str(target["title"]),
            "sha256": str(target["sha256"]),
            **({"reason": clean_reason} if clean_reason else {}),
        }
        events.append_event(
            store, "intent.rejected", str(target["source"]), payload, dedupe=True, now=instant, locked=True
        )
    return {"ok": True, "brain": brain_name, "intent": target, "dry_run": False}


def prune_intents(
    store: Store,
    brain_name: str,
    *,
    older_than: str = "30d",
    dry_run: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Remove non-pending (or expired) intents older than `older_than`."""
    cutoff_s = as_input(models.parse_duration, older_than, "--older-than", maximum=365 * 86_400)
    instant = datetime.now(UTC) if now is None else now.astimezone(UTC)
    cutoff = instant - timedelta(seconds=cutoff_s)

    def _keep(item: Mapping[str, Any]) -> bool:
        if _effective_status(item, instant) == "pending":
            return True
        upd = parse_iso_utc(str(item.get("updated") or item.get("created") or ""))
        return upd is None or upd > cutoff

    if dry_run:
        _, items = _read_store(store)
        kept = [it for it in items if _keep(it)]
        return {"ok": True, "brain": brain_name, "removed": len(items) - len(kept), "dry_run": True}
    with writer(store):
        next_id, items = _read_store(store)
        kept = [it for it in items if _keep(it)]
        removed = len(items) - len(kept)
        if removed:
            _save_store(store, next_id, kept)
    return {"ok": True, "brain": brain_name, "removed": removed, "dry_run": False}
