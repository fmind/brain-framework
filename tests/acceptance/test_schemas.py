"""Black-box acceptance specs for bundled Draft 2020-12 schemas and optional domain layering."""

from __future__ import annotations

import json
from pathlib import Path

import allure
import pytest
from tests.acceptance.harness import REPO_ROOT, BfCli, write_text

pytestmark = allure.feature("Schemas")


@allure.story("Unconditional core validation")
class TestCoreValidation:
    @allure.title("Bundled '{kind}' schema prints offline without a brain and matches published docs")
    @pytest.mark.parametrize("kind", ["bf", "record"])
    def test_bundled_schema_matches_published_contract(self, bf_cli: BfCli, kind: str) -> None:
        """`bf schema <kind>` MUST emit the bundled Draft 2020-12 schema anywhere without requiring a brain."""
        published = json.loads((REPO_ROOT / "docs" / f"{kind}.schema.json").read_text(encoding="utf-8"))
        assert bf_cli.ok_json("schema", kind) == published

    @allure.severity(allure.severity_level.CRITICAL)
    @allure.title("Malformed record is rejected even with no domain schema")
    def test_malformed_record_rejected_without_domain_schema(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """Core `record` validation MUST run unconditionally and write nothing on invalid input."""
        res = bf_cli.run("ingest", "scratch", stdin='{"title":"no id"}\n', brain=fresh_brain)
        assert res.returncode == 1
        assert not (fresh_brain / "memories" / "scratch.jsonl").exists()


@allure.story("Optional domain schema layering")
class TestDomainSchemaLayering:
    @allure.severity(allure.severity_level.CRITICAL)
    @allure.title("Reserved schemas/record.json override is rejected by bf check")
    def test_reserved_record_schema_rejected(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """Users MUST NOT override or weaken the bundled core `record` schema via `schemas/record.json`."""
        write_text(fresh_brain, "schemas/record.json", '{"type":"object"}\n')
        res = bf_cli.run("check", brain=fresh_brain)
        assert res.returncode == 1
        assert any("record.json" in p for p in res.json()["problems"])

    @allure.title("Optional --schema layers domain validation onto year-partitioned memories")
    def test_explicit_domain_schema_layering(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """`bf ingest <source> --schema <name>` MUST layer `schemas/<name>.json` on top of core validation."""
        write_text(
            fresh_brain,
            "schemas/messages.json",
            json.dumps({"type": "object", "required": ["channel"], "properties": {"channel": {"type": "string"}}}),
        )

        with allure.step("Reject record missing domain-required field"):
            bad = bf_cli.run(
                "ingest",
                "messages-2026",
                "--schema",
                "messages",
                stdin='{"id":"1","title":"No channel"}\n',
                brain=fresh_brain,
            )
            assert bad.returncode == 1
            assert not (fresh_brain / "memories" / "messages-2026.jsonl").exists()

        with allure.step("Accept record satisfying both core and domain schemas"):
            bf_cli.ok(
                "ingest",
                "messages-2026",
                "--schema",
                "messages",
                stdin='{"id":"1","title":"Hello","channel":"ops"}\n',
                brain=fresh_brain,
            )
            assert (fresh_brain / "memories" / "messages-2026.jsonl").is_file()
