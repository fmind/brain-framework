"""Draft 2020-12 JSON Schema definitions for bf.yaml, unified JSONL records, and starter note schemas."""

from __future__ import annotations

import re
from typing import Any, Literal

from bf import models

Kind = Literal["bf", "record"]
DRAFT = "https://json-schema.org/draft/2020-12/schema"
_BASE = "https://fmind.github.io/brain-framework"
_CAL_DATE = (
    r"[0-9]{4}-(?:(?:0[13578]|1[02])-(?:0[1-9]|[12][0-9]|3[01])"
    r"|(?:0[469]|11)-(?:0[1-9]|[12][0-9]|30)|02-(?:0[1-9]|[12][0-9]))"
)
_TS_HMS = r"[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,9})?(?:Z|[+-][0-9]{2}:[0-9]{2})"
_ISO_DT = rf"^{_CAL_DATE}(?:T{_TS_HMS})?$"
ISO_DT_RE = re.compile(rf"^{_CAL_DATE}(?:T{_TS_HMS})?\Z")
_BOOL = {"type": "boolean"}
_NAME_REF = {"type": "string", "pattern": models.NAME}
_ENV_KEY_PAT = r"^[A-Za-z_][A-Za-z0-9_]*$"
_URL_PAT = r"^(?:https?://[^\s/?#]+\S*|(?:mailto|urn):\S+)$"


def _str(max_len: int = 4096, min_len: int = 0, pat: str = "") -> dict[str, Any]:
    extra = {key: val for key, val in (("minLength", min_len), ("pattern", pat)) if val}
    return {"type": "string", "maxLength": max_len, **extra}


def _enum(*values: str) -> dict[str, Any]:
    return {"type": "string", "enum": list(values)}


def _int(min_val: int = 0, max_val: int | None = None) -> dict[str, Any]:
    return {"type": "integer", "minimum": min_val, **({"maximum": max_val} if max_val is not None else {})}


def _arr(items: dict[str, Any], *, max_items: int = 0, min_items: int = 0, unique: bool = False) -> dict[str, Any]:
    extra = {
        key: val for key, val in (("minItems", min_items), ("maxItems", max_items), ("uniqueItems", unique)) if val
    }
    return {"type": "array", "items": items, **extra}


def _desc(schema: dict[str, Any], text: str, **extra: Any) -> dict[str, Any]:
    return {**schema, "description": text, **extra}


def _obj(props: dict[str, Any] | None = None, **kw: Any) -> dict[str, Any]:
    tp: Any = ["object", "null"] if kw.get("opt") else "object"
    out: dict[str, Any] = {"type": tp, "additionalProperties": kw.get("extra", False)}
    extra_meta = (("title", kw.get("title")), ("description", kw.get("desc")), ("minProperties", kw.get("min_props")))
    out.update({key: val for key, val in extra_meta if val})
    if kw.get("req"):
        out["required"] = list(kw["req"])
    if names := kw.get("names"):
        out["propertyNames"] = names if isinstance(names, dict) else {"pattern": names}
    return {**out, "properties": props} if props is not None else out


def _doc(slug: str, title: str, desc: str, body: dict[str, Any]) -> dict[str, Any]:
    return {"$schema": DRAFT, "$id": f"{_BASE}/{slug}.schema.json", "title": title, "description": desc, **body}


_DUR_STR = _str(32, pat=models.DURATION_PAT)
_OVERLAP = {"anyOf": [{"const": 0}, _str(32, pat=models.DURATION_ZERO_PAT)]}
_ENV_MAP = _obj(extra=_str(4096), names=_ENV_KEY_PAT, opt=True)
_ENV_FROM = _arr(_str(128, min_len=1, pat=_ENV_KEY_PAT), max_items=128, unique=True)
_TAG_ITEMS = _arr(_str(128, min_len=1, pat=r"^[^/\\\s]+$"), max_items=200, unique=True)
_META_REF = {"$ref": "#/$defs/Meta"}
_SRC_REF = {**_NAME_REF, "not": {"enum": sorted(models.RESERVED_SOURCES)}}
_EVENT_KIND_STR = _str(128, min_len=1, pat=models.EVENT_KIND_PAT)
_CRON_STR = _str(128, min_len=1, pat=r"^(?:@[A-Za-z]+|[^\s]+(?:[ \t]+[^\s]+){4})$")
_WHERE_SCALAR: dict[str, Any] = {"type": ["string", "number", "integer", "boolean", "null"]}
_WHERE_PRED: dict[str, Any] = {
    "anyOf": [
        _WHERE_SCALAR,
        _obj({"in": _arr(_WHERE_SCALAR, min_items=1, max_items=64)}, req=("in",)),
        _obj({"exists": _BOOL}, req=("exists",)),
        _obj({"prefix": _str(512, min_len=1)}, req=("prefix",)),
    ]
}
_WHERE_MAP = _obj(extra=_WHERE_PRED, names=r"^[A-Za-z_][A-Za-z0-9_.-]{0,127}$", min_props=1)
_EVENT_VAL = {"anyOf": [_EVENT_KIND_STR, {"$ref": "#/$defs/EventMatch"}]}
_TRIG_ITEM = {"anyOf": [_DUR_STR, _CRON_STR, {"$ref": "#/$defs/ScheduleTrigger"}, {"$ref": "#/$defs/EventTrigger"}]}
_WHEN_VAL = {"anyOf": [_TRIG_ITEM, _arr(_TRIG_ITEM, min_items=1, max_items=32)]}
_POOL_INT = _int(1, 32)
_POOL_MAP = {**_obj(extra=_POOL_INT, names=models.NAME, min_props=1), "maxProperties": 32}
_CONCURRENCY_VAL = {"anyOf": [_POOL_INT, _POOL_MAP]}
_INGEST_VAL = {"anyOf": [_enum("upsert", "snapshot"), {"$ref": "#/$defs/Ingest"}]}

_LOOP_PROPS: dict[str, Any] = {
    "description": _desc(_str(512), "Short description of what this loop does for humans and AI agents."),
    "mode": _desc(
        _enum("cycle", "daemon"),
        "Loop execution mode: 'cycle' (run to completion) or 'daemon' (long-running under bf watch).",
        default="cycle",
    ),
    "when": _desc(
        _WHEN_VAL,
        "When a cycle loop runs: duration ('1h'), cron ('0 8 * * 0'), {every|cron, backfill?, overlap?}, {event, debounce?}, list, or omit for manual.",
    ),
    "window": {"$ref": "#/$defs/Window"},
    "run": {"$ref": "#/$defs/Argv"},
    "ingest": _desc(
        _INGEST_VAL,
        "Explicitly ingest stdout JSONL into memories/<source>.jsonl ('upsert'|'snapshot'|{source?, mode?, schema?, search?}).",
    ),
    "emit": _desc(_EVENT_KIND_STR, "Default event kind emitted from stdout JSONL to .bf/state/events.jsonl."),
    "pool": _desc(_NAME_REF, "Named concurrency pool declared under bf.yaml concurrency: (default: 'default')."),
    "timeout": _desc(_DUR_STR, "Max cycle runtime as explicit duration (1s..24h, e.g. 5m, 15m).", default="5m"),
    "env": _desc(
        _ENV_MAP,
        "Explicit loop environment variable values (empty string unsets inherited keys; blocks linker/interpreter hijack keys).",
    ),
    "env_from": _desc(_ENV_FROM, "Host or .env variable names explicitly allowed into this loop."),
    "enabled": _desc(_BOOL, "Enable automatic triggers and daemon supervision.", default=True),
}
_EMIT_SET = {"type": "object", "required": ["emit"]}
_IS_DAEMON = {"type": "object", "required": ["mode"], "properties": {"mode": {"const": "daemon"}}}
_NO_CYCLE = {"properties": dict.fromkeys(("when", "window", "ingest", "timeout", "pool"), False)}
_LOOP_RULES = [{"if": _EMIT_SET, "then": {"not": {"required": ["ingest"]}}}, {"if": _IS_DAEMON, "then": _NO_CYCLE}]

_BRAIN_PROPS: dict[str, Any] = {
    "version": _desc({"type": "integer", "const": models.FORMAT}, "Brain configuration format version."),
    "name": _desc(_NAME_REF, "Stable lowercase identifier for this brain."),
    "description": _desc(_str(1024), "Short description of this brain's scope for humans and AI agents."),
    "timezone": _desc(_str(128, min_len=1), "IANA timezone for cron schedules.", default="UTC"),
    "notes": _desc(
        _arr(_SRC_REF, min_items=1, max_items=32, unique=True),
        "Top-level Markdown note folders compiled into memories/_notes.jsonl.",
        default=list(models.DEFAULT_NOTES),
    ),
    "brains": _desc(_obj(extra=_str(4096, min_len=1), names=models.NAME, opt=True), "Sibling brain aliases for bf://."),
    "search": _obj(
        {
            "exclude": _desc(
                _arr(_SRC_REF, max_items=128, unique=True),
                "Memory sources excluded by default from unscoped bf query and incoming bf review checks (override via --scope or --all-sources; loops and sources may also set search: exclude).",
            )
        },
        min_props=1,
        opt=True,
        desc="Default retrieval settings.",
    ),
    "sources": _desc(
        _obj(extra={"anyOf": [{"$ref": "#/$defs/Source"}, {"type": "null"}]}, names=_SRC_REF, opt=True),
        "Declarative external memory sources (populated via bf ingest) with optional schema binding and search visibility.",
    ),
    "concurrency": _desc(
        _CONCURRENCY_VAL,
        "Max concurrent cycle loops (1..32) or named concurrency pools ({default: 4, agents: 2}; omitted default pool defaults to 4).",
        default=4,
    ),
    "env": _desc(_ENV_MAP, "Shared explicit environment variables for loops (empty string unsets inherited keys)."),
    "loops": _desc(
        _obj(extra={"anyOf": [{"$ref": "#/$defs/Loop"}, {"type": "null"}]}, names=models.NAME, opt=True),
        "Unified loop definitions.",
    ),
}
_WIN_PROPS = {
    "backfill": _desc(_DUR_STR, "Initial BF_START window on first run (now - backfill).", default="1d"),
    "overlap": _desc(_OVERLAP, "Rewind on later runs (last_anchor - overlap).", default="0s"),
}

_BRAIN_DEFS = {
    "Argv": _desc(
        _arr(_str(4096, min_len=1), min_items=1, max_items=64),
        "Literal argv without a shell (supports {{brain}}, {{loop}}, {{state}}, {{start}}, {{end}}, {{trigger}}, {{run}}).",
        title="Argv",
    ),
    "EventMatch": _obj(
        {
            "kind": _desc(
                _EVENT_KIND_STR,
                "Exact event kind to match (lowercase letters, digits, '.', '_', '-'; e.g. records.ingested).",
            ),
            "source": _desc(_NAME_REF, "Exact event source to match (lowercase loop name or 'bf')."),
            "where": _desc(_WHERE_MAP, "Declarative dot-path predicates evaluated against the event object."),
        },
        min_props=1,
        title="EventMatch",
        desc="Event matcher against .bf/state/events.jsonl.",
    ),
    "EventTrigger": _obj(
        {
            "event": _desc(_EVENT_VAL, "Event kind string or matcher object."),
            "debounce": _desc(_DUR_STR, "Trailing-edge coalesce window before firing (1s..1h, e.g. 10s)."),
        },
        req=("event",),
        title="EventTrigger",
        desc="Event subscription trigger with optional trailing-edge debounce.",
    ),
    "Ingest": _obj(
        {
            "source": _desc(_SRC_REF, "Target memories/<source>.jsonl stem (defaults to loop name)."),
            "mode": _desc(_enum("upsert", "snapshot"), "Write mode: upsert or snapshot.", default="upsert"),
            "schema": _desc(_SRC_REF, "Optional schemas/<schema>.json name (for year-partitioned sources)."),
            "search": _desc(
                _enum("include", "exclude"),
                "Include (default) or exclude this source from unscoped bf query and incoming bf review checks.",
                default="include",
            ),
        },
        min_props=1,
        title="Ingest",
        desc="Explicit record ingestion target.",
    ),
    "Loop": {**_obj(_LOOP_PROPS, title="Loop", desc="One loop entry."), "allOf": _LOOP_RULES},
    "ScheduleTrigger": {
        **_obj(
            {
                "every": _desc(_DUR_STR, "Interval schedule duration (e.g. 1h, 1d)."),
                "cron": _desc(_CRON_STR, "5-field POSIX cron expression or @macro."),
                "backfill": _desc(_DUR_STR, "Per-trigger initial BF_START window override."),
                "overlap": _desc(_OVERLAP, "Per-trigger BF_START rewind override."),
            },
            title="ScheduleTrigger",
            desc="Interval or cron trigger with optional per-trigger BF_START window override.",
        ),
        "oneOf": [{"required": ["every"]}, {"required": ["cron"]}],
    },
    "Source": _obj(
        {
            "description": _desc(_str(512), "Short description of this externally ingested memory source."),
            "schema": _desc(
                _SRC_REF,
                "Optional schemas/<schema>.json validated on bf ingest and bf check (defaults to the source name).",
            ),
            "search": _desc(
                _enum("include", "exclude"),
                "Include (default) or exclude this source from unscoped bf query and incoming bf review checks.",
                default="include",
            ),
        },
        title="Source",
        desc="Declarative metadata for a memory source populated outside loops (e.g. via bf ingest).",
    ),
    "Window": _obj(_WIN_PROPS, min_props=1, title="Window", desc="Time window for BF_START/BF_END."),
}
BF_SCHEMA = _doc(
    "bf",
    "Config",
    "Brain Framework configuration and loop orchestration (bf.yaml).",
    {**_obj(_BRAIN_PROPS, req=("version", "name")), "$defs": _BRAIN_DEFS},
)

_STALE_ANY = [_DUR_STR, {"type": "string", "minLength": 10, "pattern": _ISO_DT}]
_RECORD_PROPS: dict[str, Any] = {
    "id": _desc(_str(4096, min_len=1), "Stable source-local record identifier (required for memory)."),
    "title": _desc(_str(4096, min_len=1), "Human-readable title."),
    "entity": _desc(_str(4096, min_len=1), "Canonical entity URI or source:id alias."),
    "type": _desc(_str(128, min_len=1), "Domain subtype (e.g. guide, project, issue, usage)."),
    "status": _desc(_str(128, min_len=1), "Lifecycle status (e.g. draft, stable, active, open, done)."),
    "description": _desc(_str(16384), "Short description of the note or record."),
    "ref": _desc(_str(4200, min_len=1), "Universal brain-local reference (note path or source:id)."),
    "source": _desc(_NAME_REF, "Owning source name (note dir or memories/<source>.jsonl)."),
    "kind": _desc(_enum("note", "memory"), "Top-level record kind (note or memory)."),
    "text": _desc(_str(4 << 20), "Plain or Markdown body text."),
    "url": _desc(_str(8192, min_len=1, pat=_URL_PAT), "Canonical external URL (https, http, mailto, or urn)."),
    "created": _desc({"type": "string", "minLength": 10, "pattern": _ISO_DT}, "Creation or event ISO date/timestamp."),
    "updated": _desc({"type": "string", "minLength": 10, "pattern": _ISO_DT}, "Last-updated ISO date/timestamp."),
    "ingested_at": _desc({"type": "string", "minLength": 10, "pattern": _ISO_DT}, "UTC ingestion timestamp."),
    "stale_after": _desc({"anyOf": _STALE_ANY}, "Review freshness threshold (explicit duration like 90d or ISO date)."),
    "review_aliases": _desc(_BOOL, "Set false on hub notes to skip incoming alias matching in bf review."),
    "tags": _desc(_TAG_ITEMS, "Unique tags without whitespace or slashes."),
    "aliases": _desc(_arr(_str(1024, min_len=1), max_items=200), "Alternate identifiers resolved by bf read/review."),
    "attributes": _desc({"type": "object"}, "Optional sensor-specific domain attributes."),
    "headings": _desc(_arr({"$ref": "#/$defs/Heading"}), "Compiled Markdown headings with optional attr_list meta."),
    "links": _desc(_arr({"$ref": "#/$defs/Link"}, max_items=2000), "Normalized outgoing links."),
    "tasks": _desc(_arr({"$ref": "#/$defs/Task"}), "Compiled Markdown checklist tasks."),
    "sha256": _desc({"type": "string", "pattern": r"^[0-9a-f]{64}$"}, "SHA-256 hex digest of source Markdown bytes."),
}
_RECORD_DEFS = {
    "Meta": _obj(extra=_str(4096), title="Meta", names=r"^[A-Za-z_][A-Za-z0-9_.-]*$"),
    "Heading": _obj(
        {"id": _str(256, min_len=1), "title": _str(4096), "level": _int(1, 6), "meta": _META_REF},
        req=("id", "title", "level"),
        title="Heading",
    ),
    "Link": _obj(
        {
            "to": _desc(_str(8192, min_len=1), "Universal ref: note path, source:id, bf://<brain>/<ref>, or URL."),
            "kind": _enum("note", "record", "brain", "url"),
            "anchor": _str(2048),
            "meta": _META_REF,
            "section": _str(256),
        },
        req=("to", "kind"),
        title="Link",
    ),
    "Task": _obj(
        {"text": _str(4096, min_len=1), "done": _BOOL, "section": _str(256), "meta": _META_REF},
        req=("text", "done"),
        title="Task",
    ),
}
_RECORD_IF = {
    "if": {"required": ["kind"], "properties": {"kind": {"const": "memory"}}},
    "then": {"required": ["id"]},
}
RECORD_SCHEMA = _doc(
    "record",
    "Record",
    "Unified JSON record schema enforced natively on compiled notes and ingested records in memories/*.jsonl.",
    {**_obj(_RECORD_PROPS, req=("ref", "source", "kind", "title"), extra=True), **_RECORD_IF, "$defs": _RECORD_DEFS},
)

SCHEMAS: dict[Kind, dict[str, Any]] = {"bf": BF_SCHEMA, "record": RECORD_SCHEMA}

_STARTER_STATUSES: dict[str, tuple[str, ...]] = {
    "concepts": ("draft", "stable", "deprecated"),
    "projects": ("active", "paused", "done", "archived"),
    "actions": ("open", "done", "cancelled"),
}


def starter_note_schema(folder: str) -> dict[str, Any]:
    """Return an optional idiomatic Draft 2020-12 note schema for `schemas/<folder>.json`."""
    label, statuses = folder.replace("-", " ").title(), _STARTER_STATUSES.get(folder, ("draft", "stable", "deprecated"))
    props = {
        "type": _str(128, min_len=1),
        "status": _enum(*statuses),
        "description": _str(16384),
    }
    req = ("type", "status", "created") if folder == "actions" else ("type", "status")
    return {
        "$schema": DRAFT,
        **_obj(
            props,
            req=req,
            extra=True,
            title=f"{label}Note",
            desc=f"Optional domain schema for authored Markdown notes in {folder}/.",
        ),
    }
