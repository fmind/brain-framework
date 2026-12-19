"""Install both release artifacts with locked dependencies and exercise the public CLI.

With --unlocked, resolve the newest dependencies the package allows, as `uv tool install` does for users; this needs
network access and runs weekly in the security workflow.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
UV = shutil.which("uv")

_METADATA_CHECK = """
from importlib.metadata import distribution
from pathlib import Path
from typing import get_args
import bf
from bf.schemas import Kind, document

assert get_args(Kind) == ("bf", "record")
for kind, title in [("bf", "Config"), ("record", "Record")]:
    assert document(kind)["title"] == title
installed = distribution("brain-framework")
assert installed.metadata["Name"] == "brain-framework"
assert installed.version == bf.__version__
assert [(entry.name, entry.value) for entry in installed.entry_points] == [("bf", "bf:main")]
assert Path(bf.__file__).resolve().is_relative_to(Path.cwd())
"""


def run(
    *args: str, cwd: Path, env: dict[str, str], capture: bool = False, input_text: str | None = None, timeout: int = 180
) -> str:
    result = subprocess.run(  # noqa: S603
        args,
        cwd=cwd,
        env=env,
        input=input_text,
        check=True,
        timeout=timeout,
        text=True,
        stdout=subprocess.PIPE if capture else None,
    )
    return result.stdout or ""


def _install_artifact(
    uv_bin: str, artifact: Path, home: Path, venv: Path, env: dict[str, str], *, python_ver: str, unlocked: bool
) -> tuple[str, str]:
    run(uv_bin, "venv", "--python", python_ver, str(venv), cwd=home, env=env)
    python = str(venv / "bin/python")
    if unlocked:
        run(
            uv_bin,
            "pip",
            "install",
            "--preview-features",
            "malware-check",
            "--python",
            python,
            str(artifact),
            cwd=home,
            env={**env, "UV_MALWARE_CHECK": "1"},
            timeout=600,
        )
    else:
        run(
            uv_bin,
            "sync",
            "--project",
            str(ROOT),
            "--locked",
            "--offline",
            "--no-dev",
            "--no-install-project",
            "--active",
            cwd=home,
            env=env,
        )
        run(uv_bin, "pip", "install", "--offline", "--no-deps", "--python", python, str(artifact), cwd=home, env=env)
    run(uv_bin, "pip", "check", "--python", python, cwd=home, env=env)
    run(python, "-I", "-c", _METADATA_CHECK, cwd=home, env=env)
    return python, str(venv / "bin/bf")


def _verify_installed_cli(artifact: Path, bf: str, python: str, home: Path, brain: Path, env: dict[str, str]) -> None:
    def check(cond: object, msg: str) -> None:
        if not cond:
            raise SystemExit(f"{artifact.name}: {msg}")

    def bf_text(*args: str, cwd: Path = brain, input_text: str | None = None) -> str:
        return run(bf, *args, cwd=cwd, env=env, capture=True, input_text=input_text)

    def bf_json(*args: str, cwd: Path = brain, input_text: str | None = None) -> dict[str, Any]:
        return dict(json.loads(bf_text(*args, cwd=cwd, input_text=input_text)))

    run(bf, "--help", cwd=home, env=env)
    mod_ver = run(python, "-I", "-c", "import bf; print(bf.__version__)", cwd=home, env=env, capture=True).strip()
    check(bf_text("--version", cwd=home).strip() == mod_ver, "bf --version mismatch")

    init_reply = bf_json("init", str(brain), cwd=home)
    check(init_reply.get("ok") and init_reply.get("brain") == "brain", f"unexpected bf init reply: {init_reply}")
    starter_yaml = (brain / "bf.yaml").read_text()
    check("version: 21" in starter_yaml and "loops:" in starter_yaml, f"unexpected starter bf.yaml: {starter_yaml}")
    for req in ("schemas/concepts.json", "schemas/projects.json", "schemas/actions.json"):
        check((brain / req).is_file(), f"missing starter schema {req}")
    for retired in (
        "schemas/bf.schema.json",
        "schemas/record.json",
        "schemas/usages.json",
        "schemas/evals.json",
        "skills/bf/SKILL.md",
    ):
        check(not (brain / retired).exists(), f"unexpected retired starter file {retired}")
    check(bf_json("schema", "bf", cwd=home).get("title") == "Config", "unexpected bf schema bf reply")

    # Verify optional domain schemas (no schemas/workspace.json).
    sample = json.dumps(
        [
            {
                "id": "brief",
                "title": "Launch brief",
                "type": "doc",
                "text": "Explain who the product helps before signup.",
                "created": "2026-09-20T09:00:00Z",
                "updated": "2026-09-20T09:00:00Z",
            }
        ]
    )
    ingest_reply = bf_json("ingest", "workspace", input_text=sample)
    check(
        ingest_reply.get("ok") and ingest_reply.get("added") == 1 and ingest_reply.get("records") == 1,
        f"unexpected bf ingest reply: {ingest_reply}",
    )
    status_text = bf_text("status", "--format", "text")
    check("HEALTHY" in status_text and "memories=1" in status_text, f"unexpected status --format text: {status_text}")

    (brain / "projects/package.md").write_text(
        "---\ntype: project\nstatus: active\ncreated: 2026-09-25\nupdated: 2026-09-25\n"
        "links:\n  - { to: workspace:brief, rel: cites }\n---\n# Package check\n\n"
        "## Next {#next owner=alice}\n\n"
        "See [brief](workspace:brief) and [welcome](../concepts/welcome.md#conventions).\n\n"
        "- [ ] Inspect the compiled note record.\n"
    )
    check(bf_json("build", "--dry-run").get("dry_run"), "build --dry-run failed")
    check(not bf_json("build").get("problems"), "build reported problems")
    check_reply = bf_json("check")
    check(check_reply.get("ok") and check_reply.get("scope") == "all", f"check failed: {check_reply}")
    check_notes = bf_json("check", "--only", "notes")
    check(check_notes.get("ok") and check_notes.get("scope") == "notes", f"check --only notes failed: {check_notes}")
    check("[OK]" in bf_text("check", "--format", "text"), "check text missing [OK]")
    check(bf_json("review").get("total_tasks_open") == 1, "review task count mismatch")
    check("Review:" in bf_text("review", "--format", "text"), "review text missing header")
    check(bf_json("emit", "pkg.smoke", "--data", '{"id":"s1"}', "--dry-run").get("dry_run"), "emit --dry-run failed")
    emit_reply = bf_json("emit", "pkg.smoke", "--data", '{"id":"s1"}', "--dedupe")
    check(emit_reply.get("ok") and emit_reply.get("deduped") is False, f"emit failed: {emit_reply}")
    check(
        bf_json("emit", "pkg.smoke", "--data", '{"id":"s1"}', "--dedupe").get("deduped") is True, "emit dedupe failed"
    )
    check(bf_json("events", "--kind", "pkg.smoke").get("count") == 1, "events count mismatch")
    for cmd in (
        ("logs",),
        ("pause", "--all", "--dry-run"),
        ("resume", "--all", "--dry-run"),
        ("state", "prune", "--dry-run"),
        ("run", "--all", "--dry-run"),
    ):
        check(bf_json(*cmd).get("ok"), f"bf {' '.join(cmd)} not ok")
    check(bf_json("status", "--check").get("inside_brain"), "status --check missing inside_brain")
    q_fts = bf_json("query", "Launch brief")
    check(q_fts.get("engine") == "fts5" and q_fts.get("count", 0) >= 1, f"query fts5 failed: {q_fts}")
    q_back = bf_json("query", "--links-to", "workspace:brief")
    check(
        q_back.get("count") == 1 and q_back["items"][0].get("ref") == "projects/package.md",
        f"backlink query failed: {q_back}",
    )
    check(
        "Inspect the compiled note record" in bf_json("read", "/projects/package.md#next").get("text", ""),
        "section read failed",
    )
    check(bf_json("read", "projects/package.md", "--meta").get("kind") == "meta", "meta read failed")
    check(bf_json("read", "projects/package.md#next", "--shallow").get("shallow") is True, "shallow read failed")
    check("# Package check" in bf_text("read", "projects/package.md", "--format", "raw"), "raw read failed")
    note_reply = bf_json("read", "projects/package.md")
    check(
        note_reply.get("kind") == "note"
        and note_reply.get("path") == "projects/package.md"
        and note_reply.get("record", {}).get("kind") == "note",
        f"note read failed: {note_reply}",
    )
    note_lines = [json.loads(ln) for ln in (brain / "memories/_notes.jsonl").read_text().splitlines() if ln.strip()]
    proj = next(r for r in note_lines if r["ref"] == "projects/package.md")
    check(
        proj["kind"] == "note"
        and proj["headings"][1]["meta"] == {"owner": "alice"}
        and proj["links"][0]["to"] == "workspace:brief"
        and proj["links"][0]["meta"] == {"rel": "cites"},
        f"compiled _notes.jsonl mismatch: {proj}",
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--python", default="3.14", help="Interpreter version for the isolated environments.")
    parser.add_argument("--unlocked", action="store_true", help="Ignore uv.lock and resolve the newest dependencies.")
    args = parser.parse_args()
    if UV is None:
        raise SystemExit("uv is required")
    cache = subprocess.check_output([UV, "cache", "dir"], text=True, timeout=30).strip()  # noqa: S603
    artifacts = [
        list((ROOT / "dist").glob(pattern)) for pattern in ("brain_framework-*.whl", "brain_framework-*.tar.gz")
    ]
    if any(len(matches) != 1 for matches in artifacts):
        raise SystemExit("expected exactly one brain-framework wheel and one source distribution")
    scratch = Path(os.environ.get("XDG_CACHE_HOME", ""))
    if not scratch.is_absolute():
        scratch = Path.home() / ".cache"
    scratch.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="bf-package-", dir=scratch) as temporary:
        root = Path(temporary).resolve()
        for (artifact,) in artifacts:
            home = root / artifact.name
            home.mkdir()
            venv = home / "venv"
            env: dict[str, str] = {
                **os.environ,
                "HOME": str(home),
                "XDG_STATE_HOME": str(home / "state"),
                "XDG_CONFIG_HOME": str(home / "config"),
                "VIRTUAL_ENV": str(venv),
                "UV_LINK_MODE": "copy",
                "UV_CACHE_DIR": cache,
            }
            for unset_key in ("BF_BRAIN", "PYTHONPATH", "UV_PROJECT_ENVIRONMENT"):
                env.pop(unset_key, None)
            python, bf = _install_artifact(
                UV, artifact, home, venv, env, python_ver=args.python, unlocked=args.unlocked
            )
            brain = home / "brain"
            _verify_installed_cli(artifact, bf, python, home, brain, env)
            run(python, str(brain / "evals/smoke.py"), cwd=brain, env={**env, "PATH": f"{venv / 'bin'}:{env['PATH']}"})


if __name__ == "__main__":
    main()
