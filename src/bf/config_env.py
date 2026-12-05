"""Environment key safety, private `.env` loading, loop script confinement, and convention script resolution."""

from __future__ import annotations

import os
import posixpath
import re
import shutil
import stat
import sys
from collections.abc import Sequence
from pathlib import Path

from bf import models
from bf.models import Error
from bf.storage import Store, relative

LOOP_DIRS = ("sensors", "routines", "agents")
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\Z")
_ALLOWED_ENV_EXCEPTIONS = frozenset({"PYTHONDONTWRITEBYTECODE"})
_BLOCKED_ENV_EXACT = frozenset(
    {
        "LC_ALL",
        "LANG",
        "BASH_ENV",
        "BASHOPTS",
        "ENV",
        "FPATH",
        "IFS",
        "SHELL",
        "SHELLOPTS",
        "PS4",
        "PROMPT_COMMAND",
        "ZDOTDIR",
        "PATH",
        "HOME",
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
        "ALL_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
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


def is_blocked_env_key(key: str) -> bool:
    """Return True if `key` is reserved or can hijack dynamic linkers, TLS/proxies, interpreters, or shells."""
    if key in _ALLOWED_ENV_EXCEPTIONS:
        return False
    up = key.upper()
    return key in _BLOCKED_ENV_EXACT or up in _BLOCKED_ENV_EXACT or up.startswith(_BLOCKED_ENV_PREFIXES)


def _check_env(key: str, val: str, label: str, key_err: str) -> str:
    if "\n" in key or not _ENV_KEY_RE.fullmatch(key):
        raise Error(key_err)
    if is_blocked_env_key(key):
        raise Error(f"{label}: cannot override reserved or protected environment variable {key!r}")
    return models.clean_env(val, label)


def parse_env_map(raw: object, label: str) -> dict[str, str]:
    """Validate and copy a YAML `env:` mapping into `{key: value}`."""
    if not isinstance(raw, dict):
        return {}
    return {
        str(k): _check_env(str(k), str(v), f"{label}.{k}", f"{label}: invalid environment variable name {k!r}")
        for k, v in raw.items()
    }


def parse_env_from(raw: object, label: str) -> tuple[str, ...]:
    """Validate and deduplicate a YAML `env_from:` allowlist."""
    if not isinstance(raw, list):
        return ()
    out: list[str] = []
    for item in raw:
        key = str(item)
        if "\n" in key or not _ENV_KEY_RE.fullmatch(key):
            raise Error(f"{label}: invalid environment variable name {key!r}")
        if is_blocked_env_key(key):
            raise Error(f"{label}: cannot allowlist reserved or protected variable {key!r}")
        out.append(key)
    return tuple(dict.fromkeys(out))


def load_dotenv(store: Store) -> dict[str, str]:
    """Load optional gitignored `0600` `.env` from brain root without shell or variable interpolation."""
    try:
        raw = store.read(".env", 65536, private=True).decode("utf-8")
    except FileNotFoundError:
        return {}
    except UnicodeDecodeError:
        raise Error(".env: file is not valid UTF-8") from None
    out: dict[str, str] = {}
    for idx, raw_line in enumerate(raw.splitlines(), 1):
        if not (line := re.sub(r"^export[ \t]+", "", raw_line.strip())) or line.startswith("#"):
            continue
        key, sep, rhs = (part.strip() for part in line.partition("="))
        if not sep or not _ENV_KEY_RE.fullmatch(key):
            raise Error(f".env:{idx}: invalid environment assignment")
        if rhs.startswith(("'", '"')):
            pat = r"'([^']*)'(?:[ \t]+#.*)?" if rhs[0] == "'" else r'"((?:[^"\\]|\\.)*)"(?:[ \t]+#.*)?'
            if not (match := re.fullmatch(pat, rhs)):
                raise Error(f".env:{idx}: unclosed quote in {key}")
            val = match[1] if rhs[0] == "'" else re.sub(r'\\(["\\])', r"\1", match[1])
        else:
            val = re.split(r"[ \t]+#", rhs, maxsplit=1)[0].strip()
        out[key] = _check_env(key, val, f".env:{idx} ({key})", f".env:{idx}: invalid environment assignment")
    return out


def normalize_brain_script(tok: str, brain_root: Path | None = None) -> str:
    """Return confined brain-relative script path without `.`/`..` segments when `tok` targets a brain file, else `''`."""
    if not tok or tok.startswith(("-", "http://", "https://", "bf://", "~", "{{state}}")):
        return ""
    raw = _extract_loop_script_target(tok, brain_root)
    if raw is None and "/" in tok and not tok.startswith("/"):
        raw = tok
    if not raw:
        return ""
    try:
        return "/".join(relative(raw))
    except Error:
        return ""


_BRAIN_SCRIPT_DIRS = (*LOOP_DIRS, "evals", "clients", "prompts")


def _match_absolute_brain_target(cur: str, root_str: str) -> str | None:
    if not root_str:
        return None
    if cur.startswith(f"{root_str}/"):
        return cur[len(root_str) + 1 :]
    collapsed = "/" + cur.lstrip("/")
    norm = posixpath.normpath(collapsed)
    return cur if (collapsed.startswith(f"{root_str}/") or norm.startswith(f"{root_str}/")) else None


def _match_relative_brain_target(cur: str, root_str: str) -> str | None:
    head = cur.split("/", 1)[0]
    norm_head = posixpath.normpath(cur).split("/", 1)[0]
    if head in _BRAIN_SCRIPT_DIRS or norm_head in _BRAIN_SCRIPT_DIRS:
        return cur
    segs = cur.split("/")
    if root_str and ("." in segs or ".." in segs):
        joined = posixpath.normpath(posixpath.join(root_str, cur))
        if joined == root_str or joined.startswith(f"{root_str}/"):
            return cur
    return None


def _expand_preview(tok: str, brain_root: Path | None, *, loop_name: str = "") -> tuple[str, str, str]:
    """Expand `{{brain}}`, `{{loop}}`, and `{{state}}` placeholders once, returning `(expanded, root_str, state_dir)`."""
    root_str = brain_root.as_posix().rstrip("/") if brain_root is not None else ""
    state_dir = f"{root_str}/.bf/state/{loop_name}" if (root_str and loop_name) else ""
    cur = tok
    if root_str and "{{" in cur and "}}" in cur:
        preview = {"brain": root_str, "loop": loop_name, "state": state_dir or f"{root_str}/.bf/state/loop"}
        cur = models.PLACEHOLDER_RE.sub(lambda m: preview.get(m[1], m[0]), cur)
    return cur, root_str, state_dir


def _extract_loop_script_target(tok: str, brain_root: Path | None, *, loop_name: str = "") -> str | None:
    """Return raw brain-relative path string if `tok` targets a path inside the brain (single-pass, non-recursive)."""
    if tok in {"{{brain}}", "{{state}}"}:
        return None
    if tok.startswith("{{brain}}/"):
        return tok.removeprefix("{{brain}}/")
    if tok.startswith("{{state}}/"):
        relative(tok.removeprefix("{{state}}/"))
        return None
    cur, root_str, state_dir = _expand_preview(tok, brain_root, loop_name=loop_name)
    if root_str and cur in {root_str, state_dir or f"{root_str}/.bf/state/loop"}:
        return None
    if state_dir and (cur == state_dir or cur.startswith(f"{state_dir}/")):
        if cur != state_dir:
            relative(cur[len(state_dir) + 1 :])
        return None
    if cur.startswith("./"):
        return cur[2:]
    if cur.startswith("/"):
        return _match_absolute_brain_target(cur, root_str)
    return _match_relative_brain_target(cur, root_str) if "/" in cur else None


def _state_subpath(tok: str, brain_root: Path | None, *, loop_name: str) -> str | None:
    """Return brain-relative `.bf/state/<loop>[/...]` path when `tok` targets loop state, else `None`."""
    if not loop_name:
        return None
    if tok == "{{state}}":
        return f".bf/state/{loop_name}"
    if tok.startswith("{{state}}/"):
        sub = "/".join(relative(tok.removeprefix("{{state}}/")))
        return f".bf/state/{loop_name}/{sub}"
    cur, _, state_dir = _expand_preview(tok, brain_root, loop_name=loop_name)
    if not state_dir:
        return None
    if cur == state_dir:
        return f".bf/state/{loop_name}"
    if cur.startswith(f"{state_dir}/"):
        sub = "/".join(relative(cur[len(state_dir) + 1 :]))
        return f".bf/state/{loop_name}/{sub}"
    return None


def _check_brain_relative_arg(store: Store, raw: str, name: str) -> None:
    """Reject any brain-relative path argument containing symlinks inside `store.root` without false-positiving non-paths."""
    if (
        raw in {"", ".", ".."}
        or raw.startswith(("/", "-", "http://", "https://", "bf://", "~"))
        or "\x00" in raw
        or "\\" in raw
    ):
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


def _check_script_arg(store: Store, tok: str, name: str, *, flag_rhs: bool = False) -> None:
    if tok.startswith(("http://", "https://", "bf://", "~")):
        return
    if (state_rel := _state_subpath(tok, store.root, loop_name=name)) is not None:
        _check_brain_relative_arg(store, state_rel, name)
        return
    if (raw_rel := _extract_loop_script_target(tok, store.root, loop_name=name)) is not None:
        relative(raw_rel)
        if not (store.exists(raw_rel) or store.is_dir(raw_rel)):
            what = f"path {raw_rel} must exist" if flag_rhs else f"script {raw_rel} must be a regular file"
            raise Error(f"loops.{name}: {what} inside brain")
    else:
        _check_brain_relative_arg(store, tok, name)


def validate_loop_scripts(store: Store, argv: Sequence[str], name: str) -> None:
    """Verify every brain-relative or `{{brain}}/...` script path in `argv` has no `.`/`..` segments and exists via `O_NOFOLLOW`."""
    if not argv:
        return
    if argv[0] != "bf" and "/" in argv[0]:
        if (state_rel := _state_subpath(argv[0], store.root, loop_name=name)) is not None:
            _check_brain_relative_arg(store, state_rel, name)
            if not store.exists(state_rel):
                raise Error(f"loops.{name}: script {state_rel} must be a regular file inside brain")
        elif (raw0 := _extract_loop_script_target(argv[0], store.root, loop_name=name)) is not None:
            relative(raw0)
            if not store.exists(raw0):
                raise Error(f"loops.{name}: script {raw0} must be a regular file inside brain")
        elif not Path(argv[0]).is_absolute():
            cleaned = argv[0].removeprefix("./")
            relative(cleaned)
            if not store.exists(cleaned):
                raise Error(f"loops.{name}: command {argv[0]} must be a regular file inside brain")
    for tok in argv[1:]:
        if tok.startswith("-"):
            if "=" in tok:
                _check_script_arg(store, tok.split("=", 1)[1], name, flag_rhs=True)
            continue
        _check_script_arg(store, tok, name)


def _safe_python_executable() -> str:
    found = shutil.which("python3")
    if found and Path(found).is_absolute():
        return found
    return sys.executable


def resolve_convention_argv(store: Store, loop_name: str) -> tuple[str, ...]:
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
        return (_safe_python_executable(), cand)
    raise Error(f"loops.{loop_name}: {cand} is not executable; run chmod +x {cand}")
