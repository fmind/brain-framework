"""Black-box acceptance specs for authored notes, index.md bundles, incremental builds, and hygiene warnings."""

from __future__ import annotations

from pathlib import Path

import allure
import pytest
from tests.acceptance.harness import BfCli, read_jsonl, write_bf_yaml, write_note, write_text

pytestmark = allure.feature("Notes")


@allure.story("Flat notes and index.md bundles")
class TestNoteBundles:
    @allure.title("Bundle index.md compiles while sibling attachments stay untouched")
    def test_bundle_ignores_sibling_attachments(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """Authored notes MUST compile `<slug>/index.md` bundles without altering sibling attachments."""
        write_note(fresh_brain, "actions/audit/index.md", "# Security audit\n", ntype="action", status="open")
        raw_csv = write_text(fresh_brain, "actions/audit/inputs/raw.csv", "col1,col2\n1,2\n")
        (fresh_brain / "actions" / "audit" / "inputs").chmod(0o700)

        with allure.step("Compile notes via bf build and validate via bf check"):
            bf_cli.ok("build", brain=fresh_brain)
            bf_cli.ok("check", brain=fresh_brain)

        assert raw_csv.read_text(encoding="utf-8") == "col1,col2\n1,2\n"
        refs = {row["ref"] for row in read_jsonl(fresh_brain / "memories" / "_notes.jsonl")}
        assert "actions/audit/index.md" in refs

    @allure.title("Pruned action bundle without index.md still ignores inputs/ and outputs/ Markdown")
    def test_pruned_action_bundle_ignores_inputs_and_outputs(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """`bf build` and `bf check` MUST skip `actions/*/**/{inputs,outputs}` even when `index.md` is absent."""
        in_md = write_text(fresh_brain, "actions/pruned/inputs/digest.md", "# Raw input without frontmatter\n")
        out_md = write_text(fresh_brain, "actions/pruned/outputs/sub/draft.md", "# Draft output\n")
        (fresh_brain / "actions" / "pruned" / "inputs").chmod(0o700)
        (fresh_brain / "actions" / "pruned" / "outputs").chmod(0o700)

        with allure.step("Compile and strictly validate brain with pruned action artifacts"):
            bf_cli.ok("build", brain=fresh_brain)
            bf_cli.ok("check", "--strict", brain=fresh_brain)

        assert in_md.exists()
        assert out_md.exists()
        refs = {row["ref"] for row in read_jsonl(fresh_brain / "memories" / "_notes.jsonl")}
        assert not any(ref.startswith("actions/pruned/") for ref in refs)


@allure.story("Safe frontmatter and reserved computed keys")
class TestFrontmatterSafety:
    @allure.severity(allure.severity_level.CRITICAL)
    @allure.title("Reserved computed frontmatter key '{key}' is rejected by build and check")
    @pytest.mark.parametrize(("key", "value"), [("kind", "note"), ("sha256", "abc"), ("ref", "concepts/fake.md")])
    def test_reserved_computed_key_rejected(self, bf_cli: BfCli, fresh_brain: Path, key: str, value: str) -> None:
        """Note frontmatter MUST reject reserved computed keys so provenance cannot be spoofed."""
        write_note(fresh_brain, "concepts/spoof.md", "# Spoof\n", extra_fm=f"{key}: {value}\n")
        assert bf_cli.run("build", brain=fresh_brain).returncode == 1
        assert bf_cli.run("check", brain=fresh_brain).returncode == 1


@allure.story("Incremental build with failure preservation")
class TestIncrementalBuildPreservation:
    @allure.severity(allure.severity_level.CRITICAL)
    @allure.title("Broken edited note preserves its prior compiled entry")
    def test_broken_note_preserves_prior_compiled_entry(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """`bf build` MUST fail closed on broken YAML while keeping prior entries in `memories/_notes.jsonl`."""
        note_rel = "concepts/durable.md"
        write_note(fresh_brain, note_rel, "# Durable\n\nGood body.\n")
        with allure.step("Build valid note initially"):
            bf_cli.ok("build", brain=fresh_brain)

        with allure.step("Introduce invalid YAML frontmatter and rebuild"):
            write_text(fresh_brain, note_rel, "---\ntype: [broken\n---\n\n# Durable\n")
            assert bf_cli.run("build", brain=fresh_brain).returncode == 1

        notes_rows = {row["ref"]: row for row in read_jsonl(fresh_brain / "memories" / "_notes.jsonl")}
        assert note_rel in notes_rows
        assert "Good body." in notes_rows[note_rel]["text"]


@allure.story("Optional citation and leaf-section hygiene warnings")
class TestHygieneWarnings:
    @allure.title("Configured citation prefix flags unresolved inline citations outside code blocks")
    def test_unresolved_inline_citation_warning(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """Configured `check.citations` MUST warn on unresolved inline `<prefix>:<id>` tokens and fail `--strict`."""
        write_bf_yaml(fresh_brain, "check:\n  citations: [mail]\n")
        write_note(
            fresh_brain,
            "concepts/cited.md",
            "# Cited\n\nMissing inline ref `mail:missing-1` should warn.\n\n"
            "```text\nFenced example `mail:ignored-1` stays clean.\n```\n",
        )
        bf_cli.ok("build", brain=fresh_brain)

        with allure.step("Run default bf check and strict bf check --strict"):
            payload = bf_cli.ok_json("check", brain=fresh_brain)
            strict_check = bf_cli.run("check", "--strict", brain=fresh_brain)

        assert payload["summary"]["warnings"] >= 1
        problems = payload["problems"]
        assert any("mail:missing-1" in p for p in problems), problems
        assert not any("mail:ignored-1" in p for p in problems), problems
        assert strict_check.returncode == 1

    @allure.title("Leaf-section threshold warns only on oversized leaf headings")
    def test_max_section_lines_warns_only_on_leaf_sections(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """`bf check --max-section-lines` MUST warn on oversized leaf sections without flagging subdivided parents."""
        big_lines = "\n".join(f"Line {i}" for i in range(1, 25))
        write_note(
            fresh_brain,
            "concepts/sections.md",
            "# Sections\n\n## Parent {#parent}\n\nShort intro.\n\n"
            f"### Compact child {{#compact}}\n\nTwo lines.\n\n### Oversized leaf {{#oversized}}\n\n{big_lines}\n",
        )
        bf_cli.ok("build", brain=fresh_brain)

        with allure.step("Check leaf sections against --max-section-lines 10"):
            payload = bf_cli.ok_json("check", "--max-section-lines", "10", brain=fresh_brain)

        assert payload["summary"]["warnings"] >= 1
        problems = payload["problems"]
        assert any("#oversized" in p for p in problems), problems
        assert not any("#parent" in p for p in problems), problems
        assert not any("#compact" in p for p in problems), problems
