"""Black-box acceptance specs for flat JSONL records, forgotten suppression, incomplete holds, and snapshot guards."""

from __future__ import annotations

import json
import stat
from pathlib import Path

import allure
from tests.acceptance.harness import BfCli, read_jsonl, write_text

pytestmark = allure.feature("Records")


@allure.story("Atomic canonical flat JSONL storage")
class TestCanonicalJsonlStorage:
    @allure.title("Upsert writes private JSONL and empty allowed snapshot removes the file")
    def test_empty_allowed_snapshot_removes_file(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """`bf ingest` MUST store `0600` JSONL in `0700` `memories/` and delete empty sources instead of zero-byte files."""
        rec = json.dumps({"id": "brief", "title": "Website brief", "text": "Start with one page."}) + "\n"
        with allure.step("Upsert a record into memories/workspace.jsonl"):
            bf_cli.ok("ingest", "workspace", stdin=rec, brain=fresh_brain)

        mem_file = fresh_brain / "memories" / "workspace.jsonl"
        assert stat.S_IMODE((fresh_brain / "memories").lstat().st_mode) == 0o700
        assert stat.S_IMODE(mem_file.lstat().st_mode) == 0o600

        with allure.step("Ingest empty snapshot with --allow-removal"):
            bf_cli.ok("ingest", "workspace", "--mode", "snapshot", "--allow-removal", stdin="[]\n", brain=fresh_brain)

        assert not mem_file.exists()


@allure.story("Forgotten suppression and incomplete holds")
class TestForgottenAndIncomplete:
    @allure.severity(allure.severity_level.CRITICAL)
    @allure.title("Forgotten record stays suppressed across re-ingestion")
    def test_forgotten_record_stays_suppressed(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """IDs listed in `memories/<source>.forgotten` MUST stay absent when re-emitted."""
        write_text(fresh_brain, "memories/github-issues.forgotten", "github-issues:42\n", mode=0o600)
        batch = json.dumps(
            [
                {"id": "42", "title": "Forgotten issue", "text": "Must never return."},
                {"id": "43", "title": "Kept issue", "text": "Allowed record."},
            ]
        )

        with allure.step("Re-emit forgotten record 42 alongside allowed record 43"):
            bf_cli.ok("ingest", "github-issues", stdin=batch, brain=fresh_brain)

        ids = {row["id"] for row in read_jsonl(fresh_brain / "memories" / "github-issues.jsonl")}
        assert ids == {"43"}

    @allure.title("Incomplete streaming trailer records degraded missed count")
    def test_incomplete_batch_reports_missed_count(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """Trailing JSONL `{"incomplete": {"missed": N}}` control lines MUST surface `incomplete` and `incomplete_missed`."""
        stream = (
            json.dumps({"id": "m-1", "title": "Partial item", "text": "First page."})
            + "\n"
            + json.dumps({"incomplete": {"missed": 7}})
            + "\n"
        )

        with allure.step("Ingest JSONL stream ending with an incomplete trailer"):
            payload = bf_cli.ok_json("ingest", "feeds", stdin=stream, brain=fresh_brain)

        assert payload["incomplete"] is True
        assert payload["incomplete_missed"] == 7


@allure.story("Snapshot removal safety guard")
class TestSnapshotRemovalGuard:
    @allure.severity(allure.severity_level.CRITICAL)
    @allure.title("Large snapshot drop fails closed without --allow-removal")
    def test_large_snapshot_drop_blocked(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """Snapshots dropping `> 50%` of `>= 10` records MUST exit `1` and preserve all existing records."""
        seed = [{"id": f"item-{i}", "title": f"Item {i}", "text": f"Body {i}"} for i in range(20)]
        bf_cli.ok("ingest", "catalog", stdin=json.dumps(seed), brain=fresh_brain)

        shrunk = seed[:5]
        with allure.step("Attempt 20 -> 5 snapshot drop without --allow-removal"):
            blocked = bf_cli.run("ingest", "catalog", "--mode", "snapshot", stdin=json.dumps(shrunk), brain=fresh_brain)

        assert blocked.returncode == 1
        rows = read_jsonl(fresh_brain / "memories" / "catalog.jsonl")
        assert len(rows) == 20
