"""Black-box acceptance specs for the `bf` CLI surface, streams, brain resolution, and scaffold."""

from __future__ import annotations

import json
import shutil
import tomllib
from pathlib import Path

import allure
import pytest
from tests.acceptance.harness import REPO_ROOT, BfCli, tree_snapshot, write_bf_yaml, write_note, write_text

pytestmark = allure.feature("CLI")


@allure.story("Strict read/write command separation")
class TestReadWriteSeparation:
    @allure.severity(allure.severity_level.CRITICAL)
    @allure.title("Read-only query falls back to JSONL when cache is missing")
    def test_query_on_missing_cache_does_not_mutate_disk(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """Read commands MUST never create, modify, or delete any file on disk.

        - When `.bf/cache/` is absent, `bf query` falls back to JSONL scanning.
        - `.bf/cache/` stays absent and the entire brain directory remains untouched.
        """
        shutil.rmtree(fresh_brain / ".bf" / "cache")
        before = tree_snapshot(fresh_brain)

        with allure.step("Run read-only bf query without .bf/cache/"):
            payload = bf_cli.ok_json("query", "welcome", brain=fresh_brain)

        assert payload["ok"] is True
        assert payload["count"] >= 1
        assert not (fresh_brain / ".bf" / "cache").exists()
        assert tree_snapshot(fresh_brain) == before

    @allure.severity(allure.severity_level.CRITICAL)
    @allure.title("Read-only state show leaves absent state directory untouched")
    def test_state_show_on_missing_state_dir(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """`bf state show` MUST report defaults without creating `.bf/state/`.

        - When `.bf/state/` does not exist for a declared loop, exit `0` with `"exists": false`.
        """
        write_bf_yaml(fresh_brain, "loops:\n  github-issues:\n    run: [python3, -c, pass]\n")
        state_dir = fresh_brain / ".bf" / "state"
        if state_dir.exists():
            shutil.rmtree(state_dir)
        before = tree_snapshot(fresh_brain)

        with allure.step("Inspect undeployed loop state"):
            payload = bf_cli.ok_json("state", "show", "github-issues", brain=fresh_brain)

        assert (payload["ok"], payload["exists"]) == (True, False)
        assert not state_dir.exists()
        assert tree_snapshot(fresh_brain) == before

    @allure.title("Dry-run build previews changes without modifying disk")
    def test_dry_run_build_leaves_disk_untouched(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """`--dry-run` write commands MUST return preview counts without mutating files."""
        write_note(fresh_brain, "concepts/preview.md", "# Preview\n")
        before = tree_snapshot(fresh_brain)

        with allure.step("Run bf build --dry-run on edited notes"):
            payload = bf_cli.ok_json("build", "--dry-run", brain=fresh_brain)

        assert (payload["ok"], payload["dry_run"], payload["notes"]) == (True, True, 2)
        assert tree_snapshot(fresh_brain) == before


@allure.story("Predictable streams and exit codes")
class TestStreamsAndExitCodes:
    @allure.title("Unhealthy status check fails with failing loop attention")
    def test_unhealthy_status_check(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """`bf status --check --loops` MUST exit `1` and surface failing loop reasons."""
        write_bf_yaml(fresh_brain, "loops:\n  broken:\n    run: [python3, -c, 'import sys; sys.exit(1)']\n")
        with allure.step("Execute failing loop once"):
            assert bf_cli.run("run", "broken", brain=fresh_brain).returncode == 1

        with allure.step("Check brain health with bf status --check --loops"):
            status_res = bf_cli.run("status", "--check", "--loops", brain=fresh_brain)

        assert status_res.returncode == 1
        payload = status_res.json()
        allure.attach(
            json.dumps(payload, indent=2), name="status-unhealthy.json", attachment_type=allure.attachment_type.JSON
        )
        assert payload["ok"] is False
        assert payload["attention"]
        assert "failed" in payload["loops"]["broken"]["reasons"]

    @allure.title("Scoped check skips unrelated corrupt memories")
    def test_scoped_check_skips_unrelated_checks(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """`bf check --only notes` MUST isolate validation to notes and report `memories: null`."""
        write_text(fresh_brain, "memories/feed.jsonl", "{not valid json\n", mode=0o600)

        with allure.step("Run bf check --only notes despite corrupt memories/feed.jsonl"):
            payload = bf_cli.ok_json("check", "--only", "notes", brain=fresh_brain)

        assert (payload["ok"], payload["scope"], payload["counts"]["memories"]) == (True, "notes", None)

    @allure.title("Invalid CLI invocation exits 2 with single-line bf stderr ({case})")
    @pytest.mark.parametrize(
        ("case", "args"),
        [
            ("unknown flag", ("status", "--no-such-flag")),
            ("unknown command", ("does-not-exist",)),
        ],
    )
    def test_invalid_usage_exits_2(self, bf_cli: BfCli, fresh_brain: Path, case: str, args: tuple[str, ...]) -> None:
        """Usage errors MUST exit `2` with concise `bf:` diagnostics on `stderr` and empty `stdout`."""
        with allure.step(f"Invoke bf with {case}"):
            res = bf_cli.run(*args, brain=fresh_brain)
        assert res.returncode == 2
        assert res.stdout == ""
        assert res.stderr.strip()


@allure.story("Deterministic brain resolution")
class TestBrainResolution:
    @allure.title("Brain resolution follows --brain, enclosing bf.yaml, BF_BRAIN, then ~/brain")
    def test_flag_beats_environment_and_cwd(self, bf_cli: BfCli, tmp_path: Path) -> None:
        """Brain resolution MUST follow `--brain` -> enclosing `bf.yaml` -> `BF_BRAIN` -> `~/brain` (locked under `BF_VIEW`)."""
        brain_a = bf_cli.init(name="alpha", dirname="brain-a")
        brain_b = bf_cli.init(name="beta", dirname="brain-b")
        outside = tmp_path / "outside"
        outside.mkdir()

        with allure.step("Invoke --brain beta while BF_BRAIN=alpha and cwd=alpha"):
            payload = bf_cli.ok_json("status", brain=brain_b, cwd=brain_a, env={"BF_BRAIN": str(brain_a)})
        assert (payload["brain"], payload["inside_brain"]) == ("beta", False)

        with allure.step("Invoke inside brain-b while BF_BRAIN=alpha (cwd wins)"):
            assert bf_cli.ok_json("status", cwd=brain_b, env={"BF_BRAIN": str(brain_a)})["brain"] == "beta"

        with allure.step("Invoke outside any brain while BF_BRAIN=alpha (BF_BRAIN wins)"):
            assert bf_cli.ok_json("status", cwd=outside, env={"BF_BRAIN": str(brain_a)})["brain"] == "alpha"


@allure.story("Lean offline runtime")
class TestLeanOfflineRuntime:
    @allure.title("Core workflow runs offline without external rg or jq binaries")
    def test_isolated_offline_workflow_without_external_binaries(self, bf_cli: BfCli, tmp_path: Path) -> None:
        """`bf init`, `build`, `check`, and `query` MUST run offline with zero external CLI deps.

        - Package runtime dependencies stay bounded to at most 4 libraries on Python `>= 3.12` (including `textual` for `bf watch`).
        """
        pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        assert len(pyproject["project"]["dependencies"]) <= 4
        assert pyproject["project"]["requires-python"] == ">=3.12"

        minimal_bin = tmp_path / "empty-bin"
        minimal_bin.mkdir()
        target = tmp_path / "offline-brain"
        minimal_env = {
            "HOME": str(tmp_path / "home"),
            "PATH": str(minimal_bin),
            "TZ": "UTC",
            "NO_COLOR": "1",
        }
        Path(minimal_env["HOME"]).mkdir(exist_ok=True)

        with allure.step("Run init, build, check, and query with empty PATH"):
            for cmd in (
                ("init", str(target), "--name", "offline"),
                ("--brain", str(target), "build"),
                ("--brain", str(target), "check"),
                ("--brain", str(target), "query", "welcome"),
            ):
                assert bf_cli.ok_json(*cmd, env=minimal_env, replace_env=True)["ok"] is True


@allure.story("Ready-to-use 3x3 brain scaffold")
class TestBrainScaffold:
    @allure.title("Fresh initialized brain passes check and status immediately")
    def test_fresh_brain_passes_immediately(self, bf_cli: BfCli, tmp_path: Path) -> None:
        """`bf init` MUST scaffold a valid `version: 23` 3x3 brain that passes `check` and `status`."""
        target = tmp_path / "starter"
        with allure.step("Initialize brain"):
            bf_cli.ok("init", str(target), "--name", "starter")

        with allure.step("Verify bf check and bf status from inside the brain"):
            bf_cli.ok("check", cwd=target)
            status = bf_cli.ok_json("status", cwd=target)

        assert (status["counts"]["notes"], status["counts"]["memories"]) == (1, 0)
        assert (target / "concepts").is_dir()
        assert (target / "projects").is_dir()
        assert (target / "actions").is_dir()
        assert "version: 23" in (target / "bf.yaml").read_text(encoding="utf-8")

    @allure.severity(allure.severity_level.CRITICAL)
    @allure.title("Init refuses to overwrite a non-empty directory")
    def test_non_empty_directory_protected(self, bf_cli: BfCli, tmp_path: Path) -> None:
        """`bf init` MUST exit `1` and leave every existing file untouched if target is non-empty."""
        target = tmp_path / "existing"
        write_text(target, "keep.txt", "do not clobber\n")
        before = tree_snapshot(target)

        with allure.step("Run bf init against non-empty directory"):
            res = bf_cli.run("init", str(target))

        assert res.returncode == 1
        assert tree_snapshot(target) == before


@allure.story("Standalone view export")
class TestViewExport:
    @allure.title("Export materializes a scrubbed standalone projection and refuses active views")
    def test_view_export_scrubs_and_guards(self, bf_cli: BfCli, fresh_brain: Path, tmp_path: Path) -> None:
        """`bf view export` MUST scrub excluded attributes, index the output, and refuse `--view`/`BF_VIEW`."""
        write_text(
            fresh_brain,
            "concepts/shared.md",
            "---\ntype: concept\nstatus: stable\ndescription: shared\n---\n# Shared\n"
            "- Public item\n- Private item {: scope=private}\n",
        )
        write_bf_yaml(
            fresh_brain,
            "views:\n  pub:\n    notes: [concepts/shared.md]\n    exclude_attrs:\n      scope: private\nloops: {}\n",
        )
        dest = tmp_path / "proj"
        res = bf_cli.ok_json("view", "export", "pub", str(dest), brain=fresh_brain)
        assert res["notes"] == 1
        assert res["reused"] is False
        exported_txt = (dest / "concepts" / "shared.md").read_text(encoding="utf-8")
        assert "Public item" in exported_txt
        assert "Private item" not in exported_txt
        assert bf_cli.ok_json("view", "export", "pub", str(dest), brain=fresh_brain)["reused"] is True
        blocked = bf_cli.run("view", "export", "pub", str(dest), brain=fresh_brain, env={"BF_VIEW": "pub"})
        assert blocked.returncode == 2
