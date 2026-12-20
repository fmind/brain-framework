"""Draft 2020-12 JSON Schemas for bf.yaml and unified JSONL records, backed by offline `jsonschema-rs`."""

from __future__ import annotations

import copy
from collections.abc import Callable
from functools import cache, lru_cache
from typing import TYPE_CHECKING, Any, Literal

from bf import models, refs
from bf.models import Error, InputError, decode
from bf.storage import Store

if TYPE_CHECKING:
    from jsonschema_rs import Draft202012Validator as Validator
    from jsonschema_rs import ValidationError

Kind = Literal["bf", "record"]
_DRAFT = "https://json-schema.org/draft/2020-12/schema"
_BASE = "https://fmind.github.io/brain-framework"
_CAL_DATE = (
    r"[0-9]{4}-(?:(?:0[13578]|1[02])-(?:0[1-9]|[12][0-9]|3[01])"
    r"|(?:0[469]|11)-(?:0[1-9]|[12][0-9]|30)|02-(?:0[1-9]|[12][0-9]))"
)
_TS_HMS = r"[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,9})?(?:Z|[+-][0-9]{2}:[0-9]{2})"
_ISO_DT = rf"^{_CAL_DATE}(?:T{_TS_HMS})?$"
_ISO_DT_STR: dict[str, Any] = {"type": "string", "minLength": 10, "pattern": _ISO_DT}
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
    return {"$schema": _DRAFT, "$id": f"{_BASE}/{slug}.schema.json", "title": title, "description": desc, **body}


_DUR_STR = _str(32, pat=models.DURATION_PAT)
_ACTIVE_HOURS_STR = _str(11, min_len=11, pat=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]-(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
_OVERLAP = {"anyOf": [{"const": 0}, _str(32, pat=models.DURATION_ZERO_PAT)]}
_ENV_MAP = _obj(extra=_str(4096), names=_ENV_KEY_PAT, opt=True)
_ENV_FROM = _arr(_str(128, min_len=1, pat=_ENV_KEY_PAT), max_items=128, unique=True)
_TAG_ITEMS = _arr(_str(128, min_len=1, pat=r"^[^/\\\s]+$"), max_items=200, unique=True)
_META_REF = {"$ref": "#/$defs/Meta"}
_SRC_REF = {**_NAME_REF, "not": {"enum": sorted(models.RESERVED_MEMORY_SOURCES)}}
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
_LOOP_INGEST_VAL = {"anyOf": [{"const": False}, _enum("upsert", "snapshot"), {"$ref": "#/$defs/Ingest"}]}
_VIEW_NOTE_PAT = r"^(?:concepts|projects|actions)(?:/[^\s/\\]+)*$"

_LOOP_PROPS: dict[str, Any] = {
    "description": _desc(_str(512), "Short description of what this loop does for humans and AI agents."),
    "group": _desc(_NAME_REF, "Optional taxonomy label for grouping loops (e.g. sensor, routine, agent)."),
    "view": _desc(
        _NAME_REF,
        "Optional read-only view declared under bf.yaml views:, enforced automatically via BF_VIEW.",
    ),
    "mode": _desc(
        _enum("cycle", "daemon"),
        "Loop execution mode: 'cycle' (run to completion) or 'daemon' (long-running under bf watch).",
        default="cycle",
    ),
    "when": _desc(
        _WHEN_VAL,
        "When a cycle loop runs: duration ('1h'), cron ('0 8 * * 0'), {every|cron, backfill?, overlap?, max_delay?, active_hours?}, {event, debounce?, active_hours?}, list, or omit for manual.",
    ),
    "window": {"$ref": "#/$defs/Window"},
    "run": {"$ref": "#/$defs/Argv"},
    "gate": _desc(
        {"anyOf": [{"const": False}, {"$ref": "#/$defs/Argv"}]},
        "Optional pre-run filter command (exit 10 skips run, exit 75 defers, exit 0 passes stdout to run stdin; false opts out of a group default).",
    ),
    "gate_timeout": _desc(_DUR_STR, "Max pre-run gate runtime as explicit duration (1s..1h, e.g. 60s).", default="60s"),
    "network": _desc(
        _BOOL, "Defer cycle execution while bf watch detects offline connectivity after wake.", default=False
    ),
    "home": _desc(
        _enum("inherit", "isolated"),
        "Process HOME/XDG profile: 'inherit' (default) or 'isolated' (.bf/state/<loop>/home/).",
        default="inherit",
    ),
    "ingest": _desc(
        _LOOP_INGEST_VAL,
        "Explicitly ingest stdout JSONL into memories/<loop>.jsonl ('upsert'|'snapshot'|{mode?, schema?, search?}|false to opt out of a group default).",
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
_NO_CYCLE = {
    "properties": dict.fromkeys(
        ("when", "window", "ingest", "timeout", "pool", "gate", "gate_timeout", "network"), False
    )
}
_LOOP_RULES = [{"if": _EMIT_SET, "then": {"not": {"required": ["ingest"]}}}, {"if": _IS_DAEMON, "then": _NO_CYCLE}]

_BRAIN_PROPS: dict[str, Any] = {
    "version": _desc({"type": "integer", "const": models.FORMAT}, "Brain configuration format version."),
    "name": _desc(_NAME_REF, "Stable lowercase identifier for this brain."),
    "description": _desc(_str(1024), "Short description of this brain's scope for humans and AI agents."),
    "timezone": _desc(_str(128, min_len=1), "IANA timezone for cron schedules.", default="UTC"),
    "brains": _desc(
        _obj(extra=_str(4096, min_len=1), names=models.NAME, opt=True),
        "Sibling brain aliases for cross-brain relative note reads/links (<alias>/<note>).",
    ),
    "sources": _desc(
        _obj(extra={"anyOf": [{"$ref": "#/$defs/Source"}, {"type": "null"}]}, names=_SRC_REF, opt=True),
        "Declarative external memory sources (populated via bf ingest) with optional schema binding and search visibility.",
    ),
    "views": _desc(
        _obj(extra={"$ref": "#/$defs/View"}, names=models.NAME, opt=True),
        "Declarative read-only allowlist views enforced by --view NAME or BF_VIEW.",
    ),
    "check": _obj(
        {
            "citations": _desc(
                {"anyOf": [_BOOL, _arr(_SRC_REF, min_items=1, max_items=128, unique=True)]},
                "Warn on unresolved inline <prefix>:<id> citations in Markdown notes (true for all memory sources and non-identity alias prefixes, or an explicit list such as [drive, mail, task]).",
            ),
            "max_section_lines": _desc(
                _int(1, 100_000),
                "Warn when any leaf Markdown section exceeds this line count (e.g. 100).",
            ),
            "max_section_bytes": _desc(
                _int(1, models.MAX_NOTE),
                "Warn when any leaf Markdown section exceeds this UTF-8 byte size (e.g. 8192).",
            ),
        },
        min_props=1,
        opt=True,
        desc="Optional note hygiene checks enforced by bf check (and failed by --strict).",
    ),
    "concurrency": _desc(
        _CONCURRENCY_VAL,
        "Max concurrent cycle loops (1..32) or named integer pools ({default: 4, agents: 2}; declare shared timeout/active_hours/env_from/ingest/window/view defaults under groups:).",
        default=4,
    ),
    "groups": _desc(
        {**_obj(extra={"$ref": "#/$defs/Group"}, names=models.NAME, opt=True), "maxProperties": 64},
        "Reusable loop profiles inherited by loops declaring group: <name> (per-loop values override).",
    ),
    "watch": _obj(
        {
            "wake_settle": _desc(
                _OVERLAP,
                "Seconds to pause after laptop suspend/wake before retrying network loops (0s..10m).",
                default="15s",
            ),
            "network_probe": _desc(
                {"$ref": "#/$defs/Argv"},
                "Optional connectivity probe command run on wake or while offline (exit 0 means online).",
            ),
        },
        min_props=1,
        opt=True,
        desc="Optional bf watch wake and connectivity-probe configuration.",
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
        "Literal argv without a shell (supports {{brain}}, {{loop}}, {{state}}, {{start}}, {{end}}).",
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
            "cooldown": _desc(
                _DUR_STR,
                "Minimum wait after a successful event run before another event run starts (1s..7d, e.g. '30m', '1h').",
            ),
            "active_hours": _desc(
                _ACTIVE_HOURS_STR,
                "Local wall-clock window in brain timezone ('HH:MM-HH:MM', e.g. '07:00-21:00'); events outside the window defer until it opens.",
            ),
        },
        req=("event",),
        title="EventTrigger",
        desc="Event subscription trigger with optional trailing-edge debounce and active-hours window.",
    ),
    "Group": _obj(
        {
            "description": _desc(_str(512), "Short description of this loop profile."),
            "pool": _desc(_NAME_REF, "Default concurrency pool name declared under concurrency:."),
            "timeout": _desc(_DUR_STR, "Default cycle timeout (1s..24h, e.g. 5m, 15m)."),
            "gate": _desc({"$ref": "#/$defs/Argv"}, "Default pre-run filter command inherited by cycle loops."),
            "gate_timeout": _desc(_DUR_STR, "Default pre-run gate timeout (1s..1h, e.g. 60s)."),
            "network": _desc(_BOOL, "Default network flag inherited by cycle loops."),
            "home": _desc(_enum("inherit", "isolated"), "Default HOME/XDG isolation profile inherited by loops."),
            "active_hours": _desc(
                _ACTIVE_HOURS_STR,
                "Default local wall-clock window ('HH:MM-HH:MM') inherited by triggers of cycle loops in this group.",
            ),
            "ingest": _desc(
                _INGEST_VAL,
                "Default record ingestion setting inherited by cycle loops in this group (override with ingest: false).",
            ),
            "window": {"$ref": "#/$defs/Window"},
            "view": _desc(_NAME_REF, "Default read-only view declared under views: (enforced via BF_VIEW)."),
            "env": _desc(_ENV_MAP, "Default environment variables merged under loop env:."),
            "env_from": _desc(_ENV_FROM, "Default host or .env variable names unioned with loop env_from:."),
        },
        min_props=1,
        title="Group",
        desc="Reusable loop defaults inherited by loops declaring group: <name>.",
    ),
    "Ingest": _obj(
        {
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
        desc="Explicit record ingestion settings for memories/<loop>.jsonl.",
    ),
    "Loop": {**_obj(_LOOP_PROPS, title="Loop", desc="One loop entry."), "allOf": _LOOP_RULES},
    "ScheduleTrigger": {
        **_obj(
            {
                "every": _desc(_DUR_STR, "Interval schedule duration (e.g. 1h, 1d)."),
                "cron": _desc(_CRON_STR, "5-field POSIX cron expression or @macro."),
                "name": _desc(
                    _NAME_REF, "Optional trigger identifier exposed via BF_SCHEDULE when this schedule fires."
                ),
                "backfill": _desc(_DUR_STR, "Per-trigger initial BF_START window override."),
                "overlap": _desc(_OVERLAP, "Per-trigger BF_START rewind override."),
                "max_delay": _desc(
                    _DUR_STR,
                    "Cron misfire skip threshold (1s..7d, e.g. '3h'); skip a missed cron fire older than max_delay.",
                ),
                "active_hours": _desc(
                    _ACTIVE_HOURS_STR,
                    "Local wall-clock window in brain timezone ('HH:MM-HH:MM', e.g. '07:00-21:00'); hold schedule outside this window.",
                ),
            },
            title="ScheduleTrigger",
            desc="Interval or cron trigger with optional window overrides, cron misfire max_delay, and active_hours.",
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
    "View": {
        **_obj(
            {
                "description": _desc(_str(512), "Short description of this read-only view."),
                "notes": _desc(
                    _arr(_str(512, min_len=1, pat=_VIEW_NOTE_PAT), max_items=256, unique=True),
                    "Allowed note folders, path prefixes, or exact note paths under concepts/, projects/, or actions/.",
                ),
                "sources": _desc(
                    _arr(_SRC_REF, max_items=128, unique=True),
                    "Allowed memory source names (always searchable inside this view even if marked search: exclude globally).",
                ),
                "exclude_attrs": _desc(
                    _obj(
                        extra={
                            "anyOf": [
                                _str(128, min_len=1),
                                _arr(_str(128, min_len=1), min_items=1, max_items=64, unique=True),
                            ]
                        },
                        names=r"^[A-Za-z_][A-Za-z0-9_.-]{0,63}$",
                        min_props=1,
                    ),
                    "Attribute key/value rules stripped from notes ({: key=val}) and memories (attributes.<key>) during bf view export.",
                ),
                "allow_intents": _desc(
                    _arr(_EVENT_KIND_STR, max_items=64, unique=True),
                    "Intent event kinds this read-only view may submit via bf intent propose.",
                ),
            },
            title="View",
            desc="Declarative read-only allowlist view enforced by --view NAME or BF_VIEW.",
        ),
        "anyOf": [{"required": ["notes"]}, {"required": ["sources"]}],
    },
    "Window": _obj(_WIN_PROPS, min_props=1, title="Window", desc="Time window for BF_START/BF_END."),
}
BF_SCHEMA = _doc(
    "bf",
    "Config",
    "Brain Framework configuration and loop orchestration (bf.yaml).",
    {**_obj(_BRAIN_PROPS, req=("version", "name")), "$defs": _BRAIN_DEFS},
)

_STALE_ANY = [_DUR_STR, _ISO_DT_STR]
_RECORD_PROPS: dict[str, Any] = {
    "id": _desc(_str(4096, min_len=1), "Stable source-local record identifier (required for memory)."),
    "title": _desc(_str(4096, min_len=1), "Human-readable title."),
    "entity": _desc(_str(4096, min_len=1), "Canonical entity URI or source:id alias."),
    "type": _desc(_str(128, min_len=1), "Domain subtype (e.g. guide, project, issue, usage)."),
    "status": _desc(_str(128, min_len=1), "Lifecycle status (e.g. draft, stable, active, open, done)."),
    "superseded_by": _desc(
        _str(4096, min_len=1), "Replacement note path (relative, /root, or sibling) when status is deprecated."
    ),
    "resource": _desc(_str(8192, min_len=1), "Target external URL, bundle/relative file path, or source:id reference."),
    "license": _desc(_str(256, min_len=1), "SPDX or bundle license identifier (e.g. CC-BY-4.0, MIT)."),
    "sources": _desc(
        _arr({"$ref": "#/$defs/ProvenanceSource"}, max_items=500),
        "OKF provenance sources mapping claims to origins.",
    ),
    "generated": _desc({"$ref": "#/$defs/Attribution"}, "OKF generation attribution (actor and ISO timestamp)."),
    "verified": _desc(_arr({"$ref": "#/$defs/Attribution"}, max_items=200), "OKF verification ledger entries."),
    "description": _desc(_str(16384), "Short description of the note or record."),
    "ref": _desc(_str(4200, min_len=1), "Universal brain-local reference (note path or source:id)."),
    "source": _desc(_NAME_REF, "Owning source name (note dir or memories/<source>.jsonl)."),
    "kind": _desc(_enum("note", "memory"), "Top-level record kind (note or memory)."),
    "text": _desc(_str(4 << 20), "Plain or Markdown body text."),
    "url": _desc(_str(8192, min_len=1, pat=_URL_PAT), "Canonical external URL (https, http, mailto, or urn)."),
    "created": _desc(_ISO_DT_STR, "Creation or event ISO date/timestamp."),
    "updated": _desc(_ISO_DT_STR, "Last-updated ISO date/timestamp."),
    "ingested_at": _desc(_ISO_DT_STR, "UTC ingestion timestamp."),
    "stale_after": _desc({"anyOf": _STALE_ANY}, "Review freshness threshold (explicit duration like 90d or ISO date)."),
    "review_aliases": _desc(
        _BOOL, "Set true to opt into incoming alias matching in bf review (default: false).", default=False
    ),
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
    "Attribution": _obj(
        {"by": _str(512, min_len=1), "at": _ISO_DT_STR},
        req=("by", "at"),
        extra=True,
        title="Attribution",
    ),
    "ProvenanceSource": _obj(
        {
            "id": _str(256, min_len=1),
            "resource": _str(8192, min_len=1),
            "title": _str(4096),
            "author": _str(512),
            "last_modified": _ISO_DT_STR,
        },
        min_props=1,
        extra=True,
        title="ProvenanceSource",
    ),
    "Link": _obj(
        {
            "to": _desc(_str(8192, min_len=1), "Universal ref: note path, source:id, <brain>/<note>, or URL."),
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

_SCHEMAS: dict[Kind, dict[str, Any]] = {"bf": BF_SCHEMA, "record": RECORD_SCHEMA}
_STARTER_STATUSES: dict[str, tuple[str, ...]] = {
    "concepts": ("draft", "stable", "deprecated"),
    "projects": ("active", "paused", "done", "archived"),
    "actions": ("open", "done", "cancelled"),
}
_REGEX_LIMIT_BYTES = 1 << 20
_ERR_PREVIEW_CHARS = 160
_LIMIT_RULES = frozenset(
    {
        "minLength",
        "maxLength",
        "minimum",
        "maximum",
        "minItems",
        "maxItems",
        "minProperties",
        "maxProperties",
    }
)
_SIMPLE_RULE_MESSAGES = {
    "falseSchema": "property is forbidden",
    "uniqueItems": "items must be unique",
    "propertyNames": "invalid or reserved property name",
}
_PREVIEW_RULES: dict[str, tuple[str, str, bool, int]] = {
    "required": ("missing required", "property", True, 64),
    "enum": ("must be one of", "options", True, _ERR_PREVIEW_CHARS),
    "const": ("must equal", "expected_value", True, _ERR_PREVIEW_CHARS),
    "pattern": ("does not match pattern", "pattern", False, _ERR_PREVIEW_CHARS),
}
_CORE_FIELD_CHECKS: tuple[tuple[str, Callable[[str, str], object]], ...] = (
    ("url", refs.validate_url),
    ("created", models.normalize_iso_date_or_time),
    ("updated", models.normalize_iso_date_or_time),
    ("ingested_at", models.normalize_iso_date_or_time),
    ("stale_after", models.validate_stale_after),
)


def starter_note_schema(folder: str) -> dict[str, Any]:
    """Return an optional idiomatic Draft 2020-12 note schema for `schemas/<folder>.json`."""
    label, statuses = folder.replace("-", " ").title(), _STARTER_STATUSES.get(folder, ("draft", "stable", "deprecated"))
    props = {"type": _str(128, min_len=1), "status": _enum(*statuses), "description": _str(16384)}
    req = ("type", "status", "created") if folder == "actions" else ("type", "status")
    return {
        "$schema": _DRAFT,
        **_obj(
            props,
            req=req,
            extra=True,
            title=f"{label}Note",
            desc=f"Optional domain schema for authored Markdown notes in {folder}/.",
        ),
    }


def document(kind: Kind) -> dict[str, Any]:
    """Return a deep copy of the canonical JSON Schema for `kind`."""
    return copy.deepcopy(_SCHEMAS[kind])


def get_schema(name: str) -> dict[str, Any]:
    """Return a deep copy of a built-in schema by CLI name (`bf`, `record`)."""
    key = name.strip().lower().removesuffix(".json").removesuffix(".schema")
    if key not in _SCHEMAS:
        raise InputError(f"unknown schema {name!r}; choose bf or record")
    return document(key)


def export_schemas() -> dict[str, dict[str, Any]]:
    """Return all built-in schemas keyed by CLI name (`bf`, `record`)."""
    return {k: document(k) for k in ("bf", "record")}


@cache
def _meta_validator() -> Validator:
    return compile_schema({"$ref": _DRAFT}, "meta", validate_meta=False)


@cache
def _record_validator() -> Validator:
    return compile_schema(RECORD_SCHEMA, "record.schema.json", validate_meta=False)


def _safe_preview(text: str, *, limit: int = _ERR_PREVIEW_CHARS) -> str:
    clean = models.redact_secrets(models.printable(text))
    return f"{clean[:limit]}..." if len(clean) > limit else clean


def _cap_errors(msgs: list[str], label: str) -> list[str]:
    deduped = list(dict.fromkeys(msgs))
    return [*deduped[:5], f"{label}: and {len(deduped) - 5} more schema errors"] if len(deduped) > 5 else deduped


def _check_str_list_date(items: object, key: str, field_name: str, label: str, out: list[str]) -> None:
    if not isinstance(items, list):
        return
    for idx, item in enumerate(items):
        if isinstance(item, dict) and isinstance(val := item.get(field_name), str) and val:
            try:
                models.normalize_iso_date_or_time(val, f"{label}: {key}[{idx}].{field_name}")
            except Error as err:
                out.append(str(err))


def _reject_legacy_record_uris(obj: dict[str, Any], label: str, out: list[str]) -> None:
    pairs = [(f"{label}: entity", obj.get("entity"))]
    if isinstance(aliases := obj.get("aliases"), list):
        pairs.extend((f"{label}: aliases", al) for al in aliases)
    for field_label, val in pairs:
        if isinstance(val, str):
            try:
                refs.reject_bf_uri(val, field_label)
            except Error as err:
                out.append(str(err))


def _validate_record_extras(obj: dict[str, Any], label: str, out: list[str]) -> None:
    _reject_legacy_record_uris(obj, label, out)
    if isinstance(gen := obj.get("generated"), dict) and isinstance(gen_at := gen.get("at"), str) and gen_at:
        try:
            models.normalize_iso_date_or_time(gen_at, f"{label}: generated.at")
        except Error as err:
            out.append(str(err))
    _check_str_list_date(obj.get("verified"), "verified", "at", label, out)
    _check_str_list_date(obj.get("sources"), "sources", "last_modified", label, out)


def validate_core_record(obj: object, label: str) -> list[str]:
    """Validate `obj` against `RECORD_SCHEMA` via offline `jsonschema-rs` plus strict calendar-date and URL checks."""
    out = _collect_errors(_record_validator(), obj, label)
    if isinstance(obj, dict):
        for key, check in _CORE_FIELD_CHECKS:
            if isinstance(val := obj.get(key), str) and val and not any(e.startswith(f"{label}: {key}:") for e in out):
                try:
                    check(val, f"{label}: {key}")
                except Error as err:
                    out.append(str(err))
        _validate_record_extras(obj, label, out)
    return _cap_errors(out, label)


def compile_schema(raw: object, label: str, *, validate_meta: bool = True) -> Validator:
    """Validate that `raw` is a legal Draft 2020-12 JSON Schema object and return its offline linear-regex validator."""
    from jsonschema_rs import Draft202012Validator, ReferencingError, RegexOptions
    from jsonschema_rs import ValidationError as RsValidationError

    if not isinstance(raw, dict):
        raise Error(f"{label}: JSON Schema must be a JSON object")
    try:
        if validate_meta:
            _meta_validator().validate(raw)
        return Draft202012Validator(
            raw,
            offline=True,
            mask="[REDACTED]",
            pattern_options=RegexOptions(size_limit=_REGEX_LIMIT_BYTES, dfa_size_limit=_REGEX_LIMIT_BYTES),
        )
    except ReferencingError as error:
        raise Error(f"{label}: schema contains an unresolvable external $ref") from error
    except RsValidationError as error:
        rule = error.kind.name or "schema"
        info = error.kind.as_dict()
        if rule == "$ref":
            detail = str(info.get("error") or "")
            if "Retrieval is disabled" in detail or "not present in a registry" in detail:
                raise Error(f"{label}: schema contains an unresolvable external $ref") from error
        if rule == "format" and info.get("format") == "regex":
            raise Error(f"{label}: invalid JSON Schema (invalid regular expression)") from error
        loc = _safe_preview(".".join(str(part) for part in error.instance_path))
        raise Error(f"{label}: invalid JSON Schema{f' at {loc}' if loc else ''} ({rule})") from error


def _compile_raw_validator(raw: bytes, path: str) -> Validator:
    return compile_schema(decode(raw, path), path)


_compile_raw_validator_cached = lru_cache(maxsize=64)(_compile_raw_validator)


def load_validator(store: Store, path: str) -> Validator | None:
    """Load and compile optional `path` from `store`, returning `None` when absent."""
    try:
        raw = store.read(path, models.MAX_SCHEMA)
    except FileNotFoundError:
        return None
    return _compile_raw_validator_cached(raw, path) if len(raw) <= 65536 else _compile_raw_validator(raw, path)


def _err_key(error: ValidationError) -> tuple[Any, ...]:
    rule = error.kind.name
    return (-len(error.instance_path), rule == "anyOf", [str(p) for p in error.instance_path], rule)


def _select_any_of_suberror(error: ValidationError, info: dict[str, Any]) -> ValidationError | None:
    nested = [sub for branch in info.get("context", ()) for sub in branch]
    skip = {"type", "enum", "const"}
    if isinstance(error.instance, (dict, list)) and (
        sub := [e for e in nested if e.instance_path != error.instance_path or e.kind.name not in skip]
    ):
        return min(sub, key=_err_key)
    if type(error.instance) is int and (sub := [e for e in nested if e.kind.name in {"minimum", "maximum"}]):
        return min(sub, key=_err_key)
    return None


def _describe_additional_props(info: dict[str, Any]) -> str:
    keys = sorted(str(k) for k in info["unexpected"])
    shown = ", ".join(repr(_safe_preview(k, limit=64)) for k in keys[:5])
    extra_k = f" (+{len(keys) - 5} more)" if len(keys) > 5 else ""
    return f"unknown property {shown}{extra_k}"


def _describe_rule(rule: str, info: dict[str, Any]) -> str:
    if rule in _SIMPLE_RULE_MESSAGES:
        return _SIMPLE_RULE_MESSAGES[rule]
    if rule in _LIMIT_RULES:
        return f"violates {rule} {info['limit']}"
    if spec := _PREVIEW_RULES.get(rule):
        prefix, key, use_repr, lim = spec
        raw = repr(info[key]) if use_repr else str(info[key])
        return f"{prefix} {_safe_preview(raw, limit=lim)}"
    if rule == "additionalProperties":
        return _describe_additional_props(info)
    if rule == "type":
        types = info["types"]
        return f"expected type {types[0] if len(types) == 1 else types}"
    if rule == "not":
        sch = info.get("schema")
        return "value is reserved" if isinstance(sch, dict) and "enum" in sch else "conflicting properties"
    return f"failed schema rule {rule}"


def _describe_error(error: ValidationError) -> str:
    rule = error.kind.name
    info = error.kind.as_dict()
    if rule == "anyOf" and (sub := _select_any_of_suberror(error, info)) is not None:
        return _describe_error(sub)
    loc = _safe_preview(".".join(str(part) for part in error.instance_path))
    prefix = f"{loc}: " if loc else ""
    return f"{prefix}{_describe_rule(rule, info)}"


def _collect_errors(validator: Validator, instance: object, label: str) -> list[str]:
    """Validate `instance` in a single pass and return uncapped sanitized diagnostic strings."""
    try:
        raw_errs = list(validator.iter_errors(instance))
    except MemoryError:
        raise
    except Exception as err:
        name = type(err).__name__
        if "Referencing" in name:
            return [f"{label}: schema contains an unresolvable external $ref"]
        raise Error(f"{label}: schema validation failed ({name})") from err
    if not raw_errs:
        return []
    errs = sorted(raw_errs, key=lambda e: ([str(p) for p in e.instance_path], e.kind.name))
    return [f"{label}: {_describe_error(err)}" for err in errs]


def validate_instance(validator: Validator, instance: object, label: str) -> list[str]:
    """Validate `instance` and return up to 5 sanitized diagnostic strings, failing closed on runtime schema errors."""
    return _cap_errors(_collect_errors(validator, instance, label), label)
