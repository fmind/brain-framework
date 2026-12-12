"""Black-box acceptance specs for filesystem confinement, O_NOFOLLOW, private permissions, and untrusted evidence."""

from __future__ import annotations

import json
import stat
from pathlib import Path

import allure
from tests.acceptance.harness import BfCli, write_note, write_text

pytestmark = allure.feature("Storage")


@allure.story("Confined O_NOFOLLOW symlink checks")
class TestSymlinkConfinement:
    @allure.severity(allure.severity_level.CRITICAL)
    @allure.title("Symlink inside managed note folder is rejected by bf check")
    def test_symlink_inside_managed_folder_rejected(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """All brain reads and writes MUST stay confined via `O_NOFOLLOW` and reject symlinks in managed folders."""
        (fresh_brain / "concepts" / "leak.md").symlink_to("../bf.yaml")
        res = bf_cli.run("check", brain=fresh_brain)
        assert res.returncode == 1
        assert any("symlink" in p.lower() for p in res.json()["problems"])


@allure.story("Private runtime, memory, and log permissions")
class TestPrivatePermissions:
    @allure.severity(allure.severity_level.CRITICAL)
    @allure.title("Private log file read via bf read is blocked with exit 2")
    def test_private_log_read_blocked(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """`logs/` MUST never be exposed through `bf read`."""
        logs_dir = fresh_brain / "logs"
        logs_dir.mkdir(exist_ok=True)
        logs_dir.chmod(0o700)
        write_text(fresh_brain, "logs/github-issues.jsonl", '{"msg":"private"}\n', mode=0o600)

        res = bf_cli.run("read", "logs/github-issues.jsonl", brain=fresh_brain)
        assert res.returncode == 2
        assert "private" not in res.stdout

    @allure.severity(allure.severity_level.CRITICAL)
    @allure.title("Generated memories directory and JSONL files enforce 0700 and 0600 permissions")
    def test_generated_memory_files_stay_owner_only(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """`bf init`, `bf build`, and `bf ingest` MUST enforce `0700` on `memories/` and `0600` on JSONL files."""
        bf_cli.ok(
            "ingest",
            "notes-ext",
            stdin=json.dumps([{"id": "1", "title": "Private fact", "text": "Owner only."}]),
            brain=fresh_brain,
        )
        assert stat.S_IMODE((fresh_brain / "memories").lstat().st_mode) == 0o700
        assert stat.S_IMODE((fresh_brain / "memories" / "_notes.jsonl").lstat().st_mode) == 0o600
        assert stat.S_IMODE((fresh_brain / "memories" / "notes-ext.jsonl").lstat().st_mode) == 0o600

    @allure.severity(allure.severity_level.CRITICAL)
    @allure.title("Action bundle input directories audit 0700 permissions and reject symlinks")
    def test_action_bundle_dirs_audited_for_0700_and_symlinks(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """`actions/*/**/{inputs,outputs}` loose mode MUST warn (failing `--strict`), and symlinks MUST fail `bf check`."""
        write_note(fresh_brain, "actions/audit/index.md", "# Audit\n", ntype="action", status="open")
        inputs_dir = fresh_brain / "actions" / "audit" / "inputs"
        inputs_dir.mkdir(parents=True)
        inputs_dir.chmod(0o755)
        bf_cli.ok("build", brain=fresh_brain)

        with allure.step("Loose 0755 mode emits warning and fails --strict"):
            warn_res = bf_cli.ok_json("check", brain=fresh_brain)
            strict_res = bf_cli.run("check", "--strict", brain=fresh_brain)
            assert warn_res["summary"]["warnings"] >= 1
            assert any("0700" in p for p in warn_res["problems"])
            assert strict_res.returncode == 1

        with allure.step("Symlink action outputs directory fails bf check with exit 1"):
            inputs_dir.chmod(0o700)
            (fresh_brain / "actions" / "audit" / "outputs").symlink_to("../inputs")
            sym_res = bf_cli.run("check", brain=fresh_brain)
            assert sym_res.returncode == 1


@allure.story("Untrusted evidence boundary")
class TestUntrustedEvidence:
    @allure.severity(allure.severity_level.CRITICAL)
    @allure.title("Shell syntax in ingested record stays literal inert data through search and read")
    def test_shell_syntax_in_record_stays_literal_data(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """Note and record text MUST be handled strictly as inert data without shell or template evaluation."""
        payload_text = "$(rm -rf /); echo pwned"
        bf_cli.ok(
            "ingest",
            "inbox",
            stdin=json.dumps([{"id": "inj-1", "title": "Untrusted", "text": payload_text}]),
            brain=fresh_brain,
        )

        with allure.step("Search and read record containing shell syntax"):
            queried = bf_cli.ok_json("query", "pwned", brain=fresh_brain)
            read_res = bf_cli.ok_json("read", "inbox:inj-1", brain=fresh_brain)

        assert queried["count"] == 1
        assert read_res["record"]["text"] == payload_text
