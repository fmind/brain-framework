"""Run acceptance specs, sanitize Allure metadata, scan with betterleaks, and export Markdown."""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

_METADATA_SUFFIXES = ("-result.json", "-container.json")
_TEXT_ATTACHMENT_SUFFIXES = tuple(
    f"-attachment.{ext}" for ext in ("txt", "log", "md", "csv", "yaml", "yml", "jsonl", "html", "xml", "toml")
)
_JSON_ATTACHMENT_SUFFIX = "-attachment.json"
_PYTEST_TIMEOUT_SECONDS = 600
_TOOL_TIMEOUT_SECONDS = 120
_PROBE_TIMEOUT_SECONDS = 15


@dataclass(frozen=True)
class SpecRecord:
    """Normalized acceptance spec extracted from one Allure result JSON file."""

    feature: str
    story: str
    name: str
    status: str
    severity: str
    tags: tuple[str, ...]
    links: tuple[tuple[str, str], ...]
    description: str
    parameters: tuple[tuple[str, str], ...]
    steps: tuple[tuple[str, str], ...]
    message: str


def _exit_code(returncode: int) -> int:
    return 128 - returncode if returncode < 0 else returncode


def _run_step(cmd: list[str], *, timeout: int, cwd: Path | None = None) -> int:
    try:
        return subprocess.run(cmd, check=False, cwd=cwd, stdin=subprocess.DEVNULL, timeout=timeout).returncode
    except subprocess.TimeoutExpired:
        sys.stderr.write(f"ERROR: command timed out after {timeout}s: {cmd[0]}\n")
        return 124


def _tool_works(cmd: list[str]) -> bool:
    if shutil.which(cmd[0]) is None:
        return False
    try:
        completed = subprocess.run(
            cmd,
            check=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=_PROBE_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return completed.returncode == 0


type _Scrubber = tuple[re.Pattern[str] | None, dict[str, tuple[str, str]]]


def _path_scrubber(cwd: Path, home: Path, tmp_dir: Path | None = None) -> _Scrubber:
    resolved_cwd = cwd.resolve()
    cwd_forms = [cwd, resolved_cwd]
    if (pwd := os.environ.get("PWD")) and Path(pwd).is_absolute() and Path(pwd).resolve() == resolved_cwd:
        cwd_forms.append(Path(pwd))
    tmp_root = tmp_dir or Path(tempfile.gettempdir())
    candidates: dict[str, tuple[str, str]] = {}
    for path, prefix_repl, bare_repl in (
        *((p, "", ".") for p in cwd_forms),
        (home, "~/", "~"),
        (home.resolve(), "~/", "~"),
        (tmp_root, "<tmp>/", "<tmp>"),
        (tmp_root.resolve(), "<tmp>/", "<tmp>"),
    ):
        if raw := str(path).rstrip("/"):
            candidates.setdefault(raw, (prefix_repl, bare_repl))
    if not candidates:
        return None, {}
    ordered = sorted(candidates, key=len, reverse=True)
    pat = re.compile(rf"({'|'.join(re.escape(raw) for raw in ordered)})(/|(?=$|[^A-Za-z0-9._/-]))")
    return pat, candidates


def _scrub_text(text: str, scrubber: _Scrubber) -> str:
    pat, repls = scrubber
    if pat is None:
        return text
    return pat.sub(lambda m: repls[m.group(1)][0 if m.group(2) == "/" else 1], text)


def _scrub_value(value: object, scrubber: _Scrubber) -> object:
    if isinstance(value, dict):
        return {
            (_scrub_text(k, scrubber) if isinstance(k, str) else k): _scrub_value(v, scrubber) for k, v in value.items()
        }
    if isinstance(value, list):
        return [_scrub_value(v, scrubber) for v in value]
    return _scrub_text(value, scrubber) if isinstance(value, str) else value


def _clean_param(param: object) -> object | None:
    if not isinstance(param, dict):
        return param
    mode = str(param.get("mode", "")).lower()
    if mode == "hidden":
        return None
    return {**param, "value": "***"} if mode == "masked" else param


def _sanitize_parameters(node: dict[str, object]) -> None:
    if isinstance(raw_params := node.get("parameters"), list):
        node["parameters"] = [p for raw in raw_params if (p := _clean_param(raw)) is not None]
    for child_key in ("steps", "befores", "afters"):
        if isinstance(raw_children := node.get(child_key), list):
            for child in raw_children:
                if isinstance(child, dict):
                    _sanitize_parameters(child)


def _sanitize_file(path: Path, scrubber: _Scrubber) -> None:
    is_meta = path.name.endswith(_METADATA_SUFFIXES)
    if is_meta or path.name.endswith(_JSON_ATTACHMENT_SUFFIX):
        try:
            parsed = json.loads(path.read_text(encoding="utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            if is_meta:
                raise
            return
        data = _scrub_value(parsed, scrubber)
        if is_meta:
            if isinstance(data, dict):
                if path.name.endswith("-result.json") and isinstance(data.get("labels"), list):
                    data["labels"] = [
                        lbl for lbl in data["labels"] if not (isinstance(lbl, dict) and lbl.get("name") == "host")
                    ]
                _sanitize_parameters(data)
            path.write_text(json.dumps(data), encoding="utf-8")
        elif data != parsed:
            path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    elif path.name.endswith(_TEXT_ATTACHMENT_SUFFIXES):
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            return
        path.write_text(_scrub_text(text, scrubber), encoding="utf-8")


def sanitize_results(
    results_dir: Path, *, cwd: Path | None = None, home: Path | None = None, tmp_dir: Path | None = None
) -> None:
    """Strip host labels, hidden/masked parameter secrets, and local paths from Allure results and attachments."""
    scrubber = _path_scrubber(cwd or Path.cwd(), home or Path.home(), tmp_dir=tmp_dir)
    for path in sorted(results_dir.rglob("*")):
        if path.is_file():
            _sanitize_file(path, scrubber)


def _extract_steps(raw_steps: object) -> tuple[tuple[str, str], ...]:
    if not isinstance(raw_steps, list):
        return ()
    return tuple(
        (str(step.get("status", "unknown")), name)
        for step in raw_steps
        if isinstance(step, dict) and (name := str(step.get("name", "")).strip())
    )


def _extract_parameters(raw_params: object) -> tuple[tuple[str, str], ...]:
    if not isinstance(raw_params, list):
        return ()
    return tuple(
        (str(p["name"]), str(p.get("value", "")))
        for raw in raw_params
        if isinstance(p := _clean_param(raw), dict) and p.get("name") and not p.get("excluded")
    )


def _extract_links(raw_links: object) -> tuple[tuple[str, str], ...]:
    if not isinstance(raw_links, list):
        return ()
    return tuple(
        dict.fromkeys(
            (str(lk.get("name") or url).strip(), url)
            for lk in raw_links
            if isinstance(lk, dict) and (url := str(lk.get("url") or "").strip())
        )
    )


def _first_label(labels: list[dict[str, object]], name: str, default: str = "") -> str:
    return next((str(lbl["value"]) for lbl in labels if lbl.get("name") == name and lbl.get("value")), default)


def load_specs(results_dir: Path) -> list[SpecRecord]:
    """Load and deterministically sort normalized acceptance specs from Allure result JSON files."""
    specs: list[SpecRecord] = []
    for path in sorted(results_dir.glob("*-result.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            continue
        labels = [lbl for lbl in data.get("labels", []) if isinstance(lbl, dict)]
        tags = tuple(sorted({str(lbl["value"]) for lbl in labels if lbl.get("name") == "tag" and lbl.get("value")}))
        details = data.get("statusDetails") if isinstance(data.get("statusDetails"), dict) else {}
        first_msg = str(details.get("message", "")).strip().splitlines()[0] if details.get("message") else ""
        specs.append(
            SpecRecord(
                feature=_first_label(labels, "feature", "General"),
                story=_first_label(labels, "story"),
                name=str(data.get("name") or data.get("fullName") or path.stem),
                status=str(data.get("status", "unknown")),
                severity=_first_label(labels, "severity").lower(),
                tags=tags,
                links=_extract_links(data.get("links")),
                description=str(data.get("description") or "").strip(),
                parameters=_extract_parameters(data.get("parameters")),
                steps=_extract_steps(data.get("steps")),
                message=first_msg,
            )
        )
    return sorted(specs, key=lambda item: (item.feature, item.story, item.name, item.parameters))


def render_markdown(specs: list[SpecRecord]) -> str:
    """Render deterministic Markdown acceptance specification from normalized Allure result records."""
    counts = {st: sum(1 for spec in specs if spec.status == st) for st in ("passed", "failed", "broken", "skipped")}
    lines = [
        "# Acceptance Specification",
        "",
        (
            f"Total: {len(specs)} | Passed: {counts['passed']} | Failed: {counts['failed']} "
            f"| Broken: {counts['broken']} | Skipped: {counts['skipped']}"
        ),
    ]
    current_feature: str | None = None
    current_story: str | None = None
    for spec in specs:
        if spec.feature != current_feature:
            lines.extend(["", f"## {spec.feature}"])
            current_feature, current_story = spec.feature, None
        if spec.story and spec.story != current_story:
            lines.extend(["", f"### {spec.story}"])
            current_story = spec.story
        heading_level = "####" if spec.story else "###"
        badges = [
            *(f"@{tag}" for tag in spec.tags),
            *([f"severity: {spec.severity}"] if spec.severity not in ("", "normal") else ()),
        ]
        badge_str = f" ({', '.join(badges)})" if badges else ""
        lines.extend(["", f"{heading_level} [{spec.status.upper()}] {spec.name}{badge_str}"])
        if spec.description:
            lines.extend(["", spec.description])
        if spec.links:
            fmt_links = [
                f"[{n}]({u})" if u.startswith(("http://", "https://")) else (f"{n} ({u})" if n != u else u)
                for n, u in spec.links
            ]
            lines.extend(["", f"Links: {', '.join(fmt_links)}"])
        if spec.parameters:
            lines.extend(["", f"Parameters: {', '.join(f'`{k}={v}`' for k, v in spec.parameters)}"])
        if spec.steps:
            lines.extend(["", *(f"- [{st}] {nm}" for st, nm in spec.steps)])
        if spec.message and spec.status in ("failed", "broken", "skipped"):
            lines.extend(["", f"{'Reason' if spec.status == 'skipped' else 'Error'}: {spec.message}"])
    return "\n".join(lines) + "\n"


def _check_quality_gate(specs: list[SpecRecord], *, draft: bool) -> int:
    implemented = [spec for spec in specs if "wip" not in spec.tags]
    if failing := [spec for spec in implemented if spec.status in ("failed", "broken")]:
        sys.stderr.write(f"ERROR: {len(failing)} implemented acceptance spec(s) failed or broke.\n")
        return 1
    if not draft and not implemented:
        sys.stderr.write(
            "ERROR: zero implemented (non-@wip) acceptance specs ran; pass --draft for spec-first previews.\n"
        )
        return 1
    return 0


def _parse_args(argv: list[str]) -> tuple[bool, Path, list[str]] | int:
    head, tail = (argv[:idx], argv[idx + 1 :]) if "--" in argv and (idx := argv.index("--")) >= 0 else (argv, [])
    parser = argparse.ArgumentParser(
        prog="report_acceptance.py",
        usage="%(prog)s [--draft] [--output PATH] [-- PYTEST_ARGS...]",
        description=__doc__,
        epilog="Pass --draft during spec-first authoring to allow all-@wip suites without implemented specs.",
    )
    parser.add_argument("--draft", action="store_true")
    parser.add_argument("--output", default=".cache/acceptance-spec.md")
    try:
        ns, unknown = parser.parse_known_args(head)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2
    if not ns.output:
        sys.stderr.write("ERROR: --output requires a non-empty file path.\n")
        return 2
    return bool(ns.draft), Path(ns.output), [*unknown, *tail]


def main(argv: list[str] | None = None) -> int:
    parsed = _parse_args(sys.argv[1:] if argv is None else argv)
    if isinstance(parsed, int):
        return parsed
    draft, md_output, pytest_args = parsed

    if not _tool_works(["betterleaks", "version"]):
        sys.stderr.write(
            "ERROR: 'betterleaks' CLI is unavailable or misconfigured; install betterleaks via mise and retry.\n"
        )
        return 1

    results_dir = Path(".cache/allure-results")
    if results_dir.exists():
        shutil.rmtree(results_dir)
    results_dir.parent.mkdir(parents=True, exist_ok=True)

    pytest_cmd = [
        "uv",
        "run",
        "--locked",
        "pytest",
        "-q",
        "--tb=line",
        "--allure-no-capture",
        "tests/acceptance",
        f"--alluredir={results_dir}",
    ]
    pytest_rc = _run_step([*pytest_cmd, *pytest_args], timeout=_PYTEST_TIMEOUT_SECONDS)
    if pytest_rc not in (0, 1):
        return _exit_code(pytest_rc)

    sanitize_results(results_dir)
    # Run inside results_dir so repo-level `.cache/` allowlists in .betterleaks.toml cannot skip scanning results.
    leaks_cmd = ["betterleaks", "dir", ".", "--redact=100", "--no-banner"]
    config_file = Path(".betterleaks.toml")
    if config_file.is_file():
        leaks_cmd.extend(["--config", str(config_file.resolve())])
    if leaks_rc := _exit_code(_run_step(leaks_cmd, timeout=_TOOL_TIMEOUT_SECONDS, cwd=results_dir)):
        return leaks_rc

    specs = load_specs(results_dir)
    md_output.parent.mkdir(parents=True, exist_ok=True)
    md_output.write_text(render_markdown(specs), encoding="utf-8")

    gate_rc = _check_quality_gate(specs, draft=draft)
    if (
        pytest_rc == 1
        and gate_rc == 0
        and not any("wip" in spec.tags and spec.status in ("failed", "broken") for spec in specs)
    ):
        sys.stderr.write("ERROR: pytest exited 1 without any failed/broken @wip acceptance spec.\n")
        return 1
    return gate_rc


if __name__ == "__main__":
    raise SystemExit(main())
