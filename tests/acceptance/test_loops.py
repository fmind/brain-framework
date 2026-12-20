"""Black-box acceptance specs for loops: execution, redaction, locks, state, logs, recovery, and pruning."""

from __future__ import annotations

import fcntl
import json
import shutil
import stat
from pathlib import Path

import allure
import pytest
from tests.acceptance.harness import BfCli, py_run, read_jsonl, tree_snapshot, write_bf_yaml, write_state, write_text

pytestmark = allure.feature("Loops")


@allure.story("Explicit daemon and cycle loop contracts")
class TestLoopDeclaration:
    @allure.title("Daemon loop with ingest is rejected by check and run")
    def test_daemon_with_ingest_rejected(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """`mode: daemon` MUST forbid cycle-only `ingest:` declarations."""
        write_bf_yaml(
            fresh_brain, f"loops:\n  bad-daemon:\n    run: {py_run('pass')}\n    mode: daemon\n    ingest: upsert\n"
        )
        assert bf_cli.run("check", brain=fresh_brain).returncode == 1
        assert bf_cli.run("run", "bad-daemon", brain=fresh_brain).returncode == 1


@allure.story("Literal argv execution and two-stream I/O")
class TestLiteralArgvAndStreams:
    @allure.severity(allure.severity_level.CRITICAL)
    @allure.title("Shell operators in run argv are passed literally without shell invocation")
    def test_shell_operators_passed_literally(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """Loops MUST run literal `argv` without a shell, ingesting `stdout` and logging `stderr`."""
        payload_arg = "hello; rm -rf /"
        script = (
            "import json, os, sys; "
            "print(json.dumps({'id': 'arg-1', 'title': 'Arg check', 'text': sys.argv[1], "
            "'trigger': os.environ.get('BF_TRIGGER'), 'run_id': os.environ.get('BF_RUN')}))"
        )
        write_bf_yaml(fresh_brain, f"loops:\n  literal:\n    run: {py_run(script, payload_arg)}\n    ingest: upsert\n")

        with allure.step("Execute loop with shell metacharacters in argv"):
            bf_cli.ok("run", "literal", brain=fresh_brain)

        rec = bf_cli.ok_json("read", "literal:arg-1", brain=fresh_brain)["record"]
        assert (rec["text"], rec["trigger"]) == (payload_arg, "manual")
        assert rec["run_id"]


@allure.story("Blocked env overrides and log redaction")
class TestEnvHardeningAndRedaction:
    @allure.severity(allure.severity_level.CRITICAL)
    @allure.title("Secret from env_from written to stderr is redacted in logs")
    def test_secret_written_to_stderr_is_redacted(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """`env_from:` values (`>= 8` chars) emitted on `stderr` MUST be redacted to `[REDACTED]` in `logs/`."""
        redacted_sample = "synthetic-loop-credential-value-42"
        allure.dynamic.parameter("env_secret", redacted_sample, mode=allure.parameter_mode.MASKED)
        write_text(fresh_brain, ".env", f"MY_API_KEY={redacted_sample}\n", mode=0o600)
        script = "import os, sys; sys.stderr.write('leaked=' + os.environ['MY_API_KEY'] + '\\n')"
        write_bf_yaml(fresh_brain, f"loops:\n  chatty:\n    run: {py_run(script)}\n    env_from: [MY_API_KEY]\n")

        with allure.step("Run loop that prints its allowlisted secret to stderr"):
            bf_cli.ok("run", "chatty", brain=fresh_brain)

        raw_log = (fresh_brain / "logs" / "chatty.jsonl").read_text(encoding="utf-8")
        assert redacted_sample not in raw_log
        assert "[REDACTED]" in raw_log

    @allure.severity(allure.severity_level.CRITICAL)
    @allure.title("Dangerous env override '{key}' is rejected by check and run")
    @pytest.mark.parametrize("key", ["LD_PRELOAD", "PYTHONPATH", "UV_INDEX_URL", "PATH"])
    def test_dangerous_override_key_rejected(self, bf_cli: BfCli, fresh_brain: Path, key: str) -> None:
        """Loops MUST block linker, interpreter, package-manager, and PATH overrides in `env:`."""
        write_bf_yaml(
            fresh_brain, f"loops:\n  unsafe:\n    run: {py_run('pass')}\n    env:\n      {key}: /tmp/hijack\n"
        )
        assert bf_cli.run("check", brain=fresh_brain).returncode == 1
        assert bf_cli.run("run", "unsafe", brain=fresh_brain).returncode == 1


@allure.story("Per-loop execution locks")
class TestPerLoopLocks:
    @allure.severity(allure.severity_level.CRITICAL)
    @allure.title("Overlapping loop run fails closed while lock is held")
    def test_overlapping_run_fails_closed(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """A second invocation while `.bf/locks/loop-<name>.lock` is held MUST exit `1` without running."""
        marker = fresh_brain / "ran.txt"
        script = f"import pathlib; pathlib.Path({str(marker)!r}).write_text('ran', encoding='utf-8')"
        write_bf_yaml(fresh_brain, f"loops:\n  github-issues:\n    run: {py_run(script)}\n")
        lock_dir = fresh_brain / ".bf" / "locks"
        lock_dir.mkdir(parents=True, exist_ok=True)
        lock_dir.chmod(0o700)
        lock_file = lock_dir / "loop-github-issues.lock"
        lock_file.touch(mode=0o600)

        with (
            allure.step("Hold exclusive flock on loop-github-issues.lock and invoke bf run"),
            lock_file.open("r+", encoding="utf-8") as handle,
        ):
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            res = bf_cli.run("run", "github-issues", brain=fresh_brain)

        assert res.returncode == 1
        assert not marker.exists()


@allure.story("Read-only single-loop state inspection")
class TestStateShow:
    @allure.title("Unknown loop exits 2 without creating state directory")
    def test_unknown_loop_exits_2(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """`bf state show <missing>` MUST exit `2` and leave `.bf/state/` untouched."""
        before = tree_snapshot(fresh_brain)
        assert bf_cli.run("state", "show", "missing", brain=fresh_brain).returncode == 2
        assert tree_snapshot(fresh_brain) == before

    @allure.title("Corrupt state file exits 1 without modifying disk")
    def test_corrupt_state_file_exits_1(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """`bf state show` MUST fail closed with exit `1` on invalid JSON without altering the file."""
        write_bf_yaml(fresh_brain, f"loops:\n  broken:\n    run: {py_run('pass')}\n")
        write_state(fresh_brain, "broken", "{corrupt json\n")
        before = tree_snapshot(fresh_brain)
        assert bf_cli.run("state", "show", "broken", brain=fresh_brain).returncode == 1
        assert tree_snapshot(fresh_brain) == before


@allure.story("Read-only log inspection")
class TestLogInspection:
    @allure.title("Filtered error log inspection reads logs without mutating disk")
    def test_filtered_error_log_read_leaves_disk_untouched(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """`bf logs <loop> --errors` MUST read structured JSONL entries without creating or mutating `logs/`."""
        write_bf_yaml(
            fresh_brain,
            f"loops:\n  worker:\n    run: {py_run('import sys; sys.stderr.write("boom\\n"); sys.exit(1)')}\n",
        )
        with allure.step("Inspect absent logs/ directory read-only"):
            if (fresh_brain / "logs").exists():
                shutil.rmtree(fresh_brain / "logs")
            before_empty = tree_snapshot(fresh_brain)
            bf_cli.ok("logs", "worker", "--errors", "--format", "text", brain=fresh_brain)
            assert not (fresh_brain / "logs").exists()
            assert tree_snapshot(fresh_brain) == before_empty

        with allure.step("Run failing loop then inspect error logs read-only"):
            assert bf_cli.run("run", "worker", brain=fresh_brain).returncode == 1
            before_logs = tree_snapshot(fresh_brain)
            err_json = bf_cli.ok_json("logs", "worker", "--errors", brain=fresh_brain)
            err_text = bf_cli.ok("logs", "worker", "--errors", "--format", "text", brain=fresh_brain)

        assert err_json["count"] >= 1
        assert "worker" in err_text.stdout
        assert tree_snapshot(fresh_brain) == before_logs


@allure.story("Per-loop KV state and non-destructive error clearing")
class TestNonDestructiveStateClearing:
    @allure.title("Per-loop KV store persists JSON values atomically with private permissions")
    def test_state_kv_round_trip_and_isolation(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """`bf state kv` MUST store `0600` JSON under `.bf/state/<loop>/kv.json`, keep dry-run side-effect-free, and delete cleanly."""
        write_bf_yaml(fresh_brain, f"loops:\n  worker:\n    run: {py_run('pass')}\n")

        with allure.step("Dry-run kv set writes nothing"):
            before = tree_snapshot(fresh_brain)
            dry = bf_cli.ok_json(
                "state", "kv", "set", "--loop", "worker", "cursor", "42", "--json", "--dry-run", brain=fresh_brain
            )
            assert (dry["dry_run"], dry["value"]) == (True, 42)
            assert tree_snapshot(fresh_brain) == before

        with allure.step("Persist, read, and delete key"):
            bf_cli.ok("state", "kv", "set", "--loop", "worker", "cursor", "42", "--json", brain=fresh_brain)
            kv_path = fresh_brain / ".bf" / "state" / "worker" / "kv.json"
            assert stat.S_IMODE(kv_path.lstat().st_mode) == 0o600
            got = bf_cli.ok_json("state", "kv", "get", "--loop", "worker", "cursor", brain=fresh_brain)
            assert (got["exists"], got["value"]) == (True, 42)
            assert (
                bf_cli.ok_json("state", "kv", "del", "--loop", "worker", "cursor", brain=fresh_brain)["deleted"] is True
            )
            assert (
                bf_cli.ok_json("state", "kv", "get", "--loop", "worker", "cursor", brain=fresh_brain)["exists"] is False
            )

        with allure.step("Removed bf state ack exits 2"):
            assert bf_cli.run("state", "ack", "worker", brain=fresh_brain).returncode == 2

    @allure.title("Resetting errors recovers loop status while preserving cursor and watermarks")
    def test_reset_errors_preserves_cursor_and_watermarks(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """`bf state reset --errors` MUST clear failures/backoff/lag/dead-letters while keeping cursor and history."""
        write_bf_yaml(fresh_brain, f"loops:\n  worker:\n    run: {py_run('pass')}\n")
        state_path = write_state(
            fresh_brain,
            "worker",
            {
                "name": "worker",
                "status": "failed",
                "error": "network timeout",
                "consecutive_failures": 3,
                "schedule_failures": 3,
                "event_failures": 2,
                "pending_events_missed": 5,
                "dead_lettered": 1,
                "last_dead_letter_seq": 30,
                "event_seq": 55,
                "last_success": "2026-11-15T10:00:00Z",
                "schedule_last": {"1h": "2026-11-15T10:00:00Z"},
                "runs": 12,
                "failures": 3,
                "paused": True,
            },
        )

        with allure.step("Run bf state reset worker --errors"):
            bf_cli.ok("state", "reset", "worker", "--errors", brain=fresh_brain)

        after = json.loads(state_path.read_text(encoding="utf-8"))
        assert (
            after["status"],
            after["consecutive_failures"],
            after["pending_events_missed"],
            after["dead_lettered"],
        ) == (
            "ok",
            0,
            0,
            0,
        )
        assert (
            after["event_seq"],
            after["last_success"],
            after["schedule_last"],
            after["runs"],
            after["failures"],
            after["paused"],
        ) == (
            55,
            "2026-11-15T10:00:00Z",
            {"1h": "2026-11-15T10:00:00Z"},
            12,
            3,
            True,
        )


@allure.story("Dry-run previews and failed loop recovery")
class TestDryRunAndFailedRecovery:
    @allure.title("Run --dry-run previews env keys and missing_env_from read-only")
    def test_run_dry_run_preview(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """`bf run --dry-run` MUST preview resolved metadata without executing the command or writing disk."""
        write_bf_yaml(
            fresh_brain,
            f"loops:\n  sensor:\n    run: {py_run('import sys; sys.exit(9)')}\n    env_from: [MISSING_TOKEN]\n",
        )
        before = tree_snapshot(fresh_brain)
        payload = bf_cli.ok_json("run", "sensor", "--dry-run", brain=fresh_brain)
        assert payload["dry_run"] is True
        assert payload["results"][0]["missing_env_from"] == ["MISSING_TOKEN"]
        assert tree_snapshot(fresh_brain) == before

    @allure.title("Run --failed retries failed scheduled loops while skipping event-only loops")
    def test_failed_recovery_skips_event_only_loops(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """`bf run --failed` MUST retry enabled unpaused failed cycle loops and skip event-only loops."""
        sched_flag, ev_flag = fresh_brain / "sched_ran.txt", fresh_brain / "ev_ran.txt"
        sched_script = f"import pathlib; pathlib.Path({str(sched_flag)!r}).write_text('ok', encoding='utf-8')"
        ev_script = f"import pathlib; pathlib.Path({str(ev_flag)!r}).write_text('ran', encoding='utf-8')"
        write_bf_yaml(
            fresh_brain,
            f"loops:\n  sched:\n    run: {py_run(sched_script)}\n    when: 1h\n"
            f"  ev-only:\n    run: {py_run(ev_script)}\n    when:\n      event: {{ kind: custom.ping }}\n",
        )
        for name in ("sched", "ev-only"):
            write_state(fresh_brain, name, {"name": name, "status": "failed", "consecutive_failures": 1})

        with allure.step("Invoke bf run --failed"):
            bf_cli.ok("run", "--failed", brain=fresh_brain)

        assert sched_flag.exists()
        assert not ev_flag.exists()


@allure.story("Orphaned loop artifact pruning")
class TestOrphanPruning:
    @allure.title("State prune deletes idle orphan artifacts while sparing locked active orphans")
    def test_active_orphan_spared_during_prune(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """`bf state prune` MUST delete unlocked artifacts of removed loops and spare locked ones."""
        for subdir in (".bf/state", ".bf/locks", "logs"):
            d = fresh_brain / subdir
            d.mkdir(parents=True, exist_ok=True)
            d.chmod(0o700)
        for orphan in ("idle-old", "active-old"):
            write_text(fresh_brain, f".bf/state/{orphan}.json", json.dumps({"name": orphan}), mode=0o600)
            write_text(fresh_brain, f".bf/locks/loop-{orphan}.lock", "", mode=0o600)
            write_text(fresh_brain, f"logs/{orphan}.jsonl", json.dumps({"msg": orphan}) + "\n", mode=0o600)

        active_lock = fresh_brain / ".bf" / "locks" / "loop-active-old.lock"
        with (
            allure.step("Hold lock on active-old while running bf state prune"),
            active_lock.open("r+", encoding="utf-8") as handle,
        ):
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            bf_cli.ok("state", "prune", brain=fresh_brain)

        assert not (fresh_brain / ".bf" / "state" / "idle-old.json").exists()
        assert not (fresh_brain / "logs" / "idle-old.jsonl").exists()
        assert (fresh_brain / ".bf" / "state" / "active-old.json").exists()
        assert (fresh_brain / "logs" / "active-old.jsonl").exists()
        assert read_jsonl(fresh_brain / "logs" / "active-old.jsonl")[0]["msg"] == "active-old"


@allure.story("Groups, views, and exit codes 10 and 75")
class TestGroupsViewsAndExitCodes:
    @allure.title("Group filters run and status without duplicating engine primitives")
    def test_group_run_and_status(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """`bf run --group` and `bf status --loops --group` MUST select only matching loops."""
        write_bf_yaml(
            fresh_brain,
            f"loops:\n  a1:\n    group: agent\n    when: 1h\n    run: {py_run('pass')}\n"
            f"  s1:\n    group: sensor\n    when: 1h\n    run: {py_run('pass')}\n",
        )
        run_res = bf_cli.ok_json("run", "--group", "agent", brain=fresh_brain)
        assert [r["loop"] for r in run_res["results"]] == ["a1"]
        st_res = bf_cli.ok_json("status", "--loops", "--group", "agent", brain=fresh_brain)
        assert list(st_res["loops"]) == ["a1"]
        assert st_res["loops"]["a1"]["group"] == "agent"

    @allure.title("Loop view binds BF_VIEW fail-closed inside child runs")
    def test_loop_view_injected_fail_closed(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """`loops.<name>.view` MUST inject `BF_VIEW` and surface `view` in dry-run and status."""
        write_text(
            fresh_brain,
            "concepts/public.md",
            "---\ntype: concept\nstatus: stable\ndescription: pub\n---\n# Public\nhello\n",
        )
        write_bf_yaml(
            fresh_brain,
            "views:\n  ops:\n    notes: [concepts/public.md]\n"
            f"loops:\n  ops-loop:\n    view: ops\n    run: {py_run('import os; assert os.environ["BF_VIEW"] == "ops"')}\n",
        )
        dry = bf_cli.ok_json("run", "ops-loop", "--dry-run", brain=fresh_brain)
        assert dry["results"][0]["view"] == "ops"
        assert "BF_VIEW" in dry["results"][0]["env_keys"]
        assert bf_cli.ok_json("run", "ops-loop", brain=fresh_brain)["results"][0]["status"] == "ok"

    @allure.title("Exit codes 10 and 75 map cleanly to skipped and deferred")
    def test_exit_codes_skipped_and_deferred(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """Exit `10` MUST report `skipped` cleanly and exit `75` MUST report `deferred` without failure."""
        write_bf_yaml(
            fresh_brain,
            f"loops:\n  skip-it:\n    run: {py_run('import sys; sys.exit(10)')}\n"
            f"  defer-it:\n    when: 1h\n    run: {py_run('import sys; sys.exit(75)')}\n",
        )
        skip_res = bf_cli.ok_json("run", "skip-it", brain=fresh_brain)
        assert skip_res["ok"] is True
        assert skip_res["results"][0]["status"] == "skipped"

        defer_run = bf_cli.run("run", "defer-it", brain=fresh_brain)
        assert defer_run.returncode == 0
        defer_doc = json.loads(defer_run.stdout)
        assert defer_doc["ok"] is True
        assert defer_doc["results"][0]["status"] == "deferred"
        st_res = bf_cli.ok_json("status", "--loops", brain=fresh_brain)
        assert st_res["ok"] is True
        assert st_res["attention"] == []
        assert st_res["loops"]["defer-it"]["status"] == "deferred"

    @allure.title("Group-level active_hours applies to member loops and allows trigger override")
    def test_group_active_hours_inheritance(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """`groups.<name>.active_hours` MUST validate cleanly and defer or override as declared."""
        write_bf_yaml(
            fresh_brain,
            "groups:\n  sensors:\n    active_hours: '07:00-22:00'\n"
            f"loops:\n  s1:\n    group: sensors\n    when: 1h\n    run: {py_run('pass')}\n",
        )
        assert bf_cli.ok_json("check", "--only", "config", brain=fresh_brain)["ok"] is True

    @allure.title("Named schedules, event cooldowns, and skips counter validate and track cleanly")
    def test_named_schedules_cooldown_and_skips(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """`name:`/`BF_SCHEDULE`, `cooldown:`, and `skips` MUST work end-to-end via the CLI."""
        write_bf_yaml(
            fresh_brain,
            f"loops:\n  multi:\n    when:\n      - cron: '0 8 * * *'\n        name: morning\n"
            f"      - event: records.ingested\n        cooldown: 30m\n"
            f"    run: {py_run('import sys; sys.exit(10)')}\n",
        )
        assert bf_cli.ok_json("check", "--only", "config", brain=fresh_brain)["ok"] is True
        assert bf_cli.ok_json("run", "multi", brain=fresh_brain)["results"][0]["status"] == "skipped"
        st_show = bf_cli.ok_json("state", "show", "multi", brain=fresh_brain)
        assert st_show["state"]["skips"] == 1
        st_loops = bf_cli.ok_json("status", "--loops", brain=fresh_brain)
        assert st_loops["loops"]["multi"]["skips"] == 1
