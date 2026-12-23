"""Contract tests for native AI coding harness plugin manifests."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_json(rel: str) -> dict[str, Any]:
    path = REPO_ROOT / rel
    assert path.is_file(), f"missing plugin manifest: {rel}"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def test_plugin_manifests_valid_and_point_to_packaged_skill() -> None:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    expected_repo = pyproject["project"]["urls"]["Repository"]
    expected_version = pyproject["project"]["version"]
    assert (REPO_ROOT / "skills" / "bf" / "SKILL.md").is_file()

    agy = _load_json(".antigravity-plugin/plugin.json")
    assert agy["name"] == "bf"
    assert agy["version"] == expected_version
    assert agy["repository"] == expected_repo
    assert agy["license"] == "MIT"

    claude_mkt = _load_json(".claude-plugin/marketplace.json")
    assert claude_mkt["name"] == "brain-framework"
    assert claude_mkt["plugins"][0]["name"] == "bf"
    assert claude_mkt["plugins"][0]["version"] == expected_version
    assert (REPO_ROOT / claude_mkt["plugins"][0]["source"]).resolve() == (REPO_ROOT / "skills").resolve()

    claude_plg = _load_json("skills/.claude-plugin/plugin.json")
    assert claude_plg["name"] == "bf"
    assert claude_plg["version"] == expected_version
    assert (REPO_ROOT / "skills" / claude_plg["skills"] / "bf" / "SKILL.md").is_file()

    agents_mkt = _load_json(".agents/plugins/marketplace.json")
    assert agents_mkt["name"] == "brain-framework"
    assert agents_mkt["plugins"][0]["name"] == "bf"
    assert (REPO_ROOT / agents_mkt["plugins"][0]["source"]["path"]).resolve() == (REPO_ROOT / "skills").resolve()

    codex_plg = _load_json("skills/.codex-plugin/plugin.json")
    assert codex_plg["name"] == "bf"
    assert codex_plg["version"] == expected_version
    assert (REPO_ROOT / "skills" / codex_plg["skills"] / "bf" / "SKILL.md").is_file()
