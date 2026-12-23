"""Unit and headless Textual pilot tests for the `bf watch` cockpit (`bf.tui` and `bf.tui_data`)."""

from __future__ import annotations

import asyncio
import json
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from tests.conftest import make_brain

from bf import cli, cli_parser, config, events, models, tui, tui_data, watch
from bf.storage import private_dir

NOW = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)


def _sample_loops_map() -> dict[str, dict[str, Any]]:
    return {
        "zeta-disabled": {
            "enabled": False,
            "mode": "cycle",
            "status": "idle",
            "group": "ops",
            "trigger": "every 1h",
            "description": "Retired sensor",
            "runs": 0,
            "failures": 0,
            "consecutive_failures": 0,
        },
        "alpha-ok": {
            "enabled": True,
            "mode": "cycle",
            "status": "ok",
            "group": "feeds",
            "trigger": "every 15m",
            "last_end": "2026-12-20T11:55:00Z",
            "duration_ms": 250,
            "runs": 10,
            "failures": 1,
            "consecutive_failures": 0,
            "last_run": {"records": 5, "added": 2},
        },
        "beta-failed": {
            "enabled": True,
            "mode": "cycle",
            "status": "failed",
            "group": "feeds",
            "pool": "slow",
            "trigger": "every 5m",
            "last_end": "2026-12-20T11:59:00Z",
            "duration_ms": 4200,
            "runs": 8,
            "failures": 3,
            "consecutive_failures": 3,
            "error": "upstream timeout [504]",
            "reasons": ["failed"],
        },
        "gamma-daemon": {
            "enabled": True,
            "mode": "daemon",
            "status": "running",
            "group": "ops",
            "trigger": "daemon (chat.msg)",
            "last_start": "2026-12-20T11:50:00Z",
            "runs": 1,
            "failures": 0,
            "consecutive_failures": 0,
            "description": "Live listener",
        },
        "delta-paused": {
            "enabled": True,
            "mode": "cycle",
            "status": "paused",
            "group": "ops",
            "trigger": "every 30m",
            "paused": True,
            "paused_until": "2026-12-20T14:00:00Z",
            "runs": 2,
            "failures": 0,
            "consecutive_failures": 0,
        },
        "eps-idle": {
            "enabled": True,
            "mode": "cycle",
            "status": "idle",
            "group": "feeds",
            "trigger": "manual",
            "runs": 0,
            "failures": 0,
            "consecutive_failures": 0,
            "description": "Manual export",
        },
    }


def _make_rich_brain(tmp_path: Path) -> Path:
    brain = make_brain(
        tmp_path,
        "cockpit",
        yaml_extra=(
            "loops:\n"
            "  alpha-ok:\n"
            "    run: ['true']\n"
            "    group: feeds\n"
            "    when: 15m\n"
            "    description: Healthy feed\n"
            "  beta-failed:\n"
            "    run: ['false']\n"
            "    group: feeds\n"
            "    when: 5m\n"
            "    description: Flaky upstream\n"
            "  gamma-daemon:\n"
            "    run: ['true']\n"
            "    mode: daemon\n"
            "    group: ops\n"
            "    emit: chat.msg\n"
            "    description: Live listener\n"
            "  zeta-disabled:\n"
            "    run: ['true']\n"
            "    enabled: false\n"
            "    group: ops\n"
            "    description: Disabled job\n"
        ),
    ).root
    store = config.select(str(brain))
    now_dt = datetime.now(UTC)
    recent_ok = (now_dt - timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    recent_fail = (now_dt - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    recent_run = (now_dt - timedelta(minutes=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    st_dir = private_dir(store, ".bf", "state")
    st_dir.write(
        "alpha-ok.json",
        json.dumps(
            {
                "status": "ok",
                "runs": 5,
                "failures": 0,
                "consecutive_failures": 0,
                "duration_ms": 180,
                "last_end": recent_ok,
                "last_success": recent_ok,
                "last_run": {"records": 4, "added": 1},
            }
        ).encode(),
    )
    long_err_pad = "x" * 240
    long_log_pad = "y" * 240
    st_dir.write(
        "beta-failed.json",
        json.dumps(
            {
                "status": "failed",
                "runs": 4,
                "failures": 2,
                "consecutive_failures": 2,
                "duration_ms": 2100,
                "last_end": recent_fail,
                "error": f"bad token [abc] ghp_1234567890abcdefghijklmnopqrstuvwx {long_err_pad} END_ERR_MARKER",
            }
        ).encode(),
    )
    st_dir.write(
        "gamma-daemon.json",
        json.dumps({"status": "running", "runs": 1, "last_start": recent_run}).encode(),
    )
    logs_dir = private_dir(store, "logs")
    logs_dir.write(
        "beta-failed.jsonl",
        (
            json.dumps(
                {
                    "time": "2026-12-20T11:59:00Z",
                    "severity": "ERROR",
                    "message": "loop.failed",
                    "exit_code": 1,
                    "duration_ms": 2100,
                    "error": f"boom [markup] ghp_1234567890abcdefghijklmnopqrstuvwx {long_log_pad} END_LOG_MARKER",
                }
            )
            + "\n"
        ).encode(),
    )
    logs_dir.write(
        "alpha-ok.jsonl",
        (
            json.dumps(
                {
                    "time": "2026-12-20T11:58:00Z",
                    "severity": "INFO",
                    "message": "loop.ok",
                    "exit_code": 0,
                    "duration_ms": 180,
                }
            )
            + "\n"
        ).encode(),
    )
    events.append_event(store, "loop.ok", "alpha-ok", {"added": 1})
    events.append_event(store, "loop.failed", "beta-failed", {"code": 504})
    return brain


def test_sort_urgency_puts_disabled_last_and_nothing_hidden() -> None:
    rows = tui_data.build_loop_rows(_sample_loops_map(), now=NOW)
    ordered = tui_data.sort_loops(rows, key="urgency")
    assert [r.name for r in ordered] == [
        "beta-failed",
        "gamma-daemon",
        "alpha-ok",
        "delta-paused",
        "eps-idle",
        "zeta-disabled",
    ]
    assert ordered[-1].state == "disabled"
    assert [r.name for r in tui_data.sort_loops(rows, key="name")] == sorted(r.name for r in rows)
    assert tui_data.sort_loops(rows, key="duration")[0].name == "beta-failed"
    assert tui_data.sort_loops(rows, key="failures")[0].name == "beta-failed"
    assert tui_data.sort_loops(rows, key="recent")[0].name == "beta-failed"
    assert next(r.name for r in tui_data.sort_loops(rows, key="urgency", reverse=True)) == "zeta-disabled"


def test_filters_for_loops_events_and_logs() -> None:
    rows = tui_data.build_loop_rows(_sample_loops_map(), now=NOW)
    assert [r.name for r in tui_data.filter_loops(rows, state="attention")] == ["beta-failed"]
    assert [r.name for r in tui_data.filter_loops(rows, state="disabled")] == ["zeta-disabled"]
    assert [r.name for r in tui_data.filter_loops(rows, state="running")] == ["gamma-daemon"]
    assert [r.name for r in tui_data.filter_loops(rows, state="ok")] == ["alpha-ok"]
    assert [r.name for r in tui_data.filter_loops(rows, state="paused")] == ["delta-paused"]
    assert [r.name for r in tui_data.filter_loops(rows, state="idle")] == ["eps-idle"]
    assert [r.name for r in tui_data.filter_loops(rows, group="ops", mode="daemon")] == ["gamma-daemon"]
    assert [r.name for r in tui_data.filter_loops(rows, search="timeout 504")] == ["beta-failed"]

    ev_items = [
        {"seq": 1, "kind": "loop.ok", "source": "alpha", "data": {"msg": "fine"}},
        {"seq": 2, "kind": "loop.failed", "source": "beta", "data": {"msg": "boom"}},
    ]
    assert [e["seq"] for e in tui_data.filter_events(ev_items, kind="loop.failed")] == [2]
    assert [e["seq"] for e in tui_data.filter_events(ev_items, search="fine")] == [1]

    log_items = [
        {"loop": "alpha", "severity": "INFO", "message": "loop.ok", "exit_code": 0},
        {"loop": "beta", "severity": "ERROR", "message": "loop.failed", "exit_code": 1, "error": "timeout"},
    ]
    assert [it["loop"] for it in tui_data.filter_logs(log_items, errors_only=True)] == ["beta"]
    assert [it["loop"] for it in tui_data.filter_logs(log_items, loop="alpha")] == ["alpha"]
    assert [it["loop"] for it in tui_data.filter_logs(log_items, search="timeout")] == ["beta"]


def test_adaptive_refresh_interval() -> None:
    assert tui_data.adaptive_refresh_interval(has_running=True, has_attention=False) == tui_data.REFRESH_ACTIVE
    assert tui_data.adaptive_refresh_interval(has_running=False, has_attention=False, changed=True) == (
        tui_data.REFRESH_ACTIVE
    )
    assert tui_data.adaptive_refresh_interval(has_running=False, has_attention=True) == tui_data.REFRESH_ATTENTION
    assert tui_data.adaptive_refresh_interval(has_running=False, has_attention=False) == tui_data.REFRESH_IDLE


def test_load_snapshot_is_read_only_and_caches_corpus(tmp_path: Path) -> None:
    brain = _make_rich_brain(tmp_path)
    store = config.select(str(brain))
    before = {str(p.relative_to(brain)): p.read_bytes() for p in sorted(brain.rglob("*")) if p.is_file()}
    snap1, cache1 = tui_data.load_snapshot(store, now=NOW)
    snap2, cache2 = tui_data.load_snapshot(store, corpus_cache=cache1, now=NOW)
    after = {str(p.relative_to(brain)): p.read_bytes() for p in sorted(brain.rglob("*")) if p.is_file()}
    assert after == before
    assert cache1 is not None
    assert cache2 == cache1
    assert snap1.brain == "cockpit"
    assert snap1.has_attention is True
    assert snap1.events_seq >= 2
    assert len(snap1.loops) == 4
    assert snap1.groups == ("feeds", "ops")
    assert snap2.fingerprint == snap1.fingerprint
    assert snap1.events[0]["kind"] == "loop.failed"
    assert snap1.logs[0]["loop"] == "beta-failed"
    assert "ghp_" not in json.dumps(snap1.logs)


def test_bf_watch_supervisor_tui_hooks_and_no_ui_subcommand(tmp_path: Path) -> None:
    brain = _make_rich_brain(tmp_path)
    store = config.select(str(brain))
    assert cli.run(["ui", "--brain", str(brain)]) == 2

    cfg = config.load(store)
    sup = watch._WatchSupervisor(store, cfg, fmt="jsonl", stop_event=threading.Event(), color=False)  # noqa: SLF001
    assert sup._can_run_tui() is False  # noqa: SLF001

    quit_calls: list[bool] = []
    dirty_ev = threading.Event()
    stop_flag = [False]

    async def _exercise_hooks() -> None:
        app = tui.create_app(
            [store],
            auto_refresh=False,
            should_stop=lambda: stop_flag[0],
            dirty_event=dirty_ev,
            on_quit=lambda: quit_calls.append(True),
        )
        async with app.run_test(size=(120, 34)) as pilot:
            await pilot.pause(0.2)
            dirty_ev.set()
            await pilot.pause(0.35)
            assert not dirty_ev.is_set()
            stop_flag[0] = True
            await pilot.pause(0.35)
            assert not app.is_running

    asyncio.run(_exercise_hooks())
    assert quit_calls


def test_theme_detection_helpers(monkeypatch: pytest.MonkeyPatch) -> None:
    assert tui_data.parse_osc11_theme(b"\x1b]11;rgb:ffff/ffff/ffff\x07") == "light"
    assert tui_data.parse_osc11_theme(b"\x1b]11;rgb:1e1e/1e1e/1e1e\x1b\\") == "dark"
    assert tui_data.parse_osc11_theme(b"\x1b]11;rgb:f0/f0/f0\x07") == "light"
    assert tui_data.parse_osc11_theme(b"garbage") is None
    assert tui_data.parse_osc11_theme(b"") is None

    assert tui_data.parse_colorfgbg_theme("0;15") == "light"
    assert tui_data.parse_colorfgbg_theme("15;0") == "dark"
    assert tui_data.parse_colorfgbg_theme("0;default;7") == "light"
    assert tui_data.parse_colorfgbg_theme("15;8") == "dark"
    assert tui_data.parse_colorfgbg_theme("invalid") is None
    assert tui_data.parse_colorfgbg_theme("") is None

    monkeypatch.setenv("COLORFGBG", "0;15")
    assert tui_data.resolve_theme("dark", probe=False) == "dark"
    assert tui_data.resolve_theme("auto", probe=False) == "light"
    monkeypatch.delenv("COLORFGBG", raising=False)
    assert tui_data.resolve_theme("light", probe=False) == "light"
    assert tui_data.resolve_theme("auto", probe=False) == "dark"


def test_watch_cli_theme_option() -> None:
    parser = cli_parser.build_parser()
    assert parser.parse_args(["watch"]).theme == "auto"
    assert parser.parse_args(["watch", "--theme", "light"]).theme == "light"
    assert parser.parse_args(["watch", "--theme", "dark"]).theme == "dark"
    assert parser.parse_args(["watch", "--theme", "auto"]).theme == "auto"


def test_textual_cockpit_navigation_filters_sort_tabs_and_redaction(tmp_path: Path) -> None:
    from textual.containers import VerticalScroll
    from textual.widgets import DataTable, Footer, Input, Select, Static, Switch, TabbedContent

    brain = _make_rich_brain(tmp_path)
    store = config.select(str(brain))

    async def _exercise() -> None:
        app = tui.create_app([store], no_color=False, auto_refresh=False, theme="light")
        async with app.run_test(size=(120, 34)) as pilot:
            await pilot.pause(0.2)

            # Native ANSI light theme active with no truecolor escapes.
            assert app.theme == "terminal-light"
            assert app.current_theme.ansi is True
            assert app.current_theme.dark is False
            assert app.native_ansi_color is True
            with app.console.capture() as cap:
                app.console.print(app.screen._compositor)  # noqa: SLF001
            rendered_ansi = cap.get()
            assert "38;2;" not in rendered_ansi
            assert "48;2;" not in rendered_ansi

            # Toggle theme with `t`.
            await pilot.press("t")
            await pilot.pause(0.1)
            assert app.theme == "terminal-dark"
            assert app.current_theme.dark is True
            assert app.current_theme.ansi is True
            await pilot.press("t")
            await pilot.pause(0.1)
            assert app.theme == "terminal-light"

            # Sleek DOM: no Select/Switch chrome, hidden search input, no palette button.
            assert len(app.query(Select)) == 0
            assert len(app.query(Switch)) == 0
            loops_search = app.query_one("#loops-search", Input)
            assert not loops_search.has_class("visible")
            assert app.query_one(Footer).show_command_palette is False

            # Default: urgency sort with disabled loop at the very end, nothing hidden.
            tbl = app.query_one("#loops-table", DataTable)
            row_keys = [str(r.key.value) for r in tbl.ordered_rows]
            assert row_keys == ["beta-failed", "gamma-daemon", "alpha-ok", "zeta-disabled"]

            # Columns auto-size beyond header lengths.
            col_widths = {str(col.key.value): col.content_width for col in tbl.ordered_columns}
            assert col_widths["loop"] >= len("beta-failed")
            assert col_widths["detail"] > 20

            # Detail pane renders un-truncated redacted error & recent log without markup crash.
            detail_txt = str(app.query_one("#loops-detail", Static).render())
            assert "beta-failed" in detail_txt
            assert "bad token [abc]" in detail_txt
            assert "END_ERR_MARKER" in detail_txt
            assert "END_LOG_MARKER" in detail_txt
            assert "ghp_" not in detail_txt

            # Zoom detail pane with Enter and exit with Escape.
            loops_pane = app.query_one("#loops-detail-pane", VerticalScroll)
            await pilot.press("enter")
            await pilot.pause(0.1)
            assert loops_pane.has_class("zoomed")
            await pilot.press("escape")
            await pilot.pause(0.1)
            assert not loops_pane.has_class("zoomed")

            # Toggle detail pane visibility with `d`.
            await pilot.press("d")
            await pilot.pause(0.1)
            assert loops_pane.has_class("hidden")
            await pilot.press("d")
            await pilot.pause(0.1)
            assert not loops_pane.has_class("hidden")

            # Search reveals and filters live; Escape clears, hides, and returns to table.
            await pilot.press("slash")
            await pilot.pause(0.05)
            assert isinstance(app.focused, Input)
            assert loops_search.has_class("visible")
            await pilot.press("z", "e", "t", "a")
            await pilot.pause(0.1)
            assert [str(r.key.value) for r in tbl.ordered_rows] == ["zeta-disabled"]
            await pilot.press("escape")
            await pilot.pause(0.1)
            assert not loops_search.has_class("visible")
            assert len(tbl.ordered_rows) == 4

            # Cycle state filter (`f` -> attention).
            await pilot.press("f")
            await pilot.pause(0.1)
            assert [str(r.key.value) for r in tbl.ordered_rows] == ["beta-failed"]
            assert "attention" in str(app.query_one("#loops-filter-strip", Static).render())
            for _ in range(len(tui_data.STATE_FILTERS) - 1):
                await pilot.press("f")
            await pilot.pause(0.1)
            assert len(tbl.ordered_rows) == 4

            # Cycle group filter (`g` -> feeds -> ops -> all).
            await pilot.press("g")
            await pilot.pause(0.1)
            assert {str(r.key.value) for r in tbl.ordered_rows} == {"beta-failed", "alpha-ok"}
            assert "feeds" in str(app.query_one("#loops-filter-strip", Static).render())
            await pilot.press("g")
            await pilot.press("g")
            await pilot.pause(0.1)
            assert len(tbl.ordered_rows) == 4

            # Cycle mode filter (`m` -> cycle -> daemon -> all).
            await pilot.press("m")
            await pilot.pause(0.1)
            assert "gamma-daemon" not in {str(r.key.value) for r in tbl.ordered_rows}
            await pilot.press("m")
            await pilot.pause(0.1)
            assert [str(r.key.value) for r in tbl.ordered_rows] == ["gamma-daemon"]
            await pilot.press("m")
            await pilot.pause(0.1)
            assert len(tbl.ordered_rows) == 4

            # Sort cycle (`s` -> name) and reverse (`o`).
            await pilot.press("s")
            await pilot.pause(0.1)
            assert [str(r.key.value) for r in tbl.ordered_rows] == [
                "alpha-ok",
                "beta-failed",
                "gamma-daemon",
                "zeta-disabled",
            ]
            await pilot.press("o")
            await pilot.pause(0.1)
            assert next(str(r.key.value) for r in tbl.ordered_rows) == "zeta-disabled"

            # Pause/resume refresh reflects in top bar.
            await pilot.press("p")
            await pilot.pause(0.1)
            assert "PAUSED" in str(app.query_one("#top-bar", Static).render())

            # Tabs: Events (with kind cycling), Logs (with errors toggle and loop cycling), Health.
            await pilot.press("2")
            await pilot.pause(0.1)
            assert app.query_one("#tabs", TabbedContent).active == "tab-events"
            ev_tbl = app.query_one("#events-table", DataTable)
            assert len(ev_tbl.ordered_rows) >= 2
            ev_col_widths = {str(col.key.value): col.content_width for col in ev_tbl.ordered_columns}
            assert ev_col_widths["data"] > 10
            await pilot.press("f")
            await pilot.pause(0.1)
            assert len(ev_tbl.ordered_rows) >= 1

            await pilot.press("3")
            await pilot.pause(0.1)
            assert app.query_one("#tabs", TabbedContent).active == "tab-logs"
            log_tbl = app.query_one("#logs-table", DataTable)
            assert len(log_tbl.ordered_rows) == 2
            await pilot.press("f")
            await pilot.pause(0.1)
            assert len(log_tbl.ordered_rows) == 1
            log_detail = str(app.query_one("#logs-detail", Static).render())
            assert "boom [markup]" in log_detail
            assert "END_LOG_MARKER" in log_detail
            assert "ghp_" not in log_detail
            await pilot.press("f")
            await pilot.pause(0.1)
            assert len(log_tbl.ordered_rows) == 2
            await pilot.press("g")
            await pilot.pause(0.1)
            assert len(log_tbl.ordered_rows) == 1

            await pilot.press("4")
            await pilot.pause(0.1)
            assert app.query_one("#tabs", TabbedContent).active == "tab-health"
            health_txt = str(app.query_one("#health-body", Static).render())
            assert "cockpit" in health_txt
            assert "ATTENTION" in health_txt

            await pilot.press("q")

    asyncio.run(_exercise())
    assert models.redact_secrets("ghp_1234567890abcdefghijklmnopqrstuvwx") != "ghp_1234567890abcdefghijklmnopqrstuvwx"
