"""Black-box CLI harness for living acceptance specs (zero internal bf.* imports)."""

from __future__ import annotations

import hashlib
import json
import os
import select
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

BF_BIN = Path(sys.executable).parent / "bf"
REPO_ROOT = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class CliResult:
    """Captured output of a single black-box `bf` CLI invocation."""

    returncode: int
    stdout: str
    stderr: str

    def json(self) -> dict[str, Any]:
        """Parse a single JSON object emitted on stdout."""
        data = json.loads(self.stdout)
        assert isinstance(data, dict), f"expected JSON object, got {type(data).__name__}: {self.stdout!r}"
        return data

    def jsonl(self) -> list[dict[str, Any]]:
        """Parse non-empty newline-delimited JSON objects emitted on stdout."""
        rows = [json.loads(line) for line in self.stdout.split("\n") if line.strip()]
        assert all(isinstance(row, dict) for row in rows), f"expected JSONL objects: {self.stdout!r}"
        return rows


@dataclass
class SpawnedProcess:
    """Long-running `bf` subprocess with unbuffered binary `stdout` and carried line buffer (zero select/buffer races)."""

    popen: subprocess.Popen[bytes]
    buf: bytearray = field(default_factory=bytearray)
    eof: bool = False

    def poll(self) -> int | None:
        return self.popen.poll()

    def send_signal(self, sig: int) -> None:
        self.popen.send_signal(sig)

    def read_line(self, *, timeout: float = 10.0) -> str | None:
        """Read one LF-terminated UTF-8 line from `stdout` using `os.read` + carried buffer; return `None` on EOF."""
        assert self.popen.stdout is not None
        fd = self.popen.stdout.fileno()
        deadline = time.monotonic() + timeout
        while True:
            if (nl := self.buf.find(b"\n")) != -1:
                raw = bytes(self.buf[: nl + 1])
                del self.buf[: nl + 1]
                return raw.decode("utf-8", errors="replace")
            if self.eof:
                if self.buf:
                    raw = bytes(self.buf)
                    self.buf.clear()
                    return raw.decode("utf-8", errors="replace")
                return None
            if (remaining := deadline - time.monotonic()) <= 0:
                raise TimeoutError(f"timed out after {timeout:.1f}s waiting for stdout line (rc={self.popen.poll()})")
            ready, _, _ = select.select([fd], [], [], min(remaining, 0.2))
            if not ready:
                if self.popen.poll() is not None:
                    # Drain any remaining unread pipe bytes before declaring EOF.
                    ready_final, _, _ = select.select([fd], [], [], 0.0)
                    if not ready_final:
                        self.eof = True
                continue
            chunk = os.read(fd, 65536)
            if not chunk:
                self.eof = True
            else:
                self.buf.extend(chunk)


class BfCli:
    """Black-box runner for the installed `bf` CLI binary."""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path

    def _build_env(self, extra: Mapping[str, str] | None, *, replace_env: bool) -> dict[str, str]:
        if replace_env:
            return dict(extra or {})
        env = dict(os.environ)
        env.pop("BF_BRAIN", None)
        env.setdefault("NO_COLOR", "1")
        env["TZ"] = "UTC"
        if extra:
            for key, value in extra.items():
                if value == "":
                    env.pop(key, None)
                else:
                    env[key] = value
        return env

    def run(
        self,
        *args: str,
        brain: Path | None = None,
        cwd: Path | None = None,
        stdin: str | bytes | None = None,
        env: Mapping[str, str] | None = None,
        replace_env: bool = False,
        timeout: float = 30.0,
    ) -> CliResult:
        """Invoke `bf` as an isolated subprocess and return exit code, stdout, and stderr."""
        cmd = [str(BF_BIN), *(["--brain", str(brain)] if brain is not None else []), *args]
        input_text = stdin.decode("utf-8") if isinstance(stdin, bytes) else stdin
        completed = subprocess.run(
            cmd,
            cwd=cwd or self.tmp_path,
            env=self._build_env(env, replace_env=replace_env),
            input=input_text,
            stdin=None if input_text is not None else subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return CliResult(returncode=completed.returncode, stdout=completed.stdout, stderr=completed.stderr)

    def spawn(
        self,
        *args: str,
        brain: Path | None = None,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
    ) -> SpawnedProcess:
        """Spawn a long-running `bf` command (such as `bf watch`) with unbuffered binary pipes in its own session."""
        cmd = [str(BF_BIN), *(["--brain", str(brain)] if brain is not None else []), *args]
        popen = subprocess.Popen(
            cmd,
            cwd=cwd or self.tmp_path,
            env=self._build_env(env, replace_env=False),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
            start_new_session=True,
        )
        return SpawnedProcess(popen=popen)

    def init(self, name: str = "demo", *, dirname: str = "brain") -> Path:
        """Initialize a fresh brain strictly via `bf init` and return its root path."""
        target = self.tmp_path / dirname
        self.ok("init", str(target), "--name", name)
        return target

    def ok(
        self,
        *args: str,
        brain: Path | None = None,
        cwd: Path | None = None,
        stdin: str | bytes | None = None,
        env: Mapping[str, str] | None = None,
        replace_env: bool = False,
        timeout: float = 30.0,
    ) -> CliResult:
        """Run `bf` and assert exit code `0`, returning the `CliResult`."""
        res = self.run(*args, brain=brain, cwd=cwd, stdin=stdin, env=env, replace_env=replace_env, timeout=timeout)
        assert res.returncode == 0, res.stderr
        return res

    def ok_json(
        self,
        *args: str,
        brain: Path | None = None,
        cwd: Path | None = None,
        stdin: str | bytes | None = None,
        env: Mapping[str, str] | None = None,
        replace_env: bool = False,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        """Run `bf`, assert exit code `0`, and return parsed JSON stdout."""
        return self.ok(
            *args, brain=brain, cwd=cwd, stdin=stdin, env=env, replace_env=replace_env, timeout=timeout
        ).json()


def tree_snapshot(root: Path) -> dict[str, tuple[int, str]]:
    """Capture a read-only digest of every entry under `root` to prove zero disk mutations."""
    snapshot: dict[str, tuple[int, str]] = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        filenames.sort()
        base = Path(dirpath)
        for name in [*dirnames, *filenames]:
            entry = base / name
            rel = str(entry.relative_to(root))
            st = entry.lstat()
            mode = stat.S_IMODE(st.st_mode)
            if stat.S_ISLNK(st.st_mode):
                snapshot[rel] = (mode, f"symlink:{entry.readlink()}")
            elif stat.S_ISDIR(st.st_mode):
                snapshot[rel] = (mode, "dir")
            else:
                digest = hashlib.sha256(entry.read_bytes()).hexdigest()
                snapshot[rel] = (mode, f"file:{digest}")
    return snapshot


def write_text(root: Path, rel: str, content: str, *, mode: int | None = None) -> Path:
    """Write a UTF-8 file relative to `root`, creating parent directories as needed."""
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    if mode is not None:
        path.chmod(mode)
    return path


def write_bf_yaml(root: Path, body: str, *, name: str = "demo") -> Path:
    """Write `bf.yaml` (`version: 21`, `timezone: UTC`) plus `body`."""
    return write_text(root, "bf.yaml", f"version: 21\nname: {name}\ntimezone: UTC\n{body}")


def py_run(code: str, *extra: str) -> str:
    """Render a YAML flow-sequence `run:` command invoking `sys.executable -c <code> [*extra]`."""
    return json.dumps([sys.executable, "-c", code, *extra])


def write_state(root: Path, loop: str, doc: Mapping[str, Any] | str) -> Path:
    """Write `.bf/state/<loop>.json` with `0700` dir and `0600` file permissions."""
    state_dir = root / ".bf" / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    state_dir.chmod(0o700)
    raw = doc if isinstance(doc, str) else json.dumps(doc)
    return write_text(root, f".bf/state/{loop}.json", raw, mode=0o600)


def write_note(
    root: Path,
    rel: str,
    body: str,
    *,
    ntype: str = "concept",
    status: str = "stable",
    created: str = "2026-11-15",
    updated: str = "2026-11-15",
    extra_fm: str = "",
) -> Path:
    """Write a frontmatter Markdown note relative to `root`."""
    fm = f"---\ntype: {ntype}\nstatus: {status}\ncreated: {created}\nupdated: {updated}\n{extra_fm}---\n\n"
    return write_text(root, rel, fm + body)


def wait_until(pred: Callable[[], object], *, timeout: float = 5.0, step: float = 0.05) -> bool:
    """Poll `pred()` until truthy or `timeout` seconds elapse."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(step)
    return bool(pred())


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    """Read newline-delimited JSON objects from a file."""
    return [json.loads(line) for line in path.read_text(encoding="utf-8").split("\n") if line.strip()]


def wait_for_jsonl_event(
    proc: SpawnedProcess,
    predicate: Callable[[dict[str, Any]], bool],
    *,
    timeout: float = 10.0,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Read JSONL lines from `proc` until `predicate(event)` holds or timeout expires."""
    seen: list[dict[str, Any]] = []
    deadline = time.monotonic() + timeout
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            line = proc.read_line(timeout=remaining)
        except TimeoutError:
            break
        if line is None:
            break
        stripped = line.strip()
        if not stripped:
            continue
        event = json.loads(stripped)
        assert isinstance(event, dict), f"expected JSON object line, got: {stripped!r}"
        seen.append(event)
        if predicate(event):
            return event, seen
    stderr_text = ""
    if proc.poll() is not None and proc.popen.stderr is not None:
        stderr_text = proc.popen.stderr.read().decode("utf-8", errors="replace")
    raise AssertionError(f"timed out waiting for watch event (rc={proc.poll()}, seen={seen!r}, stderr={stderr_text!r})")


def stop_process(proc: SpawnedProcess, *, sig: int = signal.SIGTERM, timeout: float = 10.0) -> int:
    """Send `sig` to `proc` if still running, wait for exit, close pipes, and return its exit code."""
    popen = proc.popen
    try:
        if popen.poll() is None:
            popen.send_signal(sig)
        try:
            return popen.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            popen.kill()
            return popen.wait(timeout=5.0)
    finally:
        for stream in (popen.stdout, popen.stderr):
            if stream is not None and not stream.closed:
                stream.close()
