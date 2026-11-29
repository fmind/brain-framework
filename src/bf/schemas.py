"""Draft 2020-12 JSON Schemas for bf.yaml and unified JSONL records, backed by offline `jsonschema-rs`."""

from __future__ import annotations

import copy
import threading
from functools import cache
from typing import TYPE_CHECKING, Any

from bf import models, refs
from bf.models import Error, InputError, decode, digest
from bf.schema_defs import (
    BF_SCHEMA as BF_SCHEMA,
)
from bf.schema_defs import (
    DRAFT as _DRAFT,
)
from bf.schema_defs import (
    ISO_DT_RE as _ISO_DT_RE,
)
from bf.schema_defs import (
    RECORD_SCHEMA as RECORD_SCHEMA,
)
from bf.schema_defs import (
    SCHEMAS as _SCHEMAS,
)
from bf.schema_defs import (
    Kind as Kind,
)
from bf.schema_defs import (
    starter_note_schema as starter_note_schema,
)
from bf.storage import Store

if TYPE_CHECKING:
    from jsonschema_rs import Draft202012Validator as Validator
    from jsonschema_rs import ValidationError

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
    from jsonschema_rs import Draft202012Validator, RegexOptions

    return Draft202012Validator(
        {"$ref": _DRAFT},
        offline=True,
        mask="[REDACTED]",
        pattern_options=RegexOptions(size_limit=_REGEX_LIMIT_BYTES, dfa_size_limit=_REGEX_LIMIT_BYTES),
    )


@cache
def _record_validator() -> Validator:
    return compile_schema(RECORD_SCHEMA, "record.schema.json")


def _safe_preview(text: str, *, limit: int = _ERR_PREVIEW_CHARS) -> str:
    clean = models.redact_secrets(models.printable(text))
    return f"{clean[:limit]}..." if len(clean) > limit else clean


def _cap_errors(msgs: list[str], label: str) -> list[str]:
    deduped = list(dict.fromkeys(msgs))
    return [*deduped[:5], f"{label}: and {len(deduped) - 5} more schema errors"] if len(deduped) > 5 else deduped


def validate_core_record(obj: object, label: str) -> list[str]:
    """Validate `obj` against `RECORD_SCHEMA` via offline `jsonschema-rs` plus strict calendar-date and URL checks."""
    out = _collect_errors(_record_validator(), obj, label)
    if not isinstance(obj, dict):
        return _cap_errors(out, label)
    if isinstance(uv := obj.get("url"), str) and uv and len(uv) <= 8192 and not any(": url:" in e for e in out):
        try:
            refs.validate_url(uv, f"{label}: url")
        except Error as err:
            out.append(str(err))
    for dt_key in ("created", "updated", "ingested_at"):
        if isinstance(dv := obj.get(dt_key), str) and _ISO_DT_RE.fullmatch(dv):
            try:
                models.normalize_iso_date_or_time(dv, f"{label}: {dt_key}")
            except Error as err:
                out.append(str(err))
    if isinstance(sa := obj.get("stale_after"), str) and (
        (len(sa) <= 32 and models.DURATION_RE.fullmatch(sa)) or _ISO_DT_RE.fullmatch(sa)
    ):
        try:
            models.validate_stale_after(sa, f"{label}: stale_after")
        except Error as err:
            out.append(str(err))
    return _cap_errors(out, label)


def compile_schema(raw: object, label: str) -> Validator:
    """Validate that `raw` is a legal Draft 2020-12 JSON Schema object and return its offline linear-regex validator."""
    from jsonschema_rs import Draft202012Validator, ReferencingError, RegexOptions
    from jsonschema_rs import ValidationError as RsValidationError

    if not isinstance(raw, dict):
        raise Error(f"{label}: JSON Schema must be a JSON object")
    try:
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


_VALIDATORS: dict[str, Validator] = {}
_VALIDATORS_LOCK = threading.Lock()


def load_validator(store: Store, path: str) -> Validator | None:
    """Load and compile optional `path` from `store`, returning `None` when absent."""
    try:
        raw = store.read(path, models.MAX_SCHEMA)
    except FileNotFoundError:
        return None
    key = digest(raw)
    with _VALIDATORS_LOCK:
        cached = _VALIDATORS.get(key)
    if cached is None:
        compiled = compile_schema(decode(raw, path), path)
        with _VALIDATORS_LOCK:
            if len(_VALIDATORS) >= 64:
                _VALIDATORS.pop(next(iter(_VALIDATORS)))
            _VALIDATORS[key] = cached = compiled
    return cached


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
    if rule == "required":
        return f"missing required {_safe_preview(repr(info['property']), limit=64)}"
    if rule == "additionalProperties":
        return _describe_additional_props(info)
    if rule == "type":
        types = info["types"]
        return f"expected type {types[0] if len(types) == 1 else types}"
    if rule == "enum":
        return f"must be one of {_safe_preview(repr(info['options']))}"
    if rule == "const":
        return f"must equal {_safe_preview(repr(info['expected_value']))}"
    if rule == "pattern":
        return f"does not match pattern {_safe_preview(str(info['pattern']))}"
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
