"""bf.yaml v23 validation, `.env` loading, loop resolution, script confinement, and brain discovery."""

from __future__ import annotations

import fnmatch
import hashlib
import os
import posixpath
import re
import shutil
import stat
import sys
import threading
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal
from zoneinfo import ZoneInfoNotFoundError

from bf import cron, models, refs
from bf.cron import ScheduleSpec
from bf.models import NOTE_DIRS, RESERVED_MEMORY_SOURCES, Error, InputError
from bf.schemas import BF_SCHEMA, compile_schema, validate_instance
from bf.storage import Store, expand, relative
from bf.yaml_io import yaml_object

if TYPE_CHECKING:
    from bf.schemas import Validator

LOOP_DIRS = ("sensors", "routines", "agents")
_BRAIN_SCRIPT_DIRS = (*LOOP_DIRS, "evals", "clients", "prompts")
_NON_PATH_PREFIXES = ("http://", "https://", "~")
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\Z")
_ALLOWED_ENV_EXCEPTIONS = frozenset({"PYTHONDONTWRITEBYTECODE"})
_BLOCKED_ENV_EXACT = frozenset(
    {
        "LC_ALL",
        "LANG",
        "LOCPATH",
        "BASH_ENV",
        "BASHOPTS",
        "CDPATH",
        "ENV",
        "EXECIGNORE",
        "FPATH",
        "GLOBIGNORE",
        "IFS",
        "SHELL",
        "SHELLOPTS",
        "PS4",
        "PROMPT_COMMAND",
        "ZDOTDIR",
        "PATH",
        "HOME",
        "TMPDIR",
        "VIRTUAL_ENV",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "SSLKEYLOGFILE",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        "CURL_HOME",
        "NODE_EXTRA_CA_CERTS",
        "NODE_TLS_REJECT_UNAUTHORIZED",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "FTP_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "HOSTALIASES",
        "NODE_OPTIONS",
        "NODE_PATH",
        "PERL5OPT",
        "PERL5LIB",
        "PERLLIB",
        "RUBYOPT",
        "RUBYLIB",
        "JAVA_TOOL_OPTIONS",
        "_JAVA_OPTIONS",
        "JDK_JAVA_OPTIONS",
        "CLASSPATH",
        "SSH_ASKPASS",
        "SUDO_ASKPASS",
        "GCONV_PATH",
        "GLIBC_TUNABLES",
        "AWS_CA_BUNDLE",
        "GRPC_DEFAULT_SSL_ROOTS_FILE_PATH",
    }
)
_BLOCKED_ENV_PREFIXES = ("BF_", "LD_", "DYLD_", "PYTHON", "GIT_", "XDG_", "NPM_CONFIG_", "OPENSSL_", "UV_", "PIP_")
_EMPTY_MAP: Mapping[str, Any] = MappingProxyType({})
_GLOB_CHARS = frozenset("*?[")


def is_blocked_env_key(key: str) -> bool:
    """Return True if `key` is reserved or can hijack dynamic linkers, TLS/proxies, interpreters, or shells."""
    if key in _ALLOWED_ENV_EXCEPTIONS:
        return False
    up = key.upper()
    return up in _BLOCKED_ENV_EXACT or up.startswith(_BLOCKED_ENV_PREFIXES)


def _check_env_key(key: str, label: str, key_err: str, *, allowlist: bool = False) -> str:
    if not _ENV_KEY_RE.fullmatch(key):
        raise Error(key_err)
    if is_blocked_env_key(key):
        verb = "allowlist" if allowlist else "override"
        raise Error(
            f"{label}: cannot {verb} reserved or protected {'variable' if allowlist else 'environment variable'} {key!r}"
        )
    return key


def _parse_env_map(raw: object, label: str) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    return {
        _check_env_key(str(k), f"{label}.{k}", f"{label}: invalid environment variable name {k!r}"): models.clean_env(
            str(v), f"{label}.{k}"
        )
        for k, v in raw.items()
    }


def _parse_env_from(raw: object, label: str) -> tuple[str, ...]:
    if not isinstance(raw, list):
        return ()
    return tuple(
        dict.fromkeys(
            _check_env_key(str(item), label, f"{label}: invalid environment variable name {item!r}", allowlist=True)
            for item in raw
        )
    )


def load_dotenv(store: Store) -> dict[str, str]:
    """Load optional gitignored `0600` `.env` from brain root without shell or variable interpolation."""
    try:
        raw = store.read(".env", 65536, private=True).decode("utf-8")
    except FileNotFoundError:
        return {}
    except UnicodeDecodeError:
        raise Error(".env: file is not valid UTF-8") from None
    out: dict[str, str] = {}
    for idx, raw_line in enumerate(raw.replace("\r\n", "\n").replace("\r", "\n").split("\n"), 1):
        if not (line := re.sub(r"^export[ \t]+", "", raw_line.strip())) or line.startswith("#"):
            continue
        key, sep, rhs = (part.strip() for part in line.partition("="))
        if not sep:
            raise Error(f".env:{idx}: invalid environment assignment")
        _check_env_key(key, f".env:{idx} ({key})", f".env:{idx}: invalid environment assignment")
        if rhs.startswith(("'", '"')):
            pat = r"'([^']*)'(?:[ \t]+#.*)?" if rhs[0] == "'" else r'"((?:[^"\\]|\\.)*)"(?:[ \t]+#.*)?'
            if not (match := re.fullmatch(pat, rhs)):
                raise Error(f".env:{idx}: unclosed quote in {key}")
            val = match[1] if rhs[0] == "'" else re.sub(r'\\(["\\])', r"\1", match[1])
        else:
            val = re.split(r"[ \t]+#", rhs, maxsplit=1)[0].strip()
        out[key] = models.clean_env(val, f".env:{idx} ({key})")
    return out


def _match_absolute_brain_target(cur: str, root_str: str) -> str | None:
    if not root_str:
        return None
    if cur.startswith(f"{root_str}/"):
        return cur[len(root_str) + 1 :]
    collapsed = "/" + cur.lstrip("/")
    return (
        cur
        if (collapsed.startswith(f"{root_str}/") or posixpath.normpath(collapsed).startswith(f"{root_str}/"))
        else None
    )


def _match_relative_brain_target(cur: str, root_str: str) -> str | None:
    if cur.split("/", 1)[0] in _BRAIN_SCRIPT_DIRS or posixpath.normpath(cur).split("/", 1)[0] in _BRAIN_SCRIPT_DIRS:
        return cur
    segs = cur.split("/")
    if root_str and ("." in segs or ".." in segs):
        joined = posixpath.normpath(posixpath.join(root_str, cur))
        if joined == root_str or joined.startswith(f"{root_str}/"):
            return cur
    return None


def _expand_preview(tok: str, brain_root: Path | None, *, loop_name: str = "") -> tuple[str, str, str]:
    root_str = brain_root.as_posix().rstrip("/") if brain_root is not None else ""
    state_dir = f"{root_str}/.bf/state/{loop_name}" if (root_str and loop_name) else ""
    cur = tok
    if root_str and "{{" in cur and "}}" in cur:
        preview = {"brain": root_str, "loop": loop_name, "state": state_dir or f"{root_str}/.bf/state/loop"}
        cur = models.PLACEHOLDER_RE.sub(lambda m: preview.get(m[1], m[0]), cur)
    elif loop_name and "{{loop}}" in cur:
        cur = cur.replace("{{loop}}", loop_name)
    return cur, root_str, state_dir


def _classify_state_target(cur: str, prefix: str, loop_name: str) -> tuple[Literal["none", "state"], str] | None:
    if not prefix or (cur != prefix and not cur.startswith(f"{prefix}/")):
        return None
    if not loop_name:
        return "none", ""
    if cur == prefix:
        return "state", f".bf/state/{loop_name}"
    return "state", f".bf/state/{loop_name}/{'/'.join(relative(cur[len(prefix) + 1 :]))}"


def _classify_brain_target(
    tok: str, brain_root: Path | None, *, loop_name: str = ""
) -> tuple[Literal["none", "state", "brain"], str]:
    """Classify `tok` in one pass as `'state'` (`.bf/state/<loop>[/...]`), `'brain'` (raw relative path), or `'none'`."""
    if tok == "{{brain}}":
        return "none", ""
    if tok.startswith("{{brain}}/"):
        raw = tok.removeprefix("{{brain}}/")
        return "brain", raw.replace("{{loop}}", loop_name) if loop_name else raw
    if (st_hit := _classify_state_target(tok, "{{state}}", loop_name)) is not None:
        return st_hit
    cur, root_str, state_dir = _expand_preview(tok, brain_root, loop_name=loop_name)
    if (st_hit := _classify_state_target(cur, state_dir, loop_name)) is not None:
        return st_hit
    if root_str and cur in {root_str, f"{root_str}/.bf/state/loop"}:
        return "none", ""
    if cur.startswith("./"):
        return "brain", cur[2:]
    matched = (
        _match_absolute_brain_target(cur, root_str)
        if cur.startswith("/")
        else (_match_relative_brain_target(cur, root_str) if "/" in cur else None)
    )
    return ("brain", matched) if matched is not None else ("none", "")


def normalize_brain_script(tok: str, brain_root: Path | None = None, *, loop_name: str = "") -> str:
    """Return confined brain-relative script path without `.`/`..` segments when `tok` targets a brain file, else `''`."""
    if not tok or tok.startswith(("-", *_NON_PATH_PREFIXES, "{{state}}")):
        return ""
    kind, raw = _classify_brain_target(tok, brain_root, loop_name=loop_name)
    if kind == "state":
        return ""
    if kind == "none" and "/" in tok and not tok.startswith("/"):
        raw = tok.replace("{{loop}}", loop_name) if loop_name else tok
    if not raw:
        return ""
    try:
        return "/".join(relative(raw))
    except Error:
        return ""


def _check_brain_relative_arg(store: Store, raw: str, name: str) -> None:
    """Reject any brain-relative path argument containing symlinks inside `store.root` without false-positiving non-paths."""
    if raw in {"", ".", ".."} or raw.startswith(("/", "-", *_NON_PATH_PREFIXES)) or "\x00" in raw or "\\" in raw:
        return
    cur = store.root
    for part in (p for p in raw.split("/") if p and p != "."):
        if part == "..":
            return
        cur = cur / part
        try:
            info = cur.lstat()
        except OSError:
            return
        if stat.S_ISLNK(info.st_mode):
            raise Error(f"loops.{name}: symlink {raw} is not allowed inside brain")


def _check_script_token(store: Store, tok: str, name: str, *, is_cmd: bool = False, flag_rhs: bool = False) -> None:
    if not is_cmd and tok.startswith(_NON_PATH_PREFIXES):
        return
    kind, target = _classify_brain_target(tok, store.root, loop_name=name)
    if kind == "state":
        _check_brain_relative_arg(store, target, name)
        if is_cmd and not store.exists(target):
            raise Error(f"loops.{name}: script {target} must be a regular file inside brain")
    elif kind == "brain":
        relative(target)
        ok = store.exists(target) if is_cmd else (store.exists(target) or store.is_dir(target))
        if not ok:
            what = f"path {target} must exist" if flag_rhs else f"script {target} must be a regular file"
            raise Error(f"loops.{name}: {what} inside brain")
    elif is_cmd:
        if not Path(tok).is_absolute():
            relative(tok)
            if not store.exists(tok):
                raise Error(f"loops.{name}: command {tok} must be a regular file inside brain")
    else:
        expanded = tok.replace("{{loop}}", name) if (name and "{{loop}}" in tok) else tok
        _check_brain_relative_arg(store, expanded, name)


def validate_loop_scripts(store: Store, argv: Sequence[str], name: str) -> None:
    """Verify every brain-relative or `{{brain}}/...` script path in `argv` has no `.`/`..` segments and exists via `O_NOFOLLOW`."""
    if not argv:
        return
    if argv[0] != "bf" and "/" in argv[0]:
        _check_script_token(store, argv[0], name, is_cmd=True)
    for tok in argv[1:]:
        if tok.startswith("-"):
            if "=" in tok:
                _check_script_token(store, tok.split("=", 1)[1], name, flag_rhs=True)
            continue
        _check_script_token(store, tok, name)


def _resolve_convention_argv(store: Store, loop_name: str) -> tuple[str, ...]:
    found: list[tuple[str, os.stat_result]] = []
    for fld in LOOP_DIRS:
        for ext in ("", ".sh", ".py"):
            cand = f"{fld}/{loop_name}{ext}"
            try:
                info = store.stat(cand)
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(info.st_mode):
                raise Error(f"loops.{loop_name}: {cand}: expected a regular file")
            found.append((cand, info))
    if not found:
        raise Error(f"loops.{loop_name}: no run command and no script found in sensors/, routines/, or agents/")
    if len(found) > 1:
        names = ", ".join(c for c, _ in found)
        raise Error(f"loops.{loop_name}: ambiguous convention scripts ({names}); keep one or set run:")
    cand, info = found[0]
    if info.st_mode & stat.S_IXUSR:
        return (cand,)
    if cand.endswith(".sh"):
        return ("bash", cand)
    if cand.endswith(".py"):
        py = shutil.which("python3")
        return (py if py and Path(py).is_absolute() else sys.executable, cand)
    raise Error(f"loops.{loop_name}: {cand} is not executable; run chmod +x {cand}")


@dataclass(frozen=True, slots=True)
class EventMatch:
    kind: str = ""
    source: str = ""
    where: Mapping[str, Any] = field(default_factory=lambda: _EMPTY_MAP)
    debounce: int = 0
    active_hours: tuple[int, int] | None = None
    cooldown: int = 0


@dataclass(frozen=True, slots=True)
class LoopSpec:
    name: str
    run: tuple[str, ...] = ()
    description: str = ""
    mode: Literal["cycle", "daemon"] = "cycle"
    ingest: str = ""
    ingest_mode: Literal["upsert", "snapshot"] = "upsert"
    schema_name: str = ""
    search_exclude: bool = False
    emit: str = ""
    schedules: tuple[ScheduleSpec, ...] = ()
    events: tuple[EventMatch, ...] = ()
    backfill: int = 86400
    overlap: int = 0
    timeout: int = 300
    enabled: bool = True
    env: Mapping[str, str] = field(default_factory=lambda: _EMPTY_MAP)
    env_from: tuple[str, ...] = ()
    pool: str = "default"
    group: str = ""
    view: str = ""
    gate: tuple[str, ...] = ()
    gate_timeout: int = 60
    network: bool = False
    home: Literal["inherit", "isolated"] = "inherit"


def _check_tz(tz: str, label: str) -> str:
    try:
        cron.resolve_tz(tz)
    except (ZoneInfoNotFoundError, ValueError) as error:
        raise Error(f"{label}: unknown IANA timezone {tz!r}") from error
    return tz


def _validate_cron(raw_expr: str, label: str) -> str:
    expr = " ".join(models.clean(raw_expr.strip(), label).split())
    if cron.is_valid_cron(expr):
        return expr
    raise Error(f"{label}: must be an explicit duration (e.g. 1h, 1d), @macro, or 5-field cron expression")


def _check_where(raw: Mapping[str, Any], label: str) -> dict[str, Any]:
    for path_key, pred in raw.items():
        if isinstance(pred, str):
            models.clean_text(pred, f"{label}.{path_key}")
        elif isinstance(pred, dict):
            if isinstance(pfx := pred.get("prefix"), str):
                models.clean_text(pfx, f"{label}.{path_key}.prefix")
            elif isinstance(vals := pred.get("in"), list):
                for item in vals:
                    if isinstance(item, str):
                        models.clean_text(item, f"{label}.{path_key}.in")
    return dict(raw)


def _parse_active_hours(raw: object, label: str) -> tuple[int, int] | None:
    if raw is None:
        return None
    try:
        return cron.parse_active_hours(str(raw))
    except ValueError as err:
        raise Error(f"{label}: {err}") from err


def _parse_event_trigger(
    item: dict[str, Any], label: str, *, default_active_hours: tuple[int, int] | None = None
) -> EventMatch:
    ev = item["event"]
    deb_s = models.parse_duration(item["debounce"], f"{label}.debounce", maximum=3600) if "debounce" in item else 0
    cd_s = models.parse_duration(item["cooldown"], f"{label}.cooldown", maximum=7 * 86_400) if "cooldown" in item else 0
    active = _parse_active_hours(item.get("active_hours"), f"{label}.active_hours") or default_active_hours
    if isinstance(ev, str):
        return EventMatch(kind=ev, debounce=deb_s, active_hours=active, cooldown=cd_s)
    where = MappingProxyType(_check_where(ev["where"], f"{label}.event.where")) if "where" in ev else _EMPTY_MAP
    return EventMatch(str(ev.get("kind", "")), str(ev.get("source", "")), where, deb_s, active, cd_s)


def _parse_schedule_trigger(
    item: object, label: str, *, default_active_hours: tuple[int, int] | None = None
) -> ScheduleSpec:
    bf_s: int | None = None
    ov_s: int | None = None
    max_d: int | None = None
    active: tuple[int, int] | None = default_active_hours
    trig_name = ""
    if isinstance(item, dict):
        trig_name = str(item.get("name") or "")
        bf_s = models.parse_duration(item["backfill"], f"{label}.backfill") if "backfill" in item else None
        ov_s = (
            models.parse_duration(item["overlap"], f"{label}.overlap", allow_zero=True) if "overlap" in item else None
        )
        max_d = (
            models.parse_duration(item["max_delay"], f"{label}.max_delay", maximum=7 * 86_400)
            if "max_delay" in item
            else None
        )
        active = _parse_active_hours(item.get("active_hours"), f"{label}.active_hours") or default_active_hours
        if "every" in item:
            if max_d is not None:
                raise Error(f"{label}.max_delay: only supported on cron schedules")
            secs = models.parse_duration(item["every"], f"{label}.every")
            return ScheduleSpec(
                f"every:{secs}", every=secs, backfill=bf_s, overlap=ov_s, active_hours=active, name=trig_name
            )
        raw_expr, expr_lbl = str(item["cron"]), f"{label}.cron"
    elif isinstance(item, str) and "\n" not in item and models.DURATION_RE.fullmatch(item.strip()):
        secs = models.parse_duration(item, label)
        return ScheduleSpec(f"every:{secs}", every=secs, active_hours=active)
    else:
        raw_expr, expr_lbl = str(item), label
    expr = _validate_cron(raw_expr, expr_lbl)
    return ScheduleSpec(
        f"cron:{expr}", cron=expr, backfill=bf_s, overlap=ov_s, max_delay=max_d, active_hours=active, name=trig_name
    )


def _parse_when(
    raw_when: object, label: str, *, default_active_hours: tuple[int, int] | None = None
) -> tuple[tuple[ScheduleSpec, ...], tuple[EventMatch, ...]]:
    if raw_when is None:
        return (), ()
    items = raw_when if isinstance(raw_when, list) else [raw_when]
    schedules: list[ScheduleSpec] = []
    seen_sched: set[str] = set()
    seen_names: set[str] = set()
    events_list: list[EventMatch] = []
    for item in items:
        if isinstance(item, dict) and "event" in item:
            events_list.append(_parse_event_trigger(item, label, default_active_hours=default_active_hours))
            continue
        spec = _parse_schedule_trigger(item, label, default_active_hours=default_active_hours)
        if spec.raw in seen_sched:
            raise Error(f"{label}: duplicate schedule trigger {spec.raw!r}")
        if spec.name:
            if spec.name in seen_names:
                raise Error(f"{label}: duplicate schedule name {spec.name!r}")
            seen_names.add(spec.name)
        seen_sched.add(spec.raw)
        schedules.append(spec)
    return tuple(schedules), tuple(events_list)


def _parse_ingest(raw_ingest: object, name: str, label: str) -> tuple[str, Literal["upsert", "snapshot"], str, bool]:
    if not raw_ingest:
        return "", "upsert", "", False
    if name in RESERVED_MEMORY_SOURCES:
        raise Error(f"{label}.ingest: source {name!r} is reserved")
    if isinstance(raw_ingest, dict):
        mode: Literal["upsert", "snapshot"] = "snapshot" if raw_ingest.get("mode") == "snapshot" else "upsert"
        return name, mode, str(raw_ingest.get("schema") or ""), bool(raw_ingest.get("search") == "exclude")
    return name, ("snapshot" if raw_ingest == "snapshot" else "upsert"), "", False


def _parse_run(raw_run: object, label: str) -> tuple[str, ...]:
    run = tuple(models.clean_env(str(item), f"{label}.run") for item in raw_run) if isinstance(raw_run, list) else ()
    for idx, arg in enumerate(run):
        for match in models.ANY_PLACEHOLDER_RE.finditer(arg):
            if idx == 0:
                raise Error(f"{label}.run[0]: placeholders are not allowed in executable name; use a relative path")
            inner = match[0][2:-2].strip()
            if match[0] != f"{{{{{inner}}}}}" or inner not in models.PLACEHOLDERS:
                allowed = ", ".join(f"{{{{{k}}}}}" for k in sorted(models.PLACEHOLDERS))
                raise Error(f"{label}.run: unknown placeholder {match[0]}; allowed: {allowed}")
    return run


@dataclass(frozen=True, slots=True)
class GroupSpec:
    name: str
    description: str = ""
    pool: str = ""
    timeout: int | None = None
    gate: tuple[str, ...] = ()
    gate_timeout: int | None = None
    network: bool | None = None
    home: Literal["inherit", "isolated"] | None = None
    active_hours: tuple[int, int] | None = None
    ingest_raw: object = None
    backfill: int | None = None
    overlap: int | None = None
    view: str = ""
    env: Mapping[str, str] = field(default_factory=lambda: _EMPTY_MAP)
    env_from: tuple[str, ...] = ()


def _parse_groups(raw_groups: object) -> dict[str, GroupSpec]:
    if not isinstance(raw_groups, dict):
        return {}
    out: dict[str, GroupSpec] = {}
    for raw_name, raw_val in raw_groups.items():
        name = str(raw_name)
        label = f"bf.yaml groups.{name}"
        spec = raw_val if isinstance(raw_val, dict) else {}
        win = rw if isinstance(rw := spec.get("window"), dict) else {}
        timeout_s = (
            models.parse_duration(spec["timeout"], f"{label}.timeout", maximum=86_400)
            if "timeout" in spec and spec["timeout"] is not None
            else None
        )
        gate_t_s = (
            models.parse_duration(spec["gate_timeout"], f"{label}.gate_timeout", maximum=3600)
            if "gate_timeout" in spec and spec["gate_timeout"] is not None
            else None
        )
        grp_home: Literal["inherit", "isolated"] | None = (
            ("isolated" if spec["home"] == "isolated" else "inherit") if "home" in spec else None
        )
        grp_net = bool(spec["network"]) if "network" in spec else None
        bf_s = models.parse_duration(win["backfill"], f"{label}.window.backfill") if "backfill" in win else None
        ov_s = (
            models.parse_duration(win["overlap"], f"{label}.window.overlap", allow_zero=True)
            if "overlap" in win
            else None
        )
        out[name] = GroupSpec(
            name=name,
            description=models.clean_text(str(spec.get("description") or ""), f"{label}.description"),
            pool=str(spec.get("pool") or ""),
            timeout=timeout_s,
            gate=_parse_run(spec.get("gate"), label) if "gate" in spec else (),
            gate_timeout=gate_t_s,
            network=grp_net,
            home=grp_home,
            active_hours=_parse_active_hours(spec.get("active_hours"), f"{label}.active_hours"),
            ingest_raw=spec.get("ingest"),
            backfill=bf_s,
            overlap=ov_s,
            view=str(spec.get("view") or ""),
            env=MappingProxyType(_parse_env_map(spec.get("env"), f"{label}.env")),
            env_from=_parse_env_from(spec.get("env_from"), f"{label}.env_from"),
        )
    return out


def _parse_loop(
    name: str,
    raw: Mapping[str, object],
    *,
    groups: Mapping[str, GroupSpec] = _EMPTY_MAP,
) -> LoopSpec:
    label = f"bf.yaml loops.{name}"
    loop_mode: Literal["cycle", "daemon"] = "daemon" if raw.get("mode") == "daemon" else "cycle"
    group_name = str(raw.get("group") or "")
    grp = groups.get(group_name) if group_name else None
    is_cycle = loop_mode != "daemon"

    pool_name = str(raw.get("pool") or "") or (grp.pool if (is_cycle and grp and grp.pool) else "default")
    default_active = grp.active_hours if (is_cycle and grp) else None
    schedules, events_list = _parse_when(raw.get("when"), f"{label}.when", default_active_hours=default_active)

    if "ingest" in raw:
        ingest, ingest_mode, schema_name, search_exclude = _parse_ingest(raw.get("ingest"), name, label)
    elif is_cycle and not raw.get("emit") and grp is not None and grp.ingest_raw:
        ingest, ingest_mode, schema_name, search_exclude = _parse_ingest(
            grp.ingest_raw, name, f"bf.yaml groups.{group_name}"
        )
    else:
        ingest, ingest_mode, schema_name, search_exclude = "", "upsert", "", False

    own_win = rw if isinstance(rw := raw.get("window"), dict) else {}
    backfill_s = (
        models.parse_duration(own_win["backfill"], f"{label}.window.backfill")
        if "backfill" in own_win
        else (grp.backfill if (is_cycle and grp and grp.backfill is not None) else 86_400)
    )
    overlap_s = (
        models.parse_duration(own_win["overlap"], f"{label}.window.overlap", allow_zero=True)
        if "overlap" in own_win
        else (grp.overlap if (is_cycle and grp and grp.overlap is not None) else 0)
    )
    default_timeout = grp.timeout if (is_cycle and grp and grp.timeout is not None) else 300
    timeout_s = (
        models.parse_duration(raw["timeout"], f"{label}.timeout", maximum=86_400)
        if "timeout" in raw and raw["timeout"] is not None
        else default_timeout
    )
    merged_env = {**(grp.env if grp else {}), **_parse_env_map(raw.get("env"), f"{label}.env")}
    own_env_from = _parse_env_from(raw.get("env_from"), f"{label}.env_from")
    merged_env_from = tuple(dict.fromkeys((*(grp.env_from if grp else ()), *own_env_from)))
    eff_view = str(raw.get("view") or "") or (grp.view if grp else "")
    if "gate" in raw:
        raw_gate = raw.get("gate")
        eff_gate: tuple[str, ...] = () if (raw_gate is False or not raw_gate) else _parse_run(raw_gate, label)
    else:
        eff_gate = grp.gate if (is_cycle and grp) else ()
    default_gate_timeout = grp.gate_timeout if (is_cycle and grp and grp.gate_timeout is not None) else 60
    eff_gate_timeout = (
        models.parse_duration(raw["gate_timeout"], f"{label}.gate_timeout", maximum=3600)
        if "gate_timeout" in raw and raw["gate_timeout"] is not None
        else default_gate_timeout
    )
    eff_network = (
        bool(raw["network"])
        if "network" in raw
        else (bool(grp.network) if (is_cycle and grp and grp.network is not None) else False)
    )
    eff_home: Literal["inherit", "isolated"] = (
        ("isolated" if raw["home"] == "isolated" else "inherit")
        if "home" in raw
        else (grp.home if (grp and grp.home is not None) else "inherit")
    )
    return LoopSpec(
        name=name,
        run=_parse_run(raw.get("run"), label),
        description=models.clean_text(str(raw.get("description") or ""), f"{label}.description"),
        mode=loop_mode,
        ingest=ingest,
        ingest_mode=ingest_mode,
        schema_name=schema_name,
        search_exclude=search_exclude,
        emit=str(raw.get("emit") or ""),
        schedules=schedules,
        events=events_list,
        backfill=backfill_s,
        overlap=overlap_s,
        timeout=timeout_s,
        enabled=bool(raw.get("enabled", True)),
        env=MappingProxyType(merged_env),
        env_from=merged_env_from,
        pool=pool_name,
        group=group_name,
        view=eff_view,
        gate=eff_gate,
        gate_timeout=eff_gate_timeout,
        network=eff_network,
        home=eff_home,
    )


def resolve_loop(store: Store, loop: LoopSpec) -> tuple[tuple[str, ...], str, Literal["upsert", "snapshot"], str, int]:
    """Resolve `(argv, ingest_source, ingest_mode, schema_name, timeout)` with zero hidden ingest/timeout magic.

    Folder conventions (`sensors/`, `routines/`, `agents/`) locate the script ONLY when `run:` is omitted;
    `ingest:` and `timeout:` always come explicitly from `bf.yaml`.
    """
    if loop.ingest and loop.ingest in RESERVED_MEMORY_SOURCES:
        raise Error(f"loops.{loop.name}: ingest source {loop.ingest!r} is reserved")
    argv = loop.run or _resolve_convention_argv(store, loop.name)
    return argv, loop.ingest, loop.ingest_mode, (loop.schema_name or loop.ingest) if loop.ingest else "", loop.timeout


def _parse_concurrency(raw: object) -> tuple[int, dict[str, int]]:
    if isinstance(raw, dict):
        pools = {str(k): int(v) for k, v in raw.items()}
        default_cap = pools.get("default", 4)
        return default_cap, {"default": default_cap, **pools}
    return (raw if type(raw) is int else 4), {}


@dataclass(frozen=True, slots=True)
class SourceSpec:
    name: str
    description: str = ""
    schema_name: str = ""
    search_exclude: bool = False


@dataclass(frozen=True, slots=True)
class ViewSpec:
    name: str
    description: str = ""
    notes: tuple[str, ...] = ()
    sources: tuple[str, ...] = ()
    exclude_attrs: Mapping[str, tuple[str, ...]] = field(default_factory=lambda: _EMPTY_MAP)
    allow_intents: tuple[str, ...] = ()

    def allows_note(self, ref: str) -> bool:
        """Return True if brain-relative note/asset `ref` is permitted by this view's `notes:` allowlist."""
        if not self.notes or not refs.is_cross_brain_note_path(ref):
            return False
        for pat in self.notes:
            if ref == pat:
                return True
            if not pat.endswith(".md") and (ref == f"{pat}.md" or ref.startswith(f"{pat}/")):
                return True
        return False

    def allows_source(self, source: str) -> bool:
        """Return True if memory `source` is listed in this view's `sources:` allowlist."""
        return bool(source) and source in self.sources

    def note_folders(self) -> tuple[str, ...]:
        """Return distinct top-level note folders referenced by this view's `notes:` allowlist."""
        return tuple(dict.fromkeys(p.split("/", 1)[0] for p in self.notes))

    def allows_problem(self, msg: str) -> bool:
        """Return True if a diagnostic message prefixed with `<path>: ...` refers to a path inside this view."""
        path = msg.split(":", 1)[0].strip()
        if path.startswith("memories/"):
            if path == models.NOTES_FILE:
                return bool(self.notes)
            return self.allows_source(path.removeprefix("memories/").removesuffix(".jsonl"))
        return self.allows_note(path)

    def allows_record(self, rec: Mapping[str, Any]) -> bool:
        """Return True if compiled note or memory record `rec` is permitted by this view."""
        if rec.get("kind") == "note":
            return self.allows_note(str(rec.get("ref") or ""))
        return self.allows_source(str(rec.get("source") or ""))


@dataclass(frozen=True, slots=True)
class CheckConfig:
    citations_all: bool = False
    citation_prefixes: tuple[str, ...] = ()
    max_section_lines: int | None = None
    max_section_bytes: int | None = None


@dataclass(frozen=True, slots=True)
class WatchConfig:
    wake_settle: int = 15
    network_probe: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Config:
    name: str
    description: str = ""
    brains: Mapping[str, str] = field(default_factory=lambda: _EMPTY_MAP)
    search_exclude: tuple[str, ...] = ()
    timezone: str = "UTC"
    concurrency: int = 4
    env: Mapping[str, str] = field(default_factory=lambda: _EMPTY_MAP)
    loops: Mapping[str, LoopSpec] = field(default_factory=lambda: _EMPTY_MAP)
    pools: Mapping[str, int] = field(default_factory=lambda: _EMPTY_MAP)
    groups: Mapping[str, GroupSpec] = field(default_factory=lambda: _EMPTY_MAP)
    check: CheckConfig = field(default_factory=CheckConfig)
    sources: Mapping[str, SourceSpec] = field(default_factory=lambda: _EMPTY_MAP)
    views: Mapping[str, ViewSpec] = field(default_factory=lambda: _EMPTY_MAP)
    watch: WatchConfig = field(default_factory=WatchConfig)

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
        return {"default": self.concurrency, **self.pools}

    def total_concurrency(self) -> int:
        """Return bounded total worker count across all declared pools (`1..64`)."""
        return min(64, max(1, sum(self.effective_pools().values())))


@cache
def _bf_validator() -> Validator:
    return compile_schema(BF_SCHEMA, "bf.schema.json", validate_meta=False)


def _parse_sources(raw_sources: object) -> dict[str, SourceSpec]:
    if not isinstance(raw_sources, dict):
        return {}
    out: dict[str, SourceSpec] = {}
    for raw_name, raw_val in raw_sources.items():
        name = str(raw_name)
        if name in RESERVED_MEMORY_SOURCES:
            raise Error(f"bf.yaml sources: source {name!r} is reserved")
        spec = raw_val if isinstance(raw_val, dict) else {}
        desc = models.clean_text(str(spec.get("description") or ""), f"bf.yaml sources.{name}.description")
        schema_name = str(spec.get("schema") or "")
        if schema_name in RESERVED_MEMORY_SOURCES:
            raise Error(f"bf.yaml sources.{name}.schema: schema {schema_name!r} is reserved")
        out[name] = SourceSpec(
            name=name,
            description=desc,
            schema_name=schema_name,
            search_exclude=(spec.get("search") == "exclude"),
        )
    return out


def _validate_view_note(raw_path: str, label: str) -> str:
    cleaned = models.clean(raw_path.strip().rstrip("/"), label)
    parts = relative(cleaned)
    if parts[0] not in NOTE_DIRS or any(p.startswith(".") for p in parts) or refs.is_action_io_path(cleaned):
        raise Error(
            f"{label}: {raw_path!r} must target concepts/, projects/, or actions/ without dotfiles or action I/O"
        )
    if ":" in cleaned or "?" in cleaned:
        raise Error(f"{label}: invalid note path {raw_path!r}")
    return cleaned


def _parse_view_exclude_attrs(raw: object, label: str) -> Mapping[str, tuple[str, ...]]:
    empty: Mapping[str, tuple[str, ...]] = MappingProxyType({})
    if not isinstance(raw, dict) or not raw:
        return empty
    out: dict[str, tuple[str, ...]] = {}
    for raw_k, raw_v in raw.items():
        key = models.clean(str(raw_k).strip(), f"{label}.{raw_k}")
        items = raw_v if isinstance(raw_v, list) else [raw_v]
        vals = tuple(
            dict.fromkeys(
                cleaned.lower() for item in items if (cleaned := models.clean(str(item).strip(), f"{label}.{key}"))
            )
        )
        if vals:
            out[key] = vals
    return MappingProxyType(out) if out else empty


def _parse_views(raw_views: object) -> dict[str, ViewSpec]:
    if not isinstance(raw_views, dict):
        return {}
    out: dict[str, ViewSpec] = {}
    for raw_name, raw_val in raw_views.items():
        name = str(raw_name)
        spec = raw_val if isinstance(raw_val, dict) else {}
        desc = models.clean_text(str(spec.get("description") or ""), f"bf.yaml views.{name}.description")
        raw_notes = rn if isinstance(rn := spec.get("notes"), list) else ()
        notes = tuple(
            dict.fromkeys(_validate_view_note(str(item), f"bf.yaml views.{name}.notes") for item in raw_notes)
        )
        raw_srcs = rs if isinstance(rs := spec.get("sources"), list) else ()
        sources_list: list[str] = []
        for item in raw_srcs:
            src = str(item)
            if src in RESERVED_MEMORY_SOURCES:
                raise Error(f"bf.yaml views.{name}.sources: source {src!r} is reserved")
            sources_list.append(src)
        exclude_attrs = _parse_view_exclude_attrs(spec.get("exclude_attrs"), f"bf.yaml views.{name}.exclude_attrs")
        raw_intents = ri if isinstance(ri := spec.get("allow_intents"), list) else ()
        allow_intents = tuple(dict.fromkeys(str(item) for item in raw_intents if str(item)))
        out[name] = ViewSpec(
            name=name,
            description=desc,
            notes=notes,
            sources=tuple(dict.fromkeys(sources_list)),
            exclude_attrs=exclude_attrs,
            allow_intents=allow_intents,
        )
    return out


def active_view_name(raw_view: str = "") -> str:
    """Resolve explicit `--view` vs `BF_VIEW`, failing closed if `--view` tries to override a different `BF_VIEW`."""
    env_raw = os.environ.get("BF_VIEW")
    env_name = ""
    if env_raw and not (env_name := env_raw.strip()):
        raise InputError("BF_VIEW must be nonempty")
    cli_name = ""
    if raw_view and not (cli_name := raw_view.strip()):
        raise InputError("--view must be nonempty")
    if env_name and cli_name and cli_name != env_name:
        raise InputError("cannot override BF_VIEW with a different --view")
    return env_name or cli_name


def resolve_view(cfg: Config, raw_view: str = "") -> ViewSpec | None:
    """Resolve active read-only `ViewSpec` from `--view` / `BF_VIEW`, failing closed on unknown or export-only views."""
    name = active_view_name(raw_view)
    if not name:
        return None
    if (view := cfg.views.get(name)) is None:
        raise InputError(f"unknown view {name!r} in bf.yaml")
    if view.exclude_attrs:
        raise InputError(
            f"view {name!r} declares exclude_attrs and cannot be used live via --view/BF_VIEW; "
            f"export it with: bf view export {name} <DEST>"
        )
    return view


def _parse_check(raw_check: object) -> CheckConfig:
    if not isinstance(raw_check, dict):
        return CheckConfig()
    raw_cites = raw_check.get("citations")
    return CheckConfig(
        citations_all=raw_cites is True,
        citation_prefixes=tuple(str(it) for it in raw_cites) if isinstance(raw_cites, list) else (),
        max_section_lines=ml if type(ml := raw_check.get("max_section_lines")) is int else None,
        max_section_bytes=mb if type(mb := raw_check.get("max_section_bytes")) is int else None,
    )


def _check_loop_cross_refs(
    loops: Mapping[str, LoopSpec],
    sources: Mapping[str, SourceSpec],
    valid_pools: Mapping[str, int],
    views: Mapping[str, ViewSpec] = _EMPTY_MAP,
    groups: Mapping[str, GroupSpec] = _EMPTY_MAP,
) -> None:
    by_source: dict[str, tuple[str, str]] = {
        name: (f"sources.{name}", spec.schema_name or name) for name, spec in sources.items()
    }
    for grp_name, grp in groups.items():
        if grp.pool and grp.pool not in valid_pools:
            raise Error(
                f"bf.yaml groups.{grp_name}.pool: unknown concurrency pool {grp.pool!r}; declare it under concurrency:"
            )
        if grp.view and grp.view not in views:
            raise Error(f"bf.yaml groups.{grp_name}.view: unknown view {grp.view!r}; declare it under views:")
        if grp.view and views[grp.view].exclude_attrs:
            raise Error(
                f"bf.yaml groups.{grp_name}.view: view {grp.view!r} declares exclude_attrs and cannot be bound live "
                f"via BF_VIEW; export it with bf view export {grp.view} <DEST>"
            )
    for lp_name, lp in loops.items():
        if lp.mode != "daemon" and lp.pool not in valid_pools:
            raise Error(
                f"bf.yaml loops.{lp_name}.pool: unknown concurrency pool {lp.pool!r}; declare it under concurrency:"
            )
        if lp.view and lp.view not in views:
            raise Error(f"bf.yaml loops.{lp_name}.view: unknown view {lp.view!r}; declare it under views:")
        if lp.view and views[lp.view].exclude_attrs:
            raise Error(
                f"bf.yaml loops.{lp_name}.view: view {lp.view!r} declares exclude_attrs and cannot be bound live "
                f"via BF_VIEW; export it with bf view export {lp.view} <DEST>"
            )
        if lp.ingest:
            eff_schema = lp.schema_name or lp.ingest
            if (prev := by_source.get(lp.ingest)) is not None and prev[1] != eff_schema:
                raise Error(
                    f"bf.yaml loops.{lp_name}: ingest.schema {eff_schema!r} conflicts with {prev[0]} ({prev[1]!r}) for source {lp.ingest!r}"
                )
            by_source[lp.ingest] = (f"loops.{lp_name}", eff_schema)


def _parse_watch(raw_watch: object) -> WatchConfig:
    if not isinstance(raw_watch, dict):
        return WatchConfig()
    wake_settle = (
        models.parse_duration(raw_watch["wake_settle"], "bf.yaml watch.wake_settle", allow_zero=True, maximum=600)
        if "wake_settle" in raw_watch and raw_watch["wake_settle"] is not None
        else 15
    )
    probe = (
        _parse_run(raw_watch.get("network_probe"), "bf.yaml watch.network_probe")
        if "network_probe" in raw_watch
        else ()
    )
    return WatchConfig(wake_settle=wake_settle, network_probe=probe)


def _parse_config(raw: dict[str, object]) -> Config:
    if problems := validate_instance(_bf_validator(), raw, "bf.yaml"):
        raise Error("; ".join(problems))
    brain_name = str(raw["name"])
    description = models.clean_text(str(raw.get("description") or ""), "bf.yaml description")
    raw_brains = rb if isinstance(rb := raw.get("brains"), dict) else {}
    brains = MappingProxyType(
        {str(alias): models.clean(str(target), f"bf.yaml brains.{alias}") for alias, target in raw_brains.items()}
    )
    sources = MappingProxyType(_parse_sources(raw.get("sources")))
    views = MappingProxyType(_parse_views(raw.get("views")))
    groups = MappingProxyType(_parse_groups(raw.get("groups")))
    check_cfg = _parse_check(raw.get("check"))
    watch_cfg = _parse_watch(raw.get("watch"))
    tz = _check_tz(str(raw.get("timezone") or "UTC"), "bf.yaml timezone")
    concurrency, raw_pools = _parse_concurrency(raw.get("concurrency"))
    pools = MappingProxyType(raw_pools)
    base_env = MappingProxyType(_parse_env_map(raw.get("env"), "bf.yaml env"))
    raw_loops = rl if isinstance(rl := raw.get("loops"), dict) else {}
    loops = MappingProxyType(
        {str(k): _parse_loop(str(k), v if isinstance(v, dict) else {}, groups=groups) for k, v in raw_loops.items()}
    )
    _check_loop_cross_refs(loops, sources, raw_pools or {"default": concurrency}, views, groups)
    source_excludes = [src.name for src in sources.values() if src.search_exclude]
    loop_excludes = [lp.ingest for lp in loops.values() if lp.ingest and lp.search_exclude]
    search_exclude = tuple(dict.fromkeys((*source_excludes, *loop_excludes)))
    return Config(
        brain_name,
        description,
        brains,
        search_exclude,
        tz,
        concurrency,
        base_env,
        loops,
        pools,
        groups,
        check_cfg,
        sources,
        views,
        watch_cfg,
    )


def _parse_raw_config(data: bytes) -> Config:
    raw = yaml_object(data, "bf.yaml")
    models.check_version(raw, "bf.yaml")
    return _parse_config(raw)


_CONFIG_CACHE_LOCK = threading.Lock()
_CONFIG_CACHE: OrderedDict[tuple[int, bytes], Config] = OrderedDict()
_CONFIG_CACHE_MAX = 32
_CONFIG_CACHE_MAX_BYTES = 1 << 20


def load(store: Store) -> Config:
    """Read and validate `bf.yaml` in `store` (cached up to 1 MiB keyed by `(len, sha256)`)."""
    try:
        data = store.read("bf.yaml", _CONFIG_CACHE_MAX_BYTES)
    except FileNotFoundError:
        raise Error("bf.yaml is missing; pass --brain PATH, set BF_BRAIN, or run bf init") from None
    key = (len(data), hashlib.sha256(data).digest())
    with _CONFIG_CACHE_LOCK:
        if (hit := _CONFIG_CACHE.get(key)) is not None:
            _CONFIG_CACHE.move_to_end(key)
            return hit
    cfg = _parse_raw_config(data)
    with _CONFIG_CACHE_LOCK:
        _CONFIG_CACHE[key] = cfg
        _CONFIG_CACHE.move_to_end(key)
        while len(_CONFIG_CACHE) > _CONFIG_CACHE_MAX:
            _CONFIG_CACHE.popitem(last=False)
    return cfg


def inside_brain() -> Store | None:
    """Return the nearest enclosing user-owned brain directory, skipping foreign/non-regular `bf.yaml` files."""
    here, owner = Path.cwd(), os.geteuid()
    for candidate in (here, *here.parents):
        with suppress(OSError):
            if _owned_brain(candidate, owner):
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
    """Resolve `--brain PATH` > enclosing `bf.yaml` > `BF_BRAIN` > `~/brain` (locked to `BF_BRAIN` under `BF_VIEW`)."""
    cli_val = value.strip()
    env_brain = os.environ.get("BF_BRAIN", "").strip()
    env_view = os.environ.get("BF_VIEW", "").strip()
    if env_view and env_brain:
        if cli_val and expand(Path(cli_val)).resolve() != expand(Path(env_brain)).resolve():
            raise InputError("cannot override BF_BRAIN with a different --brain when BF_VIEW is active")
        return _open_brain(env_brain)
    if cli_val:
        return _open_brain(cli_val)
    if nearest := inside_brain():
        return nearest
    if env_brain:
        return _open_brain(env_brain)
    with suppress(RuntimeError, OSError):
        default_dir = Path.home() / "brain"
        if _owned_brain(default_dir, os.geteuid()):
            return Store(default_dir)
    raise Error("no brain selected; pass --brain PATH, set BF_BRAIN, run inside a brain, or run bf init ~/brain")


def sibling_rel_roots(root: Path, brains: Mapping[str, str]) -> dict[str, str]:
    """Map declared `brains:` aliases to normalized relative POSIX paths (`../<sib>`) from `root`."""
    if not brains:
        return {}
    base = os.path.realpath(expand(root))
    out: dict[str, str] = {}
    for alias, raw_target in brains.items():
        with suppress(Error, OSError, ValueError):
            cand = expand(Path(raw_target))
            abs_t = os.path.realpath(cand if cand.is_absolute() else (Path(base) / cand))
            rel = PurePosixPath(os.path.relpath(abs_t, base)).as_posix()
            if rel == "." or rel.startswith("../"):
                out[alias] = rel
    return out


def resolve_brain(current: Store, cfg: Config, host: str) -> Store:
    """Resolve a declared sibling brain target strictly from self or `bf.yaml` `brains:`."""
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


def loops_in_group(cfg: Config, group: str, *, allow_daemons: bool = False, allow_disabled: bool = False) -> list[str]:
    """Return loop names belonging to `group`, raising `InputError` on invalid or empty group selectors."""
    if not models.NAME_RE.fullmatch(group):
        raise InputError("--group must use lowercase letters, digits, and hyphens")
    matches = [
        name
        for name, lp in cfg.loops.items()
        if lp.group == group and (allow_disabled or lp.enabled) and (allow_daemons or lp.mode != "daemon")
    ]
    if not matches:
        raise InputError(f"group {group!r} matched no matching loops in bf.yaml")
    return matches
