"""Tests for CI/CD release guards (`scripts/verify-release-tag.sh`) and workflow hygiene."""

from __future__ import annotations

import os
import re
import shlex
import subprocess
from pathlib import Path

import pytest
import yaml
from tests.conftest import ROOT

VERIFY_RELEASE_TAG = ROOT / "scripts" / "verify-release-tag.sh"


def test_every_workflow_pins_the_same_shared_actions() -> None:
    # Keep CI, CD, and security pinned to one jdx/mise-action SHA so mise setup matches across jobs.
    refs = {
        match.group(1)
        for path in (ROOT / ".github/workflows").glob("*.yml")
        for match in re.finditer(r"uses:\s+jdx/mise-action@([0-9a-f]{40})\b", path.read_text())
    }
    assert len(refs) == 1, refs


def test_workflow_pipelines_fail_when_any_command_fails() -> None:
    # Default GitHub shell omits pipefail, masking mid-pipeline errors like jq failures.
    for path in (ROOT / ".github/workflows").glob("*.yml"):
        workflow = yaml.safe_load(path.read_text())
        wf_shell = workflow.get("defaults", {}).get("run", {}).get("shell")
        for job in workflow["jobs"].values():
            job_shell = job.get("defaults", {}).get("run", {}).get("shell") or wf_shell
            for step in job.get("steps", []):
                # shlex reads bash's `|&` as one token.
                if {"|", "|&"} & set(shlex.shlex(step.get("run", ""), posix=True, punctuation_chars=True)):
                    assert (step.get("shell") or job_shell) == "bash", f"{path.name}: {step['name']}"


# Fake GitHub API returning tab-separated FAKE_* fixtures.
TAG_GH = """#!/bin/sh
case "$2" in
  */git/ref/tags/*) printf '%s\\n' "$FAKE_REF" ;;
  */git/tags/*) printf '%s\\n' "$FAKE_TAG" ;;
  */git/ref/heads/main) printf '%s\\n' "$FAKE_MAIN" ;;
  */compare/*) printf '%s\\n' "$FAKE_COMPARE" ;;
  *) echo "unexpected gh $*" >&2; exit 64 ;;
esac
"""
COMMIT, OTHER = "a" * 40, "b" * 40


def verify_release_tag(tmp_path: Path, **fake: str) -> subprocess.CompletedProcess[str]:
    (tmp_path / "gh").write_text(TAG_GH)
    (tmp_path / "gh").chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
        "GITHUB_REF_NAME": "v1.2.3",
        "GITHUB_REPOSITORY": "owner/repo",
        "GITHUB_SHA": COMMIT,
        "FAKE_REF": f"commit\t{COMMIT}",
        "FAKE_MAIN": f"commit\t{COMMIT}",
        **fake,
    }
    return subprocess.run(  # noqa: S603 - the repository's own release guard against a fake API
        [str(VERIFY_RELEASE_TAG)], env=env, capture_output=True, text=True, timeout=30, check=False
    )


@pytest.mark.parametrize(
    "fake",
    [
        {},
        {"FAKE_REF": f"tag\t{OTHER}", "FAKE_TAG": f"commit\t{COMMIT}"},
        # Allow main to advance after tagging so reruns stay valid.
        {"FAKE_MAIN": f"commit\t{OTHER}", "FAKE_COMPARE": "ahead"},
    ],
    ids=["lightweight", "annotated", "main-advanced"],
)
def test_verify_release_tag_accepts_the_workflow_commit_on_main(tmp_path: Path, fake: dict[str, str]) -> None:
    result = verify_release_tag(tmp_path, **fake)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    ("fake", "message"),
    [
        ({"FAKE_REF": f"commit\t{OTHER}"}, f"does not resolve to workflow commit {COMMIT}"),
        ({"FAKE_REF": f"tag\t{OTHER}", "FAKE_TAG": f"tree\t{COMMIT}"}, "unsupported object type tree"),
        # Reject tags on unmerged branches.
        ({"FAKE_MAIN": f"commit\t{OTHER}", "FAKE_COMPARE": "diverged"}, "is not contained in current main"),
    ],
)
def test_verify_release_tag_refuses_any_other_commit(tmp_path: Path, fake: dict[str, str], message: str) -> None:
    result = verify_release_tag(tmp_path, **fake)
    assert (result.returncode, message in result.stderr) == (1, True), result.stderr
