"""Black-box acceptance specs for explicit links, normalization, cross-brain boundaries, and validation."""

from __future__ import annotations

import json
from pathlib import Path

import allure
import pytest
from tests.acceptance.harness import BfCli, read_jsonl, tree_snapshot, write_note

pytestmark = allure.feature("Refs")


@allure.story("Explicit normalized links")
class TestNormalizedLinks:
    @allure.title("Link metadata form '{form}' normalizes identically in compiled notes")
    @pytest.mark.parametrize(
        ("form", "frontmatter_links", "body_line"),
        [
            ("prose-attr", "", "See [Brief](workspace:brief){rel=cites}.\n"),
            ("frontmatter-query", "links:\n  - workspace:brief?rel=cites\n", "Summary.\n"),
            ("frontmatter-object", "links:\n  - { to: 'workspace:brief', meta: { rel: cites } }\n", "Summary.\n"),
        ],
    )
    def test_three_metadata_forms_normalize_identically(
        self,
        bf_cli: BfCli,
        fresh_brain: Path,
        form: str,
        frontmatter_links: str,
        body_line: str,
    ) -> None:
        """All three link metadata forms (`{rel=...}`, `?rel=...`, `{to, meta}`) MUST normalize to the same edge shape."""
        rec = json.dumps({"id": "brief", "title": "Website brief", "text": "One page."})
        bf_cli.ok("ingest", "workspace", stdin=rec, brain=fresh_brain)
        write_note(
            fresh_brain,
            "projects/launch.md",
            f"# Launch\n\n## Decision {{#decision}}\n\n{body_line}",
            ntype="project",
            status="active",
            extra_fm=frontmatter_links,
        )
        bf_cli.ok("build", brain=fresh_brain)

        notes = {row["ref"]: row for row in read_jsonl(fresh_brain / "memories" / "_notes.jsonl")}
        links = notes["projects/launch.md"]["links"]
        assert len(links) == 1
        edge = links[0]
        assert edge["to"] == "workspace:brief"
        assert edge["kind"] == "record"
        assert edge["meta"] == {"rel": "cites"}
        if form == "prose-attr":
            assert edge["section"] == "decision"

    @allure.title(
        "Unmarked inline prose note and URL links default to lateral rel=related-to while record links stay evidence"
    )
    def test_unmarked_prose_non_record_links_default_to_related_to(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """Unmarked inline prose links to notes and URLs MUST default to `rel=related-to` while memory record links stay unmarked."""
        rec = json.dumps({"id": "brief", "title": "Website brief", "text": "One page."})
        bf_cli.ok("ingest", "workspace", stdin=rec, brain=fresh_brain)
        write_note(
            fresh_brain,
            "projects/nav.md",
            "# Nav\n\nSee [Welcome](../concepts/welcome.md), [Docs](https://example.test/docs), and [Brief](workspace:brief).\n",
            ntype="project",
            status="active",
        )
        bf_cli.ok("build", brain=fresh_brain)

        notes = {row["ref"]: row for row in read_jsonl(fresh_brain / "memories" / "_notes.jsonl")}
        by_to = {lk["to"]: lk for lk in notes["projects/nav.md"]["links"]}
        assert by_to["concepts/welcome.md"]["meta"] == {"rel": "related-to"}
        assert by_to["https://example.test/docs"]["meta"] == {"rel": "related-to"}
        assert "meta" not in by_to["workspace:brief"]


@allure.story("Link confinement and cross-brain trust boundary")
class TestLinkConfinement:
    @allure.severity(allure.severity_level.CRITICAL)
    @allure.title("Undeclared cross-brain bf:// host is blocked with exit 2")
    def test_undeclared_cross_brain_host_blocked(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """Cross-brain `bf://<host>/...` access MUST require explicit declaration in `bf.yaml` `brains:`."""
        before = tree_snapshot(fresh_brain)
        res = bf_cli.run("read", "bf://unknown/concepts/welcome.md", brain=fresh_brain)
        assert res.returncode == 2
        assert tree_snapshot(fresh_brain) == before

    @allure.severity(allure.severity_level.CRITICAL)
    @allure.title("Same-brain tracked file link passes while private log path fails check")
    def test_tracked_file_allowed_while_private_path_blocked(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """Same-brain notes may link non-private tracked files (`evals/smoke.py`) but MUST fail on `logs/`."""
        write_note(fresh_brain, "concepts/ok-link.md", "# Ok link\n\nSee [Smoke](../evals/smoke.py).\n")
        bf_cli.ok("build", brain=fresh_brain)
        bf_cli.ok("check", brain=fresh_brain)

        write_note(fresh_brain, "concepts/bad-link.md", "# Bad link\n\nSee [Private log](../logs/demo.jsonl).\n")
        assert bf_cli.run("build", brain=fresh_brain).returncode == 1
        assert bf_cli.run("check", brain=fresh_brain).returncode == 1


@allure.story("Read-only link and anchor validation")
class TestLinkAnchorValidation:
    @allure.title("Broken heading anchor fails bf check without mutating disk")
    def test_broken_heading_anchor_fails_check(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """`bf check` MUST fail with exit `1` on broken `#anchor` links without modifying any files."""
        write_note(
            fresh_brain,
            "projects/broken-anchor.md",
            "# Broken anchor\n\nSee [Missing](../concepts/welcome.md#missing-anchor).\n",
            ntype="project",
            status="active",
        )
        bf_cli.ok("build", brain=fresh_brain)
        before = tree_snapshot(fresh_brain)

        with allure.step("Run read-only bf check against broken heading anchor"):
            res = bf_cli.run("check", brain=fresh_brain)

        assert res.returncode == 1
        assert any("missing-anchor" in p for p in res.json()["problems"])
        assert tree_snapshot(fresh_brain) == before
