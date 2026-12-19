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


@allure.story("Deprecation forwarding via superseded_by")
class TestSupersededBy:
    @allure.title("Deprecated note superseded_by normalizes, surfaces in read/query, and never cascades review")
    def test_superseded_by_roundtrip_and_non_cascade(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """`superseded_by` MUST normalize note paths, surface in `read`/`query`, index `--links-to`, and skip incoming `review` staleness."""
        write_note(
            fresh_brain,
            "concepts/replacement.md",
            "# Replacement Guide\n\n## Current {#current}\n\nActive guidance.\n",
            updated="2026-11-01",
        )
        write_note(
            fresh_brain,
            "concepts/legacy.md",
            "# Legacy Guide\n\n## Details {#details}\n\nRetired legacy guidance needle-alpha.\n",
            status="deprecated",
            updated="2026-12-10",
            extra_fm="superseded_by: replacement.md\n",
        )
        bf_cli.ok("build", brain=fresh_brain)
        bf_cli.ok("check", "--strict", brain=fresh_brain)

        with allure.step("Surface normalized superseded_by across compiled note, read, outline, section, and query"):
            notes_rows = {row["ref"]: row for row in read_jsonl(fresh_brain / "memories" / "_notes.jsonl")}
            assert notes_rows["concepts/legacy.md"]["superseded_by"] == "concepts/replacement.md"

            note_txt = bf_cli.ok("read", "concepts/legacy.md", "-f", "text", brain=fresh_brain).stdout
            assert "superseded_by=concepts/replacement.md" in note_txt

            outline_json = bf_cli.ok_json("read", "concepts/legacy.md", "--outline", brain=fresh_brain)
            assert outline_json["superseded_by"] == "concepts/replacement.md"
            outline_txt = bf_cli.ok("read", "concepts/legacy.md", "--outline", "-f", "text", brain=fresh_brain).stdout
            assert "superseded_by=concepts/replacement.md" in outline_txt

            sec_json = bf_cli.ok_json("read", "concepts/legacy.md#details", brain=fresh_brain)
            assert sec_json["superseded_by"] == "concepts/replacement.md"
            sec_txt = bf_cli.ok("read", "concepts/legacy.md#details", "-f", "text", brain=fresh_brain).stdout
            assert "superseded_by=concepts/replacement.md" in sec_txt

            q_json = bf_cli.ok_json("query", "needle-alpha", brain=fresh_brain)
            assert q_json["items"][0]["superseded_by"] == "concepts/replacement.md"
            q_txt = bf_cli.ok("query", "needle-alpha", "-f", "text", brain=fresh_brain).stdout
            assert "deprecated -> concepts/replacement.md" in q_txt

            backlinks = bf_cli.ok_json("query", "--links-to", "concepts/replacement.md", brain=fresh_brain)
            assert {it["ref"] for it in backlinks["items"]} == {"concepts/legacy.md"}

        with allure.step("Ensure newer deprecated note never flags replacement stale in bf review (full and --ref)"):
            rev_full = bf_cli.ok_json("review", brain=fresh_brain)
            assert rev_full["stale"] == []
            rev = bf_cli.ok_json("review", "--ref", "concepts/replacement.md", brain=fresh_brain)
            assert rev["stale"] == []

        with allure.step("Accept valid #anchor target in superseded_by and reject missing #anchor"):
            write_note(
                fresh_brain,
                "concepts/legacy.md",
                "# Legacy Guide\n\nBody.\n",
                status="deprecated",
                updated="2026-12-10",
                extra_fm="superseded_by: replacement.md#current\n",
            )
            bf_cli.ok("build", brain=fresh_brain)
            bf_cli.ok("check", "--strict", brain=fresh_brain)
            notes_rows2 = {row["ref"]: row for row in read_jsonl(fresh_brain / "memories" / "_notes.jsonl")}
            assert notes_rows2["concepts/legacy.md"]["superseded_by"] == "concepts/replacement.md#current"

            write_note(
                fresh_brain,
                "concepts/legacy.md",
                "# Legacy Guide\n\nBody.\n",
                status="deprecated",
                updated="2026-12-10",
                extra_fm="superseded_by: replacement.md#missing-anchor\n",
            )
            bf_cli.ok("build", brain=fresh_brain)
            bad_anc = bf_cli.run("check", brain=fresh_brain)
            assert bad_anc.returncode == 1
            assert any("missing-anchor" in p for p in bad_anc.json()["problems"])

    @allure.title("superseded_by warns on non-deprecated status and fails on broken, self, or non-note targets")
    def test_superseded_by_validation_guards(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """`bf check` MUST warn when `superseded_by` is set on a non-deprecated note and fail on invalid or broken targets."""
        write_note(
            fresh_brain,
            "concepts/live-with-fwd.md",
            "# Live\n\nBody.\n",
            status="stable",
            extra_fm="superseded_by: welcome.md\n",
        )
        bf_cli.ok("build", brain=fresh_brain)
        chk = bf_cli.ok_json("check", brain=fresh_brain)
        assert any("superseded_by" in p and "deprecated" in p for p in chk["problems"]), chk["problems"]
        assert bf_cli.run("check", "--strict", brain=fresh_brain).returncode == 1

        write_note(
            fresh_brain,
            "concepts/live-with-fwd.md",
            "# Live\n\nBody.\n",
            status="deprecated",
            extra_fm="superseded_by: missing.md\n",
        )
        bf_cli.ok("build", brain=fresh_brain)
        broken = bf_cli.run("check", brain=fresh_brain)
        assert broken.returncode == 1
        assert any("concepts/missing.md" in p for p in broken.json()["problems"])

        for bad_target in ("live-with-fwd.md", "https://example.com/new", "../AGENTS.md"):
            write_note(
                fresh_brain,
                "concepts/live-with-fwd.md",
                "# Live\n\nBody.\n",
                status="deprecated",
                extra_fm=f"superseded_by: {bad_target}\n",
            )
            assert bf_cli.run("build", brain=fresh_brain).returncode == 1, bad_target


@allure.story("OKF v0.3 metadata, provenance, and trust tiers")
class TestOkfV03Metadata:
    @allure.title("resource, sources, generated, verified, and natural slugs work end-to-end")
    def test_okf_v03_fields_and_trust_tiers(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """OKF v0.3 `resource`, `sources`, `generated`, `verified`, `license`, and `/` paths integrate with check/query/review."""
        write_note(
            fresh_brain,
            "concepts/spec.md",
            "# Spec\n\n## Current\n\nNatural heading slug.\n\n## Custom Label {#custom-id}\n\nAlias anchor.\n",
            updated="2026-11-01",
            extra_fm="license: CC-BY-4.0\n",
        )
        write_note(
            fresh_brain,
            "concepts/human-verified.md",
            "# Human Verified\n\nBody.\n",
            updated="2026-11-10",
            extra_fm=(
                "resource: /evals/smoke.py\n"
                "generated:\n  by: agent/coder\n  at: 2026-11-10T10:00:00Z\n"
                "verified:\n  - by: human:alice\n    at: 2026-11-10T12:00:00Z\n"
                "sources:\n"
                "  - id: core-spec\n"
                "    resource: /concepts/spec.md#current\n"
                "    last_modified: 2026-11-12T00:00:00Z\n"
            ),
        )
        write_note(
            fresh_brain,
            "concepts/machine-verified.md",
            "# Machine Verified\n\nBody.\n",
            updated="2026-11-10",
            extra_fm=(
                "generated:\n  by: process:nightly\n  at: 2026-11-10T10:00:00Z\n"
                "verified:\n  - by: process:ci\n    at: 2026-11-11T00:00:00Z\n"
            ),
        )
        write_note(
            fresh_brain,
            "concepts/stale-verification.md",
            "# Stale Verification\n\nBody.\n",
            extra_fm=(
                "generated:\n  by: agent/coder\n  at: 2026-11-15T10:00:00Z\n"
                "verified:\n  - by: human:alice\n    at: 2026-11-10T12:00:00Z\n"
            ),
        )
        bf_cli.ok("build", brain=fresh_brain)
        bf_cli.ok("check", "--strict", brain=fresh_brain)

        assert (
            bf_cli.ok_json("read", "concepts/human-verified.md", "--outline", brain=fresh_brain)["trust"]
            == "human-reviewed"
        )
        assert (
            bf_cli.ok_json("read", "concepts/machine-verified.md", "--outline", brain=fresh_brain)["trust"]
            == "machine-confirmed"
        )
        assert (
            bf_cli.ok_json("read", "concepts/stale-verification.md", "--outline", brain=fresh_brain)["trust"]
            == "unverified"
        )
        assert "Natural heading slug." in bf_cli.ok_json("read", "concepts/spec.md#current", brain=fresh_brain)["text"]
        assert "Alias anchor." in bf_cli.ok_json("read", "concepts/spec.md#custom-id", brain=fresh_brain)["text"]

        bl = bf_cli.ok_json("query", "--links-to", "concepts/spec.md", brain=fresh_brain)
        assert "concepts/human-verified.md" in {it["ref"] for it in bl["items"]}
        since_hits = bf_cli.ok_json("query", "--kind", "note", "--since", "2026-11-14", brain=fresh_brain)
        assert "concepts/stale-verification.md" in {it["ref"] for it in since_hits["items"]}

        rev = bf_cli.ok_json("review", brain=fresh_brain)
        stale_by_ref = {it["ref"]: it for it in rev["stale"]}
        assert "core-spec" in stale_by_ref["concepts/human-verified.md"]["newer"]

        write_note(
            fresh_brain,
            "concepts/bad-resource.md",
            "# Bad Resource\n",
            extra_fm="resource: /missing-file.txt\n",
        )
        bf_cli.ok("build", brain=fresh_brain)
        assert bf_cli.run("check", brain=fresh_brain).returncode == 1

    @allure.title("superseded_by accepts OKF leading-slash bundle-root path")
    def test_superseded_by_accepts_leading_slash_path(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """`superseded_by` MUST accept OKF v0.3 leading-slash paths like `/concepts/replacement.md#current`."""
        write_note(fresh_brain, "concepts/replacement.md", "# Replacement\n\n## Current\n\nActive.\n")
        write_note(
            fresh_brain,
            "concepts/old.md",
            "# Old\n",
            status="deprecated",
            extra_fm="superseded_by: /concepts/replacement.md#current\n",
        )
        bf_cli.ok("build", brain=fresh_brain)
        bf_cli.ok("check", "--strict", brain=fresh_brain)
        ol = bf_cli.ok_json("read", "concepts/old.md", "--outline", brain=fresh_brain)
        assert ol["superseded_by"] == "concepts/replacement.md#current"
