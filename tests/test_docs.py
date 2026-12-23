"""The documentation site's navigation and llms.txt index stay complete, local and in sync with page metadata."""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path
from typing import Any

import pytest
from tests.conftest import ROOT

DOCS = ROOT / "docs"
PROJECT = tomllib.loads((ROOT / "zensical.toml").read_text())["project"]


def pages(entries: list[Any]) -> list[str]:
    """Nav targets in reading order; groups are flattened."""
    found: list[str] = []
    for entry in entries:
        for target in entry.values():
            found.extend(pages(target) if isinstance(target, list) else [str(target)])
    return found


def description(page: str) -> str:
    match = re.search(r'^description: "?(.*?)"?$', (DOCS / page).read_text(), re.MULTILINE)
    assert match, f"{page} has no description"
    return str(match[1])


def test_nav_lists_every_page_once_and_only_site_pages() -> None:
    nav = pages(PROJECT["nav"])
    assert len(nav) == len(set(nav))
    # External URLs render like site pages, with no outbound marker; the header and footer own them.
    assert all(not page.startswith(("http:", "https:")) for page in nav)
    assert sorted(nav) == sorted(str(path.relative_to(DOCS)) for path in DOCS.rglob("*.md"))


def test_llms_index_lists_every_guide_in_nav_order_with_its_description() -> None:
    sections = PROJECT["plugins"]["llmstxt"]["sections"]
    listed = [entry for entries in sections.values() for entry in entries]
    non_guides = {"license.md"}
    guides = [page for page in pages(PROJECT["nav"]) if page not in non_guides]
    assert [next(iter(entry)) for entry in listed] == guides
    assert [next(iter(entry.values())) for entry in listed] == [description(page) for page in guides]


def test_docs_repo_links_resolve_to_this_checkout() -> None:
    repo_link = re.compile(
        r"https://(?:github\.com/fmind/brain-framework/(?:blob|tree)/main|raw\.githubusercontent\.com/fmind/brain-framework/main)/([^\s)\"'`#?]+)"
    )
    for page in sorted(DOCS.rglob("*.md")):
        for match in repo_link.finditer(page.read_text()):
            rel = match.group(1).rstrip(".,;:")
            assert (ROOT / rel).exists(), f"{page.relative_to(ROOT)}: broken repo link {match.group(0)}"


def test_report_acceptance_scrub_and_rc1_fail_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`report_acceptance.py` scrubs tmpdir, dict keys, and container params, and fails on rc=1 without @wip failures."""
    from tests.acceptance import report_acceptance as ra

    res_dir = tmp_path / "allure-results"
    res_dir.mkdir()
    fake_tmp = tmp_path / "fake-tmp"
    (res_dir / "1-container.json").write_text(
        json.dumps(
            {
                "befores": [
                    {
                        "name": f"setup {fake_tmp}/pytest-of-alice/brain",
                        "parameters": [
                            {"name": "secret", "value": "topsecret", "mode": "hidden"},
                            {"name": "token", "value": "tok123", "mode": "masked"},
                        ],
                    }
                ],
                f"{fake_tmp}/key": f"{fake_tmp}/val",
            }
        ),
        encoding="utf-8",
    )
    (res_dir / "1-attachment.jsonl").write_text(f'{{"p":"{fake_tmp}/x"}}\n', encoding="utf-8")
    ra.sanitize_results(res_dir, cwd=tmp_path / "repo", home=tmp_path / "home", tmp_dir=fake_tmp)
    cleaned = json.loads((res_dir / "1-container.json").read_text(encoding="utf-8"))
    dumped = json.dumps(cleaned)
    assert "topsecret" not in dumped
    assert "tok123" not in dumped
    assert str(fake_tmp) not in dumped
    assert "<tmp>/key" in cleaned
    assert "<tmp>/x" in (res_dir / "1-attachment.jsonl").read_text(encoding="utf-8")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(ra, "_tool_works", lambda _cmd: True)

    def _fake_step(cmd: list[str], **_kw: Any) -> int:
        if cmd[0] == "uv":
            rdir = tmp_path / ".cache" / "allure-results"
            rdir.mkdir(parents=True, exist_ok=True)
            (rdir / "1-result.json").write_text(
                json.dumps(
                    {"name": "Passing spec", "status": "passed", "labels": [{"name": "feature", "value": "CLI"}]}
                ),
                encoding="utf-8",
            )
            return 1
        return 0

    monkeypatch.setattr(ra, "_run_step", _fake_step)
    assert ra.main([]) == 1
