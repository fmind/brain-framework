"""Black-box acceptance specs for the append-only event bus, predicates, debounce, retries, and cursors."""

from __future__ import annotations

import json
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path

import allure
from tests.acceptance.harness import BfCli, py_run, read_jsonl, tree_snapshot, write_bf_yaml

pytestmark = allure.feature("Events")


@allure.story("Append-only event bus")
class TestAppendOnlyEventBus:
    @allure.title("Deduped event appends once and returns deduped=true on retry")
    def test_deduped_event_appended_once(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """`bf emit --dedupe` MUST deduplicate on `(kind, source, data.id)` and write `0600` `events.jsonl`."""
        with allure.step("Emit loop.wake with --dedupe twice"):
            first = bf_cli.ok_json(
                "emit", "loop.wake", "--source", "triage", "--data", '{"id":"w1"}', "--dedupe", brain=fresh_brain
            )
            second = bf_cli.ok_json(
                "emit", "loop.wake", "--source", "triage", "--data", '{"id":"w1"}', "--dedupe", brain=fresh_brain
            )

        assert (first["deduped"], second["deduped"]) == (False, True)
        events_path = fresh_brain / ".bf" / "state" / "events.jsonl"
        assert stat.S_IMODE(events_path.lstat().st_mode) == 0o600
        assert len([row for row in read_jsonl(events_path) if row["kind"] == "loop.wake"]) == 1

        with allure.step("Inspect event bus read-only via bf events"):
            before = tree_snapshot(fresh_brain)
            listed = bf_cli.ok("events", "--kind", "loop.wake", "--format", "jsonl", brain=fresh_brain)
            assert len(listed.jsonl()) == 1
            assert tree_snapshot(fresh_brain) == before


@allure.story("Pure-Python predicates and debounce")
class TestPredicatesAndDebounce:
    @allure.title("Burst of matching events coalesces after debounce and filters non-matching events")
    def test_where_predicates_and_debounce_coalescing(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """`where:` predicates MUST evaluate in pure Python and `debounce:` MUST coalesce bursts onto `stdin`."""
        capture_file = fresh_brain / "captured.jsonl"
        script = (
            f"import pathlib, sys; pathlib.Path({str(capture_file)!r}).write_text(sys.stdin.read(), encoding='utf-8')"
        )
        write_bf_yaml(
            fresh_brain,
            f"loops:\n  handler:\n    run: {py_run(script)}\n    when:\n      event:\n"
            "        kind: loop.message\n        source: chat\n        where:\n"
            "          data.direct: true\n          data.channel: { prefix: 'ops-' }\n      debounce: 30s\n",
        )
        # Anchor the loop cursor before emitting our test burst.
        bf_cli.ok("state", "reset", "handler", brain=fresh_brain)

        with allure.step("Emit two matching events and one non-matching event"):
            for payload in (
                '{"direct":true,"channel":"ops-prod","n":1}',
                '{"direct":false,"channel":"ops-prod","n":2}',
                '{"direct":true,"channel":"ops-stage","n":3}',
            ):
                bf_cli.ok("emit", "loop.message", "--source", "chat", "--data", payload, brain=fresh_brain)

        with allure.step("Verify bf run --due holds the burst during debounce"):
            assert bf_cli.ok_json("run", "--due", brain=fresh_brain)["ran"] == 0
            assert not capture_file.exists()

        with allure.step("Once past the quiet period, bf run --due runs once with coalesced matching events on stdin"):
            ev_file = fresh_brain / ".bf" / "state" / "events.jsonl"
            past = (datetime.now(UTC) - timedelta(seconds=60)).strftime("%Y-%m-%dT%H:%M:%SZ")
            aged = [json.dumps({**ev, "time": past}, separators=(",", ":")) + "\n" for ev in read_jsonl(ev_file)]
            ev_file.write_text("".join(aged), encoding="utf-8")
            assert bf_cli.ok_json("run", "--due", brain=fresh_brain)["ran"] == 1

        assert [ev["data"]["n"] for ev in read_jsonl(capture_file)] == [1, 3]


@allure.story("Self-loop guard and retry isolation")
class TestSelfLoopAndRetries:
    @allure.title("Dead-lettered event loop after 3 retries spares periodic schedules")
    def test_dead_lettered_event_spares_schedule(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """Event loops MUST dead-letter after 3 consecutive retries while leaving scheduled loops unaffected."""
        write_bf_yaml(
            fresh_brain,
            f"loops:\n  failing-ev:\n    run: {py_run('import sys; sys.exit(1)')}\n"
            f"    when:\n      event: {{ kind: custom.work }}\n"
            f"  periodic:\n    run: {py_run('pass')}\n    when: 1m\n",
        )
        bf_cli.ok("state", "reset", "--all", brain=fresh_brain)
        bf_cli.ok("emit", "custom.work", "--data", '{"id":"job-1"}', brain=fresh_brain)

        state_file = fresh_brain / ".bf" / "state" / "failing-ev.json"
        with allure.step("Drive 3 consecutive event retry failures"):
            for attempt in range(3):
                if attempt > 0:
                    # Age last_event_end/last_end past retry backoff so the black-box CLI runs retries immediately.
                    doc = json.loads(state_file.read_text(encoding="utf-8"))
                    past = (datetime.now(UTC) - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
                    doc["last_event_end"] = doc["last_end"] = past
                    state_file.write_text(json.dumps(doc), encoding="utf-8")
                assert bf_cli.run("run", "--due", brain=fresh_brain).returncode == 1

        with allure.step("Confirm dead_lettered incremented while scheduled loop ran cleanly"):
            status = bf_cli.ok_json("status", "--loops", brain=fresh_brain)
            assert status["loops"]["failing-ev"]["dead_lettered"] == 1
            assert status["loops"]["periodic"]["runs"] >= 1
            assert status["loops"]["periodic"]["status"] == "ok"

    @allure.title("Self-sourced loop.succeeded event does not re-trigger the same loop")
    def test_self_loop_guard_suppresses_own_events(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """Event loops MUST ignore self-sourced `loop.succeeded` unless `source:` explicitly names the loop."""
        write_bf_yaml(
            fresh_brain,
            f"loops:\n  echo-self:\n    run: {py_run('pass')}\n    when:\n      event: {{ kind: loop.succeeded }}\n",
        )
        bf_cli.ok("state", "reset", "echo-self", brain=fresh_brain)

        with allure.step("Run echo-self manually once, emitting loop.succeeded from echo-self"):
            bf_cli.ok("run", "echo-self", brain=fresh_brain)

        with allure.step("Confirm bf run --due does not re-trigger echo-self on its own event"):
            assert bf_cli.ok_json("run", "--due", brain=fresh_brain)["ran"] == 0


@allure.story("Explicit cursor anchoring")
class TestCursorAnchoring:
    @allure.title("State reset anchors cursor at current bus head without replaying history")
    def test_reset_skips_historical_events(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """`bf state reset` MUST anchor at current `event_seq` head and never replay old events."""
        capture_file = fresh_brain / "replayed.txt"
        script = f"import pathlib; pathlib.Path({str(capture_file)!r}).write_text('ran', encoding='utf-8')"
        write_bf_yaml(
            fresh_brain,
            f"loops:\n  triage:\n    run: {py_run(script)}\n    when:\n      event: {{ kind: custom.old }}\n",
        )
        with allure.step("Emit historical events before resetting triage"):
            last_seq = 0
            for idx in range(3):
                last_seq = bf_cli.ok_json("emit", "custom.old", "--data", json.dumps({"n": idx}), brain=fresh_brain)[
                    "event"
                ]["seq"]

        with allure.step("Reset triage state and verify cursor anchors at head"):
            bf_cli.ok("state", "reset", "triage", brain=fresh_brain)
            assert bf_cli.ok_json("state", "show", "triage", brain=fresh_brain)["state"]["event_seq"] == last_seq

        with allure.step("Run bf run --due and verify old events are not replayed"):
            assert bf_cli.ok_json("run", "--due", brain=fresh_brain)["ran"] == 0
            assert not capture_file.exists()
