"""bf.yaml v20 validation, `.env` loading, loop resolution, script confinement, and brain discovery."""

from __future__ import annotations

import fnmatch
import os
import stat
import threading
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING

from bf import models
from bf.config_env import (
    LOOP_DIRS,
    is_blocked_env_key,
    load_dotenv,
    normalize_brain_script,
    parse_env_map,
    validate_loop_scripts,
)
from bf.config_loops import (
    EventMatch,
    LoopSpec,
    check_ident,
    parse_concurrency,
    parse_loop,
    resolve_loop,
)
from bf.config_loops import (
    check_tz as _check_tz,
)
from bf.cron import ScheduleSpec as ScheduleSpec
from bf.models import DEFAULT_NOTES, RESERVED_SOURCES, Error, InputError
from bf.schemas import BF_SCHEMA, compile_schema, validate_instance
from bf.storage import Store, expand
from bf.yaml_io import yaml_object

if TYPE_CHECKING:
    from bf.schemas import Validator

__all__ = [
    "LOOP_DIRS",
    "Config",
    "EventMatch",
    "LoopSpec",
    "SourceSpec",
    "expand_loop_selectors",
    "inside_brain",
    "is_blocked_env_key",
    "load",
    "load_dotenv",
    "normalize_brain_script",
    "resolve_brain",
    "resolve_loop",
    "select",
    "validate_loop_scripts",
]


@dataclass(frozen=True)
class SourceSpec:
    name: str
    description: str = ""
    schema_name: str = ""
    search_exclude: bool = False


@dataclass(frozen=True)
class Config:
    name: str
    description: str = ""
    notes: tuple[str, ...] = DEFAULT_NOTES
    brains: dict[str, str] = field(default_factory=dict)
    search_exclude: tuple[str, ...] = ()
    timezone: str = "UTC"
    concurrency: int = 4
    env: dict[str, str] = field(default_factory=dict)
    loops: dict[str, LoopSpec] = field(default_factory=dict)
    pools: dict[str, int] = field(default_factory=dict)
    top_search_exclude: tuple[str, ...] = ()
    sources: dict[str, SourceSpec] = field(default_factory=dict)

    @property
    def reserved_sources(self) -> frozenset[str]:
        return RESERVED_SOURCES | frozenset(self.notes)

    @property
    def source_schemas(self) -> dict[str, str]:
        """Effective schema stem per declared memory source (merging `sources:` and ingesting `loops:`)."""
        mapping = {name: (spec.schema_name or name) for name, spec in self.sources.items()}
        for lp in self.loops.values():
            if lp.ingest:
                mapping[lp.ingest] = lp.schema_name or lp.ingest
        return mapping

    @property
    def explicit_source_schemas(self) -> dict[str, str]:
        """Explicitly requested `schema:` stems per source (from `sources:` and ingesting `loops:`)."""
        mapping = {name: spec.schema_name for name, spec in self.sources.items() if spec.schema_name}
        for lp in self.loops.values():
            if lp.ingest and lp.schema_name:
                mapping[lp.ingest] = lp.schema_name
        return mapping

    def effective_pools(self) -> dict[str, int]:
        """Return named concurrency pool limits (defaulting to `{'default': concurrency}`)."""
        if not self.pools:
            return {"default": self.concurrency}
        return {"default": self.concurrency, **self.pools}

    def total_concurrency(self) -> int:
        """Return bounded total worker count across all declared pools (`1..64`)."""
        return min(64, max(1, sum(self.effective_pools().values())))


_LOADED: dict[str, Config] = {}
_LOADED_LOCK = threading.Lock()


@cache
def _bf_validator() -> Validator:
    return compile_schema(BF_SCHEMA, "bf.schema.json")


def _parse_notes_list(raw_notes: object) -> tuple[str, ...]:
    if not isinstance(raw_notes, list):
        return DEFAULT_NOTES
    notes = tuple(
        check_ident(str(folder), models.NAME_RE, "bf.yaml notes", "invalid note folder name") for folder in raw_notes
    )
    for folder in notes:
        if folder in RESERVED_SOURCES:
            raise Error(f"bf.yaml notes: folder {folder!r} is reserved")
    return notes


def _parse_search_exclude(raw_search: object, reserved: frozenset[str]) -> tuple[str, ...]:
    if not isinstance(raw_search, dict) or not isinstance(raw_excl := raw_search.get("exclude"), list):
        return ()
    excl_list: list[str] = []
    for item in raw_excl:
        src = check_ident(str(item), models.NAME_RE, "bf.yaml search.exclude", "invalid source name")
        if src in reserved:
            raise Error(f"bf.yaml search.exclude: source {src!r} is reserved")
        excl_list.append(src)
    return tuple(dict.fromkeys(excl_list))


def _parse_sources(raw_sources: object, reserved: frozenset[str]) -> dict[str, SourceSpec]:
    if not isinstance(raw_sources, dict):
        return {}
    out: dict[str, SourceSpec] = {}
    for raw_name, raw_val in raw_sources.items():
        name = check_ident(str(raw_name), models.NAME_RE, "bf.yaml sources", "invalid source name")
        if name in reserved:
            raise Error(f"bf.yaml sources: source {name!r} is reserved")
        spec = raw_val if isinstance(raw_val, dict) else {}
        desc = models.clean_text(str(spec.get("description") or ""), f"bf.yaml sources.{name}.description")
        schema_name = ""
        if raw_schema := spec.get("schema"):
            schema_name = check_ident(
                str(raw_schema), models.NAME_RE, f"bf.yaml sources.{name}.schema", "invalid schema name"
            )
            if schema_name in reserved:
                raise Error(f"bf.yaml sources.{name}.schema: schema {schema_name!r} is reserved")
        out[name] = SourceSpec(
            name=name,
            description=desc,
            schema_name=schema_name,
            search_exclude=(spec.get("search") == "exclude"),
        )
    return out


def _check_loop_cross_refs(
    loops: dict[str, LoopSpec],
    sources: dict[str, SourceSpec],
    valid_pools: dict[str, int],
) -> None:
    by_source: dict[str, tuple[str, str]] = {
        name: (f"sources.{name}", spec.schema_name or name) for name, spec in sources.items()
    }
    for lp_name, lp in loops.items():
        if lp.mode != "daemon" and lp.pool not in valid_pools:
            raise Error(
                f"bf.yaml loops.{lp_name}.pool: unknown concurrency pool {lp.pool!r}; declare it under concurrency:"
            )
        if lp.ingest:
            eff_schema = lp.schema_name or lp.ingest
            if (prev := by_source.get(lp.ingest)) is not None and prev[1] != eff_schema:
                raise Error(
                    f"bf.yaml loops.{lp_name}: ingest.schema {eff_schema!r} conflicts with {prev[0]} ({prev[1]!r}) for source {lp.ingest!r}"
                )
            by_source[lp.ingest] = (f"loops.{lp_name}", eff_schema)


def _parse_config(raw: dict[str, object]) -> Config:
    if problems := validate_instance(_bf_validator(), raw, "bf.yaml"):
        raise Error("; ".join(problems))
    brain_name = check_ident(str(raw["name"]), models.NAME_RE, "bf.yaml name", "invalid brain name")
    description = models.clean_text(str(raw.get("description") or ""), "bf.yaml description")
    notes = _parse_notes_list(raw.get("notes"))
    raw_brains = rb if isinstance(rb := raw.get("brains"), dict) else {}
    brains = {
        check_ident(str(alias), models.NAME_RE, "bf.yaml brains", "invalid brain alias"): models.clean(
            str(target), f"bf.yaml brains.{alias}"
        )
        for alias, target in raw_brains.items()
    }
    reserved = RESERVED_SOURCES | frozenset(notes)
    top_search_exclude = _parse_search_exclude(raw.get("search"), reserved)
    sources = _parse_sources(raw.get("sources"), reserved)
    tz = _check_tz(str(raw.get("timezone") or "UTC"), "bf.yaml timezone")
    concurrency, pools = parse_concurrency(raw.get("concurrency"))
    base_env = parse_env_map(raw.get("env"), "bf.yaml env")
    raw_loops = rl if isinstance(rl := raw.get("loops"), dict) else {}
    loops = {
        str(k): parse_loop(str(k), v if isinstance(v, dict) else {}, reserved=reserved) for k, v in raw_loops.items()
    }
    _check_loop_cross_refs(loops, sources, pools or {"default": concurrency})
    source_excludes = [src.name for src in sources.values() if src.search_exclude]
    loop_excludes = [lp.ingest for lp in loops.values() if lp.ingest and lp.search_exclude]
    search_exclude = tuple(dict.fromkeys((*top_search_exclude, *source_excludes, *loop_excludes)))
    return Config(
        brain_name,
        description,
        notes,
        brains,
        search_exclude,
        tz,
        concurrency,
        base_env,
        loops,
        pools,
        top_search_exclude,
        sources,
    )


def load(store: Store) -> Config:
    """Read and validate `bf.yaml` in `store`."""
    try:
        data = store.read("bf.yaml", 1 << 20)
    except FileNotFoundError:
        raise Error("bf.yaml is missing; pass --brain PATH, set BF_BRAIN, or run bf init") from None
    key = models.digest(data)
    with _LOADED_LOCK:
        cached = _LOADED.get(key)
    if cached is not None:
        return cached
    raw = yaml_object(data, "bf.yaml")
    models.check_version(raw, "bf.yaml")
    cfg = _parse_config(raw)
    with _LOADED_LOCK:
        if len(_LOADED) >= 64:
            _LOADED.pop(next(iter(_LOADED)))
        _LOADED[key] = cfg
    return cfg


def inside_brain() -> Store | None:
    """Return the nearest enclosing user-owned brain directory, skipping foreign/non-regular `bf.yaml` files."""
    here, owner = Path.cwd(), os.geteuid()
    for candidate in (here, *here.parents):
        try:
            info = (candidate / "bf.yaml").lstat()
            dir_info = candidate.stat()
        except (FileNotFoundError, NotADirectoryError, PermissionError, OSError):
            continue
        if stat.S_ISREG(info.st_mode) and info.st_uid == owner and dir_info.st_uid == owner:
            return Store(candidate)
    return None


def _open_brain(chosen: str) -> Store:
    store = Store(expand(Path(chosen)))
    try:
        info = store.stat("bf.yaml").st_mode
    except FileNotFoundError:
        raise Error(f"{chosen} has no bf.yaml; pass the brain's root directory or run bf init") from None
    if not stat.S_ISREG(info):
        raise Error(f"{chosen}/bf.yaml must be a regular file")
    return store


def _owned_brain(path: Path, owner: int) -> bool:
    ds, ys = path.stat(), (path / "bf.yaml").lstat()
    return stat.S_ISDIR(ds.st_mode) and ds.st_uid == owner and stat.S_ISREG(ys.st_mode) and ys.st_uid == owner


def select(value: str = "") -> Store:
    """Resolve `--brain PATH` > `BF_BRAIN` > enclosing `bf.yaml` > `~/brain`."""
    if chosen := value.strip():
        return _open_brain(chosen)
    if chosen := os.environ.get("BF_BRAIN", "").strip():
        return _open_brain(chosen)
    if nearest := inside_brain():
        return nearest
    with suppress(RuntimeError, OSError):
        default_dir = Path.home() / "brain"
        if _owned_brain(default_dir, os.geteuid()):
            return Store(default_dir)
    raise Error("no brain selected; pass --brain PATH, set BF_BRAIN, run inside a brain, or run bf init ~/brain")


def resolve_brain(current: Store, cfg: Config, host: str) -> Store:
    """Resolve a `bf://<host>/...` brain target strictly from self or `bf.yaml` `brains:`."""
    if host in {"", cfg.name}:
        return current
    if host not in cfg.brains:
        raise InputError(f"brain {host!r} is not declared in bf.yaml brains:")
    raw_t = expand(Path(cfg.brains[host]))
    cand = raw_t if raw_t.is_absolute() else (current.root / raw_t)
    with suppress(OSError, ValueError):
        res = cand.resolve(strict=True)
        if _owned_brain(res, os.geteuid()):
            target = Store(res)
            load(target)
            return target
    raise Error(f"unknown or inaccessible brain {host!r}; check brains.{host} in bf.yaml")


_GLOB_CHARS = frozenset("*?[")


def expand_loop_selectors(
    cfg: Config, selectors: Sequence[str], *, allow_daemons: bool = False, allow_disabled: bool = False
) -> list[str]:
    resolved: list[str] = []
    for token in selectors:
        if any(ch in _GLOB_CHARS for ch in token):
            matches = [
                n
                for n, lp in cfg.loops.items()
                if (allow_disabled or lp.enabled)
                and (allow_daemons or lp.mode != "daemon")
                and fnmatch.fnmatchcase(n, token)
            ]
            if not matches:
                raise InputError(f"pattern {token!r} matched no matching loops in bf.yaml")
            resolved.extend(matches)
        else:
            if token not in cfg.loops:
                raise InputError(f"unknown loop {token!r} in bf.yaml")
            if not allow_daemons and cfg.loops[token].mode == "daemon":
                raise InputError(f"loop {token!r} is a daemon; run it with bf watch")
            if not allow_disabled and not cfg.loops[token].enabled:
                raise InputError(f"loop {token!r} is disabled in bf.yaml")
            resolved.append(token)
    return list(dict.fromkeys(resolved))
