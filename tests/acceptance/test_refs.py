"""Black-box acceptance specs for explicit links, normalization, cross-brain boundaries, and validation."""

from __future__ import annotations

import json
from pathlib import Path

import allure
import pytest
from tests.acceptance.harness import BfCli, read_jsonl, tree_snapshot, write_bf_yaml, write_note, write_text

pytestmark = allure.feature("Refs")


@allure.story("Explicit normalized links")
class TestNormalizedLinks:
    @allure.title("Link metadata form '{form}' normalizes identically in compiled notes")
    @pytest.mark.parametrize(
        ("form", "frontmatter_links", "body_line"),
        [
            ("frontmatter-rel", "links:\n  - { to: 'workspace:brief', rel: cites }\n", "Summary.\n"),
            ("frontmatter-meta", "links:\n  - { to: 'workspace:brief', meta: { rel: cites } }\n", "Summary.\n"),
        ],
    )
    def test_metadata_forms_normalize_identically(
        self,
        bf_cli: BfCli,
        fresh_brain: Path,
        form: str,
        frontmatter_links: str,
        body_line: str,
    ) -> None:
        """Frontmatter `{to, rel}` and `{to, meta}` forms MUST normalize to the same edge shape without `?rel=`."""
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
        assert form in {"frontmatter-rel", "frontmatter-meta"}

    @allure.title("OKF bundle-root leading-slash path normalizes in frontmatter links")
    def test_bundle_root_slash_path_in_frontmatter(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """Frontmatter `links:` MUST accept OKF v0.3 leading-slash bundle-root paths with `#anchor`."""
        write_note(
            fresh_brain,
            "projects/slash.md",
            "# Slash\n\nSummary.\n",
            ntype="project",
            status="active",
            extra_fm="links:\n  - { to: '/concepts/welcome.md#conventions', rel: follows }\n",
        )
        bf_cli.ok("build", brain=fresh_brain)
        bf_cli.ok("check", "--strict", brain=fresh_brain)

        notes = {row["ref"]: row for row in read_jsonl(fresh_brain / "memories" / "_notes.jsonl")}
        assert notes["projects/slash.md"]["links"] == [
            {
                "to": "concepts/welcome.md",
                "kind": "note",
                "anchor": "conventions",
                "meta": {"rel": "follows"},
            }
        ]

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

    @allure.title("Legacy bf://, inline {rel=...}, ?rel=..., and non-relative prose paths fail closed")
    @pytest.mark.parametrize(
        ("label", "body"),
        [
            ("bf-uri", "See [W](bf:///concepts/welcome.md).\n"),
            ("inline-attr", "See [W](../concepts/welcome.md){rel=cites}.\n"),
            ("query-note", "See [W](../concepts/welcome.md?rel=cites).\n"),
            ("query-record", "See [B](workspace:brief?rel=cites).\n"),
            ("leading-slash-prose", "See [W](/concepts/welcome.md).\n"),
            ("unprefixed-root-prose", "See [W](concepts/welcome.md).\n"),
        ],
    )
    def test_retired_and_non_relative_prose_links_rejected(
        self, bf_cli: BfCli, fresh_brain: Path, label: str, body: str
    ) -> None:
        """`bf build` and `bf check` MUST fail closed on `bf://`, `{rel=...}`, `?rel=...`, and non-relative prose paths."""
        write_note(
            fresh_brain,
            f"projects/bad-{label}.md",
            f"# Bad {label}\n\n{body}",
            ntype="project",
            status="active",
        )
        assert bf_cli.run("build", brain=fresh_brain).returncode == 1
        assert bf_cli.run("check", brain=fresh_brain).returncode == 1


@allure.story("Link confinement and cross-brain trust boundary")
class TestLinkConfinement:
    @allure.severity(allure.severity_level.CRITICAL)
    @allure.title("Undeclared cross-brain relative path and bf:// URIs are blocked")
    def test_undeclared_cross_brain_host_blocked(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """Cross-brain relative access MUST require explicit declaration in `bf.yaml` `brains:`, and `bf://` is rejected."""
        before = tree_snapshot(fresh_brain)
        assert bf_cli.run("read", "../unknown/concepts/welcome.md", brain=fresh_brain).returncode == 2
        assert bf_cli.run("read", "bf://unknown/concepts/welcome.md", brain=fresh_brain).returncode == 2
        assert tree_snapshot(fresh_brain) == before

        write_note(
            fresh_brain,
            "projects/escape.md",
            "# Escape\n\nSee [Out](../../unknown/concepts/welcome.md).\n",
            ntype="project",
            status="active",
        )
        assert bf_cli.run("build", brain=fresh_brain).returncode == 1
        assert bf_cli.run("check", brain=fresh_brain).returncode == 1

    @allure.severity(allure.severity_level.CRITICAL)
    @allure.title("Declared sibling brain allows confined relative note links and blocks memories and action I/O")
    def test_declared_cross_brain_relative_links_confined(
        self, bf_cli: BfCli, fresh_brain: Path, tmp_path: Path
    ) -> None:
        """Declared `brains:` siblings allow relative note links while blocking sibling `memories/` and `actions/*/inputs/`."""
        sib = tmp_path / "sib"
        bf_cli.ok("init", str(sib), "--name", "sib")
        write_note(
            sib,
            "concepts/policy.md",
            "# Policy\n\n## Retention\n\nKeep logs 30 days.\n",
        )
        write_text(sib, "actions/trip/inputs/secret.txt", "private\n")
        (sib / "actions" / "trip" / "inputs").chmod(0o700)
        bf_cli.ok("build", brain=sib)

        write_bf_yaml(fresh_brain, f"brains:\n  sib: {sib}\n")
        rel_to_sib = Path("..") / sib.name
        write_note(
            fresh_brain,
            "projects/cross.md",
            f"# Cross\n\nSee [Policy](../{rel_to_sib}/concepts/policy.md#retention).\n",
            ntype="project",
            status="active",
        )
        bf_cli.ok("build", brain=fresh_brain)
        bf_cli.ok("check", "--strict", brain=fresh_brain)

        notes = {row["ref"]: row for row in read_jsonl(fresh_brain / "memories" / "_notes.jsonl")}
        assert notes["projects/cross.md"]["links"] == [
            {
                "to": "sib/concepts/policy.md",
                "kind": "brain",
                "anchor": "retention",
                "meta": {"rel": "related-to"},
                "section": "cross",
            }
        ]

        res_rel = bf_cli.ok_json("read", f"{rel_to_sib}/concepts/policy.md#retention", brain=fresh_brain)
        res_alias = bf_cli.ok_json("read", "sib/concepts/policy.md#retention", brain=fresh_brain)
        assert res_rel["brain"] == "sib"
        assert res_alias["brain"] == "sib"
        assert "Keep logs 30 days." in res_rel["text"]

        assert bf_cli.run("read", f"{rel_to_sib}/memories/_notes.jsonl", brain=fresh_brain).returncode == 2
        assert bf_cli.run("read", f"{rel_to_sib}/actions/trip/inputs/secret.txt", brain=fresh_brain).returncode == 2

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
