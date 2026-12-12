"""Black-box acceptance specs for `bf watch` supervision, locking, signals, hot-reload, and JSONL output."""

from __future__ import annotations

import json
import os
import signal
import sys
import time
from contextlib import suppress
from pathlib import Path

import allure
from tests.acceptance.harness import (
    BfCli,
    py_run,
    stop_process,
    wait_for_jsonl_event,
    wait_until,
    write_bf_yaml,
    write_text,
)

pytestmark = allure.feature("Watch")


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


@allure.story("Single-supervisor stdlib polling")
class TestSingleSupervisor:
    @allure.severity(allure.severity_level.CRITICAL)
    @allure.title("Duplicate bf watch process is rejected while watch lock is held")
    def test_duplicate_supervisor_rejected(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """Only one `bf watch` process MUST supervise a brain at a time; a duplicate MUST exit `1`."""
        proc = bf_cli.spawn("watch", "--format", "jsonl", brain=fresh_brain)
        try:
            with allure.step("Wait for first bf watch supervisor to start"):
                wait_for_jsonl_event(proc, lambda ev: ev.get("message") == "watch.started")

            with allure.step("Attempt to start a second bf watch against the same brain"):
                dup = bf_cli.run("watch", "--format", "jsonl", brain=fresh_brain)
                assert dup.returncode == 1

            assert proc.poll() is None
        finally:
            stop_process(proc, sig=signal.SIGTERM)


@allure.story("Live pause, reload, and daemon lifecycle")
class TestWatchLifecycle:
    @allure.severity(allure.severity_level.CRITICAL)
    @allure.title("SIGTERM drains daemon process group cleanly and exits 143")
    def test_clean_shutdown_on_sigterm(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """`SIGTERM` MUST terminate supervised daemon process groups cleanly and exit `143`."""
        pid_file = fresh_brain / "daemon.pid"
        write_text(
            fresh_brain,
            "scripts/daemon.py",
            (
                "import os, pathlib, signal, sys, time\n"
                f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()), encoding='utf-8')\n"
                "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
                "sys.stderr.write('daemon-ready\\n'); sys.stderr.flush()\n"
                "while True:\n"
                "    time.sleep(0.1)\n"
            ),
        )
        write_bf_yaml(
            fresh_brain,
            f"loops:\n  live-daemon:\n    run: [{json.dumps(sys.executable)}, scripts/daemon.py]\n    mode: daemon\n",
        )

        proc = bf_cli.spawn("watch", "--format", "jsonl", brain=fresh_brain)
        daemon_pid: int | None = None
        try:
            with allure.step("Wait for daemon startup event and pidfile"):
                wait_for_jsonl_event(
                    proc, lambda ev: ev.get("message") == "watch.daemon" and ev.get("state") == "started"
                )
                assert wait_until(lambda: pid_file.exists() and pid_file.read_text(encoding="utf-8").strip().isdigit())
                daemon_pid = int(pid_file.read_text(encoding="utf-8").strip())

            with allure.step("Send SIGTERM to bf watch"):
                rc = stop_process(proc, sig=signal.SIGTERM)

            assert rc == 143
            assert wait_until(lambda: not _pid_alive(daemon_pid), timeout=3.0)
        finally:
            stop_process(proc, sig=signal.SIGTERM)
            if daemon_pid is not None and _pid_alive(daemon_pid):
                with suppress(OSError):
                    os.killpg(daemon_pid, signal.SIGKILL)

    @allure.title("Editing a brain-confined daemon script reconciles and restarts the daemon live")
    def test_script_edit_reconciles_daemon_live(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """`bf watch` MUST detect edits to declared brain-confined daemon scripts and restart them cleanly."""
        ver_file = fresh_brain / "daemon_version.txt"

        def _daemon_src(ver: str) -> str:
            return (
                f"#!{sys.executable}\nimport pathlib, signal, sys, time\n"
                f"pathlib.Path({str(ver_file)!r}).write_text({ver!r}, encoding='utf-8')\n"
                "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\nwhile True:\n    time.sleep(0.1)\n"
            )

        daemon_script = write_text(fresh_brain, "bin/live_daemon.py", _daemon_src("v1"), mode=0o700)
        write_bf_yaml(fresh_brain, "loops:\n  reloader:\n    run: [bin/live_daemon.py]\n    mode: daemon\n")

        proc = bf_cli.spawn("watch", "--format", "jsonl", brain=fresh_brain)
        try:
            with allure.step("Wait for initial daemon version v1"):
                wait_for_jsonl_event(
                    proc, lambda ev: ev.get("message") == "watch.daemon" and ev.get("state") == "started"
                )
                assert wait_until(lambda: ver_file.exists() and ver_file.read_text(encoding="utf-8") == "v1")

            with allure.step("Edit bin/live_daemon.py to v2 while bf watch stays running"):
                # Bump mtime past filesystem timestamp granularity so stdlib polling notices immediately.
                daemon_script.write_text(_daemon_src("v2"), encoding="utf-8")
                future = time.time() + 2.0
                os.utime(daemon_script, (future, future))
                wait_for_jsonl_event(
                    proc, lambda ev: ev.get("message") == "watch.daemon" and ev.get("state") == "started", timeout=10.0
                )
                assert wait_until(lambda: ver_file.read_text(encoding="utf-8") == "v2")
                assert proc.poll() is None
        finally:
            stop_process(proc, sig=signal.SIGTERM)

    @allure.title("SIGUSR1 triggers immediate deadlock-free recovery of failed scheduled loops")
    def test_sigusr1_triggers_recovery_sweep(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """`SIGUSR1` MUST emit `watch.recover` (`reason="signal"`) and retry failed scheduled loops without exiting."""
        healthy_flag = fresh_brain / "allow_ok.txt"
        script = f"import pathlib, sys; sys.exit(0 if pathlib.Path({str(healthy_flag)!r}).exists() else 1)"
        write_bf_yaml(fresh_brain, f"loops:\n  flaky:\n    run: {py_run(script)}\n    when: 1h\n")

        proc = bf_cli.spawn("watch", "--format", "jsonl", brain=fresh_brain)
        try:
            with allure.step("Wait for initial scheduled loop failure"):
                wait_for_jsonl_event(
                    proc,
                    lambda ev: (
                        ev.get("message") == "watch.loop" and ev.get("loop") == "flaky" and ev.get("ok") is False
                    ),
                    timeout=10.0,
                )

            with allure.step("Enable loop success and send SIGUSR1 to bf watch"):
                healthy_flag.write_text("ok", encoding="utf-8")
                proc.send_signal(signal.SIGUSR1)
                rec_ev, _ = wait_for_jsonl_event(
                    proc,
                    lambda ev: ev.get("message") == "watch.recover" and ev.get("reason") == "signal",
                    timeout=10.0,
                )
                assert rec_ev["ok"] is True
                done_ev, _ = wait_for_jsonl_event(
                    proc,
                    lambda ev: ev.get("message") == "watch.loop" and ev.get("loop") == "flaky" and ev.get("ok") is True,
                    timeout=10.0,
                )
                assert done_ev["ok"] is True
                assert proc.poll() is None
        finally:
            stop_process(proc, sig=signal.SIGTERM)

    @allure.title("Pause and resume toggle loop scheduling live without editing bf.yaml")
    def test_pause_and_resume_toggle_live(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """`bf pause` and `bf resume` MUST toggle loop pause state without modifying `bf.yaml`."""
        write_bf_yaml(fresh_brain, f"loops:\n  poller:\n    run: {py_run('pass')}\n    when: 1h\n")
        bf_yaml_before = (fresh_brain / "bf.yaml").read_text(encoding="utf-8")

        with allure.step("Pause poller for 1h and confirm bf run --due skips it"):
            bf_cli.ok("pause", "poller", "--for", "1h", brain=fresh_brain)
            assert bf_cli.ok_json("state", "show", "poller", brain=fresh_brain)["state"]["paused"] is True
            assert bf_cli.ok_json("run", "--due", brain=fresh_brain)["ran"] == 0

        with allure.step("Resume poller and confirm bf run --due executes it while bf.yaml stays untouched"):
            bf_cli.ok("resume", "poller", brain=fresh_brain)
            assert bf_cli.ok_json("state", "show", "poller", brain=fresh_brain)["state"]["paused"] is False
            assert bf_cli.ok_json("run", "--due", brain=fresh_brain)["ran"] == 1
            assert (fresh_brain / "bf.yaml").read_text(encoding="utf-8") == bf_yaml_before


@allure.story("Adaptive output modes")
class TestAdaptiveWatchOutput:
    @allure.title("Piped bf watch under --format auto emits valid JSONL with no ANSI escape codes")
    def test_piped_watch_emits_jsonl_without_ansi(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """Non-TTY `stdout` under `--format auto` MUST emit clean JSONL lines with zero ANSI escapes."""
        proc = bf_cli.spawn("watch", "--format", "auto", brain=fresh_brain)
        try:
            first_line = proc.read_line(timeout=10.0)
            assert first_line is not None
            assert "\x1b" not in first_line
            parsed = json.loads(first_line)
            assert parsed["message"] == "watch.started"
            assert parsed["ok"] is True
        finally:
            stop_process(proc, sig=signal.SIGTERM)
