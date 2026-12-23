"""Interactive Textual cockpit for `bf watch` (loops, events, logs, and health in read-only inspection mode)."""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import suppress
from datetime import UTC, datetime
from typing import Any, NamedTuple, override

from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.content import Content
from textual.theme import Theme
from textual.widgets import DataTable, Footer, Input, Static, TabbedContent, TabPane
from textual.widgets.data_table import RowDoesNotExist

from bf import models, render_text, tui_data
from bf.models import InputError, printable, redact_secrets
from bf.storage import Store
from bf.tui_data import CorpusCache, LoopRow, ThemeMode, UiSnapshot

_TAB_IDS = ("tab-loops", "tab-events", "tab-logs", "tab-health")
_TAB_TABLE_IDS = {
    "tab-loops": "loops-table",
    "tab-events": "events-table",
    "tab-logs": "logs-table",
}
_TAB_SEARCH_IDS = {
    "tab-loops": "loops-search",
    "tab-events": "events-search",
    "tab-logs": "logs-search",
}
_TAB_STRIP_IDS = {
    "tab-loops": "loops-filter-strip",
    "tab-events": "events-filter-strip",
    "tab-logs": "logs-filter-strip",
}
_TAB_DETAIL_PANE_IDS = {
    "tab-loops": "loops-detail-pane",
    "tab-events": "events-detail-pane",
    "tab-logs": "logs-detail-pane",
}
_LOOP_COLUMN_SORTS = {
    "loop": "name",
    "group": "name",
    "state": "urgency",
    "when": "recent",
    "dur": "duration",
    "runs": "failures",
}

_COMMON_THEME_VARS: dict[str, str] = {
    "ansi-background": "ansi_default",
    "ansi-foreground": "ansi_default",
    "border-blurred": "ansi_bright_black",
    "block-cursor-background": "ansi_default",
    "block-cursor-text-style": "bold reverse",
    "block-cursor-blurred-foreground": "ansi_default",
    "block-cursor-blurred-background": "ansi_default",
    "block-cursor-blurred-text-style": "reverse",
    "block-hover-background": "ansi_default",
    "footer-background": "ansi_default",
    "footer-foreground": "ansi_default",
    "footer-key-background": "transparent",
    "footer-description-background": "ansi_default",
    "footer-description-foreground": "ansi_bright_black",
    "input-cursor-background": "ansi_default",
    "input-cursor-foreground": "ansi_default",
    "input-cursor-text-style": "reverse",
    "input-selection-background": "ansi_blue",
    "input-selection-foreground": "ansi_default",
    "screen-selection-background": "ansi_blue",
    "screen-selection-foreground": "ansi_default",
    "scrollbar": "ansi_bright_black",
    "scrollbar-background": "ansi_default",
    "scrollbar-background-hover": "ansi_default",
    "scrollbar-background-active": "ansi_default",
    "scrollbar-corner-color": "ansi_default",
}


def _make_terminal_theme(*, name: str, dark: bool, primary: str, secondary: str) -> Theme:
    return Theme(
        name=name,
        primary=primary,
        secondary=secondary,
        warning="ansi_yellow",
        error="ansi_red",
        success="ansi_green",
        accent=primary,
        foreground="ansi_default",
        background="ansi_default",
        surface="ansi_default",
        panel="ansi_default",
        boost="ansi_default",
        dark=dark,
        ansi=True,
        variables={
            **_COMMON_THEME_VARS,
            "border": primary,
            "block-cursor-foreground": primary,
            "footer-key-foreground": primary,
            "scrollbar-hover": primary,
            "scrollbar-active": primary,
        },
    )


_TERMINAL_LIGHT = _make_terminal_theme(
    name="terminal-light",
    dark=False,
    primary="ansi_blue",
    secondary="ansi_cyan",
)
_TERMINAL_DARK = _make_terminal_theme(
    name="terminal-dark",
    dark=True,
    primary="ansi_cyan",
    secondary="ansi_blue",
)


class _Measure(NamedTuple):
    minimum: int
    maximum: int


class _MeasuredCell:
    """Wrap Textual `Content` with accurate display-width measurement for `DataTable`."""

    __slots__ = ("_content",)

    def __init__(self, content: Content) -> None:
        self._content = content

    def __rich_console__(self, _console: Any, _options: Any) -> Iterator[Any]:
        yield self._content.__rich__()

    def __rich_measure__(self, _console: Any, _options: Any) -> _Measure:
        width = self._content.cell_length
        return _Measure(width, width)


def _color_enabled(no_color: bool) -> bool:
    return not (no_color or os.environ.get("NO_COLOR", ""))


def _severity_style(severity: str, muted: str) -> str:
    if severity == "err":
        return "bold ansi_red"
    if severity == "warn":
        return "bold ansi_yellow"
    if severity == "run":
        return "bold ansi_cyan"
    if severity == "ok":
        return "bold ansi_green"
    return muted


def _cycle_value(options: Sequence[str], current: str) -> str:
    if not options:
        return current
    try:
        idx = options.index(current)
    except ValueError:
        return options[0]
    return options[(idx + 1) % len(options)]


def _format_loop_meta(row: LoopRow, now: datetime) -> str:
    meta = [
        f"runs={row.runs}",
        f"failures={row.failures}",
        f"consec={row.consecutive_failures}",
        f"seq={row.event_seq}",
    ]
    if row.duration_ms:
        meta.append(f"dur={render_text.fmt_ms(row.duration_ms)}")
    if row.when_ts:
        meta.append(f"when={tui_data.fmt_age(row.when_ts, now, live=row.state == 'running')}")
    if row.backoff_until and (left := tui_data.fmt_until(row.backoff_until, now)):
        meta.append(f"backoff={left}")
    if row.paused_until and (left := tui_data.fmt_until(row.paused_until, now)):
        meta.append(f"paused={left}")
    return "  ".join(meta) + "\n"


def _format_loop_detail_text(
    row: LoopRow,
    recent_logs: Sequence[Mapping[str, Any]],
    now: datetime,
    *,
    muted: str,
    accent: str,
) -> list[tuple[str, str]]:
    """Build sanitized, untruncated `(text, style)` chunks for the selected loop detail panel."""
    chunks: list[tuple[str, str]] = [
        (row.name, "bold"),
        ("  ", ""),
        (row.state, _severity_style(row.severity, muted)),
        (f"  mode={row.mode}", muted),
    ]
    if row.group:
        chunks.append((f"  group={row.group}", muted))
    if row.pool:
        chunks.append((f"  pool={row.pool}", muted))
    chunks.append((f"  trigger={row.trigger}\n", muted))
    if row.description:
        chunks.append((f"{row.description}\n", ""))
    chunks.append((_format_loop_meta(row, now), accent))
    if row.reason in {"degraded", "dead_lettered", "events_missed", "overdue"} or row.state == "paused":
        chunks.append((f"status: {redact_secrets(row.detail)}\n", "ansi_yellow"))
    if row.error:
        chunks.extend([("error: ", "bold ansi_red"), (f"{redact_secrets(row.error)}\n", "ansi_red")])
    if isinstance(lr := row.raw.get("last_run"), Mapping) and lr:
        safe_lr = json.dumps(models.redact_value(dict(lr)), ensure_ascii=False, indent=2)
        chunks.extend([("last_run:\n", muted), (f"{printable(safe_lr)}\n", "")])
    if recent_logs:
        chunks.append(("\nrecent logs:\n", "bold"))
        for entry in recent_logs[:5]:
            ts = printable(str(entry.get("time") or "")[11:19])
            sev = printable(str(entry.get("severity") or "INFO"))
            raw_msg = entry.get("error") or entry.get("stderr") or entry.get("message") or ""
            msg = render_text.single_line(raw_msg)
            style = "ansi_red" if tui_data.is_error_log(entry) else muted
            chunks.append((f"  {ts} {sev:<5} {redact_secrets(msg)}\n", style))
    return chunks


def _format_json_detail(label: str, entry: Mapping[str, Any] | None, *, muted: str) -> list[tuple[str, str]]:
    if entry is None:
        return [(f"Select a {label} row to inspect details.", muted)]
    safe = models.redact_value(dict(entry))
    return [(printable(json.dumps(safe, ensure_ascii=False, indent=2)), "")]


def _format_health_chunks(snap: UiSnapshot, *, muted: str) -> list[tuple[str, str]]:
    badge_style = "bold ansi_green" if snap.ok else "bold ansi_red"
    chunks: list[tuple[str, str]] = [
        (f"Brain: {snap.brain}  ", "bold"),
        ("HEALTHY" if snap.ok else "ATTENTION", badge_style),
        ("\n", ""),
    ]
    if snap.description:
        chunks.append((f"{snap.description}\n", muted))
    chunks.append(("\nCounts\n", "bold"))
    chunks.extend(
        (f"  {key:<10} {snap.counts.get(key, 0):,}\n", "") for key in ("notes", "memories", "sources", "loops")
    )
    chunks.append((f"  {'events':<10} {snap.events_seq:,}\n", ""))
    if snap.paused:
        chunks.append((f"\nPaused loops: {', '.join(snap.paused)}\n", "ansi_yellow"))
    if snap.index_stale:
        chunks.append(("\nSearch index: stale (run: bf build)\n", "ansi_yellow"))
    if snap.unbuilt_notes:
        chunks.append((f"\nUnbuilt notes: {', '.join(snap.unbuilt_notes)} (run: bf build)\n", "ansi_yellow"))
    orphan_items = sorted({v for vals in snap.orphans.values() for v in vals})
    if orphan_items:
        chunks.append((f"\nOrphans: {', '.join(orphan_items)} (run: bf state prune)\n", "ansi_yellow"))
    if snap.scale_warnings:
        chunks.append(("\nScale warnings\n", "bold ansi_yellow"))
        chunks.extend((f"  - {printable(warn)}\n", "ansi_yellow") for warn in snap.scale_warnings)
    if snap.problems:
        chunks.append(("\nProblems\n", "bold ansi_red"))
        chunks.extend((f"  - {redact_secrets(printable(prob))}\n", "ansi_red") for prob in snap.problems)
    if snap.ok and not snap.index_stale and not snap.unbuilt_notes and not orphan_items and not snap.scale_warnings:
        chunks.append(("\nNo issues detected.\n", "ansi_green"))
    return chunks


def _event_preview(entry: Mapping[str, Any]) -> str:
    data = entry.get("data")
    if isinstance(data, Mapping) and data:
        safe = models.redact_value(dict(data))
        return render_text.single_line(json.dumps(safe, ensure_ascii=False, separators=(",", ":")))
    return ""


def _log_detail_preview(entry: Mapping[str, Any]) -> str:
    raw = entry.get("error") or entry.get("stderr") or entry.get("message") or ""
    return redact_secrets(render_text.single_line(raw))


def _restore_cursor(tbl: DataTable[Any], valid_keys: Mapping[str, Any], selected: str, fallback: str) -> str:
    if not valid_keys:
        return ""
    target = selected if selected in valid_keys else fallback
    with suppress(KeyError, RowDoesNotExist):
        tbl.move_cursor(row=tbl.get_row_index(target), scroll=False)
    return target


class BrainUiApp(App[int]):
    """Read-only interactive Textual cockpit hosted by `bf watch`."""

    CSS = """
    Screen {
        background: ansi_default;
        color: ansi_default;
    }
    #top-bar {
        height: 1;
        padding: 0 1;
        background: ansi_default;
    }
    Tabs {
        height: 1;
        background: ansi_default;
    }
    Tab {
        height: 1;
        padding: 0 2;
        background: ansi_default;
        color: ansi_bright_black;
    }
    Tab.-active {
        color: $primary;
        text-style: bold underline;
        background: ansi_default;
    }
    Tab:hover {
        background: ansi_default;
        color: $primary;
    }
    Underline {
        display: none;
    }
    TabPane {
        padding: 0;
    }
    .filter-strip {
        height: 1;
        padding: 0 1;
        background: ansi_default;
    }
    .search-input {
        height: 1;
        display: none;
        padding: 0 1;
        border: none;
        background: ansi_default;
        color: ansi_default;
    }
    .search-input.visible {
        display: block;
    }
    DataTable {
        height: 1fr;
        padding: 0 1;
        background: ansi_default;
        color: ansi_default;
    }
    DataTable > .datatable--header {
        background: ansi_default;
        color: ansi_bright_black;
        text-style: bold;
    }
    DataTable > .datatable--cursor {
        background: ansi_default;
        color: $primary;
        text-style: bold reverse;
    }
    DataTable > .datatable--header-hover {
        background: ansi_default;
        color: $primary;
    }
    .detail-pane {
        height: 7;
        border-top: solid $border-blurred;
        padding: 0 1;
        background: ansi_default;
        color: ansi_default;
    }
    .detail-pane.zoomed {
        height: 1fr;
        border-top: none;
    }
    .hidden {
        display: none;
    }
    #health-scroll {
        padding: 1 2;
        background: ansi_default;
    }
    Footer {
        background: ansi_default;
        color: ansi_default;
    }
    FooterKey {
        background: ansi_default;
    }
    """

    BINDINGS = [  # noqa: RUF012
        Binding("q", "quit_app", "Quit"),
        Binding("r", "refresh_now", "Refresh"),
        Binding("p", "toggle_pause", "Pause"),
        Binding("1", "tab_1", "Loops", show=False),
        Binding("2", "tab_2", "Events", show=False),
        Binding("3", "tab_3", "Logs", show=False),
        Binding("4", "tab_4", "Health", show=False),
        Binding("slash", "focus_search", "Search"),
        Binding("escape", "escape_action", "Back", show=False),
        Binding("enter", "toggle_zoom", "Detail"),
        Binding("d", "toggle_detail", "Pane"),
        Binding("f", "cycle_filter", "Filter"),
        Binding("g", "cycle_group", "Group", show=False),
        Binding("m", "cycle_mode", "Mode", show=False),
        Binding("s", "cycle_sort", "Sort"),
        Binding("o", "reverse_sort", "Order", show=False),
        Binding("t", "toggle_theme", "Theme"),
        Binding("j", "cursor_down", "Down", show=False),
        Binding("k", "cursor_up", "Up", show=False),
        Binding("h", "scroll_left", "Left", show=False),
        Binding("l", "scroll_right", "Right", show=False),
        Binding("[", "detail_scroll_up", "Detail up", show=False),
        Binding("]", "detail_scroll_down", "Detail down", show=False),
        Binding("pageup", "detail_scroll_up", "Detail up", show=False),
        Binding("pagedown", "detail_scroll_down", "Detail down", show=False),
    ]

    def __init__(
        self,
        stores: Sequence[Store],
        *,
        no_color: bool = False,
        auto_refresh: bool = True,
        theme: ThemeMode = "auto",
        should_stop: Callable[[], bool] | None = None,
        dirty_event: threading.Event | None = None,
        on_quit: Callable[[], None] | None = None,
    ) -> None:
        super().__init__()
        if not stores:
            raise InputError("at least one brain store is required")
        self._stores: tuple[Store, ...] = tuple(stores)
        self._active_index = 0
        self._use_color = _color_enabled(no_color)
        self._auto_refresh = auto_refresh
        self._initial_theme_name = (
            "terminal-light" if tui_data.resolve_theme(theme, probe=False) == "light" else "terminal-dark"
        )
        self._should_stop = should_stop
        self._dirty_event = dirty_event
        self._on_quit = on_quit
        self._watch_timer: Any = None
        self._paused_refresh = False
        self._refresh_interval = tui_data.REFRESH_IDLE
        self._timer: Any = None
        self._corpus_cache: CorpusCache | None = None
        self._last_fp: tuple[Any, ...] | None = None
        self._snap: UiSnapshot | None = None
        self._last_updated = ""
        self._state_filter = "all"
        self._group_filter = "all"
        self._mode_filter = "all"
        self._event_kind_filter = "all"
        self._log_loop_filter = "all"
        self._log_errors_only = False
        self._sort_key = "urgency"
        self._sort_reverse = False
        self._detail_zoomed = False
        self._detail_hidden = False
        self._loop_rows_by_name: dict[str, LoopRow] = {}
        self._event_rows_by_key: dict[str, dict[str, Any]] = {}
        self._log_rows_by_key: dict[str, dict[str, Any]] = {}
        self._selected_loop = ""
        self._selected_event_key = ""
        self._selected_log_key = ""
        self._known_groups: tuple[str, ...] = ()
        self._known_event_kinds: tuple[str, ...] = ()
        self._known_log_loops: tuple[str, ...] = ()
        self._rendered_loops_sig: tuple[Any, ...] = ()
        self._rendered_events_sig: tuple[Any, ...] = ()
        self._rendered_logs_sig: tuple[Any, ...] = ()

    @property
    def active_store(self) -> Store:
        return self._stores[self._active_index]

    def _is_dark(self) -> bool:
        return self.theme != "terminal-light"

    def _muted(self) -> str:
        return "dim" if self._is_dark() else "ansi_bright_black"

    def _accent(self) -> str:
        return "ansi_cyan" if self._is_dark() else "ansi_blue"

    def _content(self, text: str, style: str = "") -> Content:
        return Content.styled(text, style) if (self._use_color and style) else Content(text)

    def _cell(self, text: str, style: str = "") -> _MeasuredCell:
        return _MeasuredCell(self._content(text, style))

    def _assemble(self, chunks: Sequence[tuple[str, str]]) -> Content:
        if not self._use_color:
            return Content("".join(text for text, _ in chunks))
        return Content.assemble(*[(t, s) if s else t for t, s in chunks])

    @override
    def compose(self) -> ComposeResult:
        yield Static("Loading brain...", id="top-bar")
        with TabbedContent(initial="tab-loops", id="tabs"):
            with TabPane("1 Loops", id="tab-loops"):
                yield Input(
                    placeholder="Filter loops (Enter keep, Esc clear)...",
                    id="loops-search",
                    compact=True,
                    classes="search-input",
                )
                yield Static("", id="loops-filter-strip", classes="filter-strip")
                yield DataTable(id="loops-table", cursor_type="row", zebra_stripes=False)
                with VerticalScroll(id="loops-detail-pane", classes="detail-pane"):
                    yield Static("Loading...", id="loops-detail")
            with TabPane("2 Events", id="tab-events"):
                yield Input(
                    placeholder="Filter events (Enter keep, Esc clear)...",
                    id="events-search",
                    compact=True,
                    classes="search-input",
                )
                yield Static("", id="events-filter-strip", classes="filter-strip")
                yield DataTable(id="events-table", cursor_type="row", zebra_stripes=False)
                with VerticalScroll(id="events-detail-pane", classes="detail-pane"):
                    yield Static("Select an event row to inspect details.", id="events-detail")
            with TabPane("3 Logs", id="tab-logs"):
                yield Input(
                    placeholder="Filter logs (Enter keep, Esc clear)...",
                    id="logs-search",
                    compact=True,
                    classes="search-input",
                )
                yield Static("", id="logs-filter-strip", classes="filter-strip")
                yield DataTable(id="logs-table", cursor_type="row", zebra_stripes=False)
                with VerticalScroll(id="logs-detail-pane", classes="detail-pane"):
                    yield Static("Select a log row to inspect details.", id="logs-detail")
            with TabPane("4 Health", id="tab-health"), VerticalScroll(id="health-scroll"):
                yield Static("Loading...", id="health-body")
        yield Footer(compact=True, show_command_palette=False)

    def on_mount(self) -> None:
        self.register_theme(_TERMINAL_LIGHT)
        self.register_theme(_TERMINAL_DARK)
        self.theme = self._initial_theme_name

        loops_tbl = self.query_one("#loops-table", DataTable)
        for label, key in (
            ("LOOP", "loop"),
            ("GROUP", "group"),
            ("TRIGGER", "trigger"),
            ("STATE", "state"),
            ("WHEN", "when"),
            ("DUR", "dur"),
            ("RUNS", "runs"),
            ("DETAIL", "detail"),
        ):
            loops_tbl.add_column(label, key=key)
        events_tbl = self.query_one("#events-table", DataTable)
        for label, key in (("SEQ", "seq"), ("TIME", "time"), ("KIND", "kind"), ("SOURCE", "source"), ("DATA", "data")):
            events_tbl.add_column(label, key=key)
        logs_tbl = self.query_one("#logs-table", DataTable)
        for label, key in (
            ("TIME", "time"),
            ("LOOP", "loop"),
            ("SEV", "sev"),
            ("EVENT", "event"),
            ("EXIT", "exit"),
            ("DUR", "dur"),
            ("DETAIL", "detail"),
        ):
            logs_tbl.add_column(label, key=key)
        loops_tbl.focus()
        self._render_filter_strips()
        self._trigger_refresh()
        if self._should_stop is not None or self._dirty_event is not None:
            self._watch_timer = self.set_interval(0.2, self._poll_supervisor_signals)

    def _poll_supervisor_signals(self) -> None:
        if self._should_stop is not None and self._should_stop():
            self.exit(0)
            return
        if self._dirty_event is not None and self._dirty_event.is_set() and not self._paused_refresh:
            self._dirty_event.clear()
            self._corpus_cache = None
            self._trigger_refresh()

    def _schedule_next(self) -> None:
        if self._timer is not None:
            self._timer.stop()
            self._timer = None
        if self._auto_refresh and not self._paused_refresh:
            self._timer = self.set_timer(self._refresh_interval, self._trigger_refresh)

    def _trigger_refresh(self) -> None:
        self._load_snapshot_worker()

    @work(thread=True, exclusive=True)
    def _load_snapshot_worker(self) -> None:
        snap, next_cache = tui_data.load_snapshot(self.active_store, corpus_cache=self._corpus_cache)
        self._corpus_cache = next_cache
        self.call_from_thread(self._apply_snapshot, snap)

    def _apply_snapshot(self, snap: UiSnapshot) -> None:
        changed = self._last_fp is not None and snap.fingerprint != self._last_fp
        self._last_fp = snap.fingerprint
        self._snap = snap
        self._last_updated = datetime.now(UTC).strftime("%H:%M:%S")
        self._refresh_interval = tui_data.adaptive_refresh_interval(
            has_running=snap.has_running, has_attention=snap.has_attention, changed=changed
        )
        self._sync_dynamic_filters(snap)
        self._render_all()
        self._schedule_next()

    def _render_all(self) -> None:
        self._render_top_bar()
        self._render_filter_strips()
        self._render_loops()
        self._render_events()
        self._render_logs()
        self._render_health()

    def _sync_dynamic_filters(self, snap: UiSnapshot) -> None:
        if snap.groups != self._known_groups:
            self._known_groups = snap.groups
            if self._group_filter != "all" and self._group_filter not in snap.groups:
                self._group_filter = "all"
        if snap.event_kinds != self._known_event_kinds:
            self._known_event_kinds = snap.event_kinds
            if self._event_kind_filter != "all" and self._event_kind_filter not in snap.event_kinds:
                self._event_kind_filter = "all"
        log_loops = tuple(sorted({str(it.get("loop") or "") for it in snap.logs if it.get("loop")}))
        if log_loops != self._known_log_loops:
            self._known_log_loops = log_loops
            if self._log_loop_filter != "all" and self._log_loop_filter not in log_loops:
                self._log_loop_filter = "all"

    def _filter_pair(self, key: str, value: str, *, active: bool) -> list[tuple[str, str]]:
        muted = self._muted()
        val_style = f"bold {self._accent()}" if active else muted
        return [(f"{key}: ", muted), (value, val_style), ("  ", "")]

    def _render_filter_strips(self) -> None:
        muted = self._muted()
        dir_mark = "↓" if not self._sort_reverse else "↑"
        loops_search = self.query_one("#loops-search", Input).value
        loops_chunks = [
            *self._filter_pair("state (f)", self._state_filter, active=self._state_filter != "all"),
            *self._filter_pair("group (g)", self._group_filter, active=self._group_filter != "all"),
            *self._filter_pair("mode (m)", self._mode_filter, active=self._mode_filter != "all"),
            *self._filter_pair("sort (s/o)", f"{self._sort_key}{dir_mark}", active=self._sort_key != "urgency"),
        ]
        if loops_search:
            loops_chunks.extend(self._filter_pair("search", loops_search, active=True))
        self.query_one("#loops-filter-strip", Static).update(self._assemble(loops_chunks))

        events_search = self.query_one("#events-search", Input).value
        events_chunks = self._filter_pair("kind (f)", self._event_kind_filter, active=self._event_kind_filter != "all")
        if events_search:
            events_chunks.extend(self._filter_pair("search", events_search, active=True))
        self.query_one("#events-filter-strip", Static).update(self._assemble(events_chunks))

        logs_search = self.query_one("#logs-search", Input).value
        logs_chunks = [
            *self._filter_pair("errors (f)", "on" if self._log_errors_only else "off", active=self._log_errors_only),
            *self._filter_pair("loop (g)", self._log_loop_filter, active=self._log_loop_filter != "all"),
        ]
        if logs_search:
            logs_chunks.extend(self._filter_pair("search", logs_search, active=True))
        if not logs_search and not self._log_errors_only and self._log_loop_filter == "all":
            logs_chunks.append(("(/ search)", muted))
        self.query_one("#logs-filter-strip", Static).update(self._assemble(logs_chunks))

    def _render_top_bar(self) -> None:
        snap = self._snap
        if snap is None:
            return
        muted = self._muted()
        accent = self._accent()
        att_n = len(snap.attention) or len(snap.problems)
        badge = ("HEALTHY", "bold ansi_green") if snap.ok else (f"ATTENTION ({att_n})", "bold ansi_red")
        rate_lbl = "PAUSED" if self._paused_refresh else f"{self._refresh_interval:g}s"
        rate_style = "ansi_yellow" if self._paused_refresh else (accent if snap.has_running else muted)
        theme_lbl = "dark" if self._is_dark() else "light"
        counts_txt = (
            f"  notes={snap.counts.get('notes', 0):,}"
            f"  memories={snap.counts.get('memories', 0):,}"
            f"  loops={len(snap.loops):,}"
            f"  events={snap.events_seq:,}"
        )
        chunks = [
            ("bf watch  ", f"bold {accent}"),
            (f"{snap.brain}  ", "bold"),
            badge,
            (counts_txt, ""),
            (f"  {theme_lbl}", muted),
            (f"  {rate_lbl}", rate_style),
            (f"  {self._last_updated}Z", muted),
        ]
        self.query_one("#top-bar", Static).update(self._assemble(chunks))

    def _render_loops(self) -> None:
        snap = self._snap
        if snap is None:
            return
        muted = self._muted()
        accent = self._accent()
        search = self.query_one("#loops-search", Input).value
        filtered = tui_data.filter_loops(
            snap.loops,
            search=search,
            state=self._state_filter,
            group=self._group_filter,
            mode=self._mode_filter,
        )
        ordered = tui_data.sort_loops(filtered, key=self._sort_key, reverse=self._sort_reverse)
        now = datetime.now(UTC)
        sig = (
            self.theme,
            self._sort_key,
            self._sort_reverse,
            search,
            self._state_filter,
            self._group_filter,
            self._mode_filter,
            tuple(
                (r.name, r.group, r.trigger, r.state, r.when_ts, r.duration_ms, r.runs, r.failures, r.detail)
                for r in ordered
            ),
        )
        self._loop_rows_by_name = {r.name: r for r in ordered}
        if sig != self._rendered_loops_sig:
            self._rendered_loops_sig = sig
            tbl = self.query_one("#loops-table", DataTable)
            tbl.clear(columns=False)
            for row in ordered:
                dur_s = render_text.fmt_ms(row.duration_ms) if row.duration_ms else "-"
                when_s = tui_data.fmt_age(row.when_ts, now, live=row.state == "running")
                rf_s = f"{row.runs}/{row.failures}" if row.runs or row.failures else "-"
                tbl.add_row(
                    self._cell(row.name, muted if not row.enabled else "bold"),
                    self._cell(row.group or "-", muted),
                    self._cell(row.trigger, muted if not row.enabled else ""),
                    self._cell(row.state, _severity_style(row.severity, muted)),
                    self._cell(when_s, accent if row.state == "running" else ""),
                    self._cell(dur_s, muted if dur_s == "-" else ""),
                    self._cell(rf_s, "ansi_red" if row.consecutive_failures else (muted if rf_s == "-" else "")),
                    self._cell(row.detail, muted if not row.enabled else ""),
                    key=row.name,
                )
            self._selected_loop = _restore_cursor(
                tbl, self._loop_rows_by_name, self._selected_loop, ordered[0].name if ordered else ""
            )
        self._render_loop_detail(now)

    def _render_loop_detail(self, now: datetime) -> None:
        muted = self._muted()
        detail_w = self.query_one("#loops-detail", Static)
        row = self._loop_rows_by_name.get(self._selected_loop)
        if row is None:
            detail_w.update(self._content("No matching loops.", muted))
            return
        recent = [it for it in self._snap.logs if str(it.get("loop") or "") == row.name][:5] if self._snap else []
        detail_w.update(self._assemble(_format_loop_detail_text(row, recent, now, muted=muted, accent=self._accent())))

    def _render_events(self) -> None:
        snap = self._snap
        if snap is None:
            return
        muted = self._muted()
        accent = self._accent()
        search = self.query_one("#events-search", Input).value
        items = tui_data.filter_events(snap.events, search=search, kind=self._event_kind_filter)
        keyed = [(str(it.get("seq") or idx), it) for idx, it in enumerate(items)]
        self._event_rows_by_key = dict(keyed)
        sig = (self.theme, search, self._event_kind_filter, tuple(k for k, _ in keyed))
        if sig != self._rendered_events_sig:
            self._rendered_events_sig = sig
            tbl = self.query_one("#events-table", DataTable)
            tbl.clear(columns=False)
            for key, it in keyed:
                tbl.add_row(
                    self._cell(str(it.get("seq") or ""), muted),
                    self._cell(printable(str(it.get("time") or "")[11:19]), muted),
                    self._cell(printable(str(it.get("kind") or "")), accent),
                    self._cell(printable(str(it.get("source") or "")), ""),
                    self._cell(_event_preview(it), ""),
                    key=key,
                )
            self._selected_event_key = _restore_cursor(
                tbl, self._event_rows_by_key, self._selected_event_key, keyed[0][0] if keyed else ""
            )
        self.query_one("#events-detail", Static).update(
            self._assemble(
                _format_json_detail("event", self._event_rows_by_key.get(self._selected_event_key), muted=muted)
            )
        )

    def _render_logs(self) -> None:
        snap = self._snap
        if snap is None:
            return
        muted = self._muted()
        search = self.query_one("#logs-search", Input).value
        items = tui_data.filter_logs(
            snap.logs, search=search, loop=self._log_loop_filter, errors_only=self._log_errors_only
        )
        keyed = [(f"{idx}:{it.get('time', '')}:{it.get('loop', '')}", it) for idx, it in enumerate(items)]
        self._log_rows_by_key = dict(keyed)
        sig = (
            self.theme,
            search,
            self._log_loop_filter,
            self._log_errors_only,
            tuple((k, str(it.get("message") or "")) for k, it in keyed),
        )
        if sig != self._rendered_logs_sig:
            self._rendered_logs_sig = sig
            tbl = self.query_one("#logs-table", DataTable)
            tbl.clear(columns=False)
            for key, it in keyed:
                is_err = tui_data.is_error_log(it)
                ec, dur = it.get("exit_code"), it.get("duration_ms")
                tbl.add_row(
                    self._cell(printable(str(it.get("time") or "")[11:19]), muted),
                    self._cell(printable(str(it.get("loop") or "")), "bold"),
                    self._cell(
                        printable(str(it.get("severity") or ("ERROR" if is_err else "INFO"))),
                        "bold ansi_red" if is_err else muted,
                    ),
                    self._cell(printable(str(it.get("message") or "")), "ansi_red" if is_err else ""),
                    self._cell("" if ec is None else str(ec), "ansi_red" if isinstance(ec, int) and ec != 0 else muted),
                    self._cell(render_text.fmt_ms(int(dur)) if isinstance(dur, int) else "-", muted),
                    self._cell(_log_detail_preview(it), "ansi_red" if is_err else ""),
                    key=key,
                )
            self._selected_log_key = _restore_cursor(
                tbl, self._log_rows_by_key, self._selected_log_key, keyed[0][0] if keyed else ""
            )
        self.query_one("#logs-detail", Static).update(
            self._assemble(_format_json_detail("log", self._log_rows_by_key.get(self._selected_log_key), muted=muted))
        )

    def _render_health(self) -> None:
        if self._snap is not None:
            self.query_one("#health-body", Static).update(
                self._assemble(_format_health_chunks(self._snap, muted=self._muted()))
            )

    def _active_tab(self) -> str:
        return str(self.query_one("#tabs", TabbedContent).active)

    def _sync_detail_layout(self) -> None:
        for tab_id, pane_id in _TAB_DETAIL_PANE_IDS.items():
            pane = self.query_one(f"#{pane_id}", VerticalScroll)
            tbl = self.query_one(f"#{_TAB_TABLE_IDS[tab_id]}", DataTable)
            strip = self.query_one(f"#{_TAB_STRIP_IDS[tab_id]}", Static)
            search = self.query_one(f"#{_TAB_SEARCH_IDS[tab_id]}", Input)
            if self._detail_zoomed:
                pane.remove_class("hidden")
                pane.add_class("zoomed")
                tbl.add_class("hidden")
                strip.add_class("hidden")
                search.add_class("hidden")
            else:
                pane.remove_class("zoomed")
                pane.set_class(self._detail_hidden, "hidden")
                tbl.remove_class("hidden")
                strip.remove_class("hidden")
                search.remove_class("hidden")

    def on_input_changed(self, event: Input.Changed) -> None:
        handlers = {
            "loops-search": self._render_loops,
            "events-search": self._render_events,
            "logs-search": self._render_logs,
        }
        if fn := handlers.get(event.input.id or ""):
            self._render_filter_strips()
            fn()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        tab = self._active_tab()
        if not event.value:
            event.input.remove_class("visible")
        if tbl_id := _TAB_TABLE_IDS.get(tab):
            self.query_one(f"#{tbl_id}", DataTable).focus()

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        row_key = str(event.row_key.value) if event.row_key is not None and event.row_key.value is not None else ""
        tid = event.data_table.id
        muted = self._muted()
        if tid == "loops-table":
            self._selected_loop = row_key
            self._render_loop_detail(datetime.now(UTC))
        elif tid == "events-table":
            self._selected_event_key = row_key
            self.query_one("#events-detail", Static).update(
                self._assemble(_format_json_detail("event", self._event_rows_by_key.get(row_key), muted=muted))
            )
        elif tid == "logs-table":
            self._selected_log_key = row_key
            self.query_one("#logs-detail", Static).update(
                self._assemble(_format_json_detail("log", self._log_rows_by_key.get(row_key), muted=muted))
            )

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        if event.data_table.id in _TAB_TABLE_IDS.values():
            self.action_toggle_zoom()

    def on_data_table_header_selected(self, event: DataTable.HeaderSelected) -> None:
        if event.data_table.id != "loops-table":
            return
        sort_key = _LOOP_COLUMN_SORTS.get(str(event.column_key.value or ""))
        if not sort_key:
            return
        self._sort_reverse = (not self._sort_reverse) if self._sort_key == sort_key else False
        self._sort_key = sort_key
        self._render_filter_strips()
        self._render_loops()

    def action_quit_app(self) -> None:
        if self._on_quit is not None:
            self._on_quit()
        self.exit(0)

    def on_unmount(self) -> None:
        if self._on_quit is not None:
            self._on_quit()

    def action_refresh_now(self) -> None:
        self._corpus_cache = None
        self._trigger_refresh()

    def action_toggle_pause(self) -> None:
        self._paused_refresh = not self._paused_refresh
        self._render_top_bar()
        self._schedule_next()

    def action_toggle_theme(self) -> None:
        self.theme = "terminal-light" if self._is_dark() else "terminal-dark"
        self._rendered_loops_sig = ()
        self._rendered_events_sig = ()
        self._rendered_logs_sig = ()
        self._render_all()

    def _switch_tab(self, idx: int) -> None:
        if self._detail_zoomed:
            self._detail_zoomed = False
            self._sync_detail_layout()
        tab_id = _TAB_IDS[idx]
        self.query_one("#tabs", TabbedContent).active = tab_id
        if tbl_id := _TAB_TABLE_IDS.get(tab_id):
            self.query_one(f"#{tbl_id}", DataTable).focus()
        else:
            self.query_one("#health-scroll", VerticalScroll).focus()

    def action_tab_1(self) -> None:
        self._switch_tab(0)

    def action_tab_2(self) -> None:
        self._switch_tab(1)

    def action_tab_3(self) -> None:
        self._switch_tab(2)

    def action_tab_4(self) -> None:
        self._switch_tab(3)

    def action_focus_search(self) -> None:
        if search_id := _TAB_SEARCH_IDS.get(self._active_tab()):
            if self._detail_zoomed:
                self._detail_zoomed = False
                self._sync_detail_layout()
            inp = self.query_one(f"#{search_id}", Input)
            inp.add_class("visible")
            inp.focus()

    def action_escape_action(self) -> None:
        tab = self._active_tab()
        if isinstance(self.focused, Input):
            if self.focused.value:
                self.focused.value = ""
            self.focused.remove_class("visible")
            if tbl_id := _TAB_TABLE_IDS.get(tab):
                self.query_one(f"#{tbl_id}", DataTable).focus()
            return
        if self._detail_zoomed:
            self._detail_zoomed = False
            self._sync_detail_layout()
            if tbl_id := _TAB_TABLE_IDS.get(tab):
                self.query_one(f"#{tbl_id}", DataTable).focus()

    def action_toggle_zoom(self) -> None:
        tab = self._active_tab()
        pane_id = _TAB_DETAIL_PANE_IDS.get(tab)
        if not pane_id:
            return
        self._detail_zoomed = not self._detail_zoomed
        if self._detail_zoomed:
            self._detail_hidden = False
        self._sync_detail_layout()
        if self._detail_zoomed:
            self.query_one(f"#{pane_id}", VerticalScroll).focus()
        elif tbl_id := _TAB_TABLE_IDS.get(tab):
            self.query_one(f"#{tbl_id}", DataTable).focus()

    def action_toggle_detail(self) -> None:
        if self._active_tab() not in _TAB_DETAIL_PANE_IDS:
            return
        if self._detail_zoomed:
            self._detail_zoomed = False
            self._detail_hidden = True
        else:
            self._detail_hidden = not self._detail_hidden
        self._sync_detail_layout()
        if tbl_id := _TAB_TABLE_IDS.get(self._active_tab()):
            self.query_one(f"#{tbl_id}", DataTable).focus()

    def action_cycle_filter(self) -> None:
        tab = self._active_tab()
        if tab == "tab-loops":
            self._state_filter = _cycle_value(tui_data.STATE_FILTERS, self._state_filter)
            self._render_filter_strips()
            self._render_loops()
        elif tab == "tab-events":
            kinds = ("all", *self._known_event_kinds)
            self._event_kind_filter = _cycle_value(kinds, self._event_kind_filter)
            self._render_filter_strips()
            self._render_events()
        elif tab == "tab-logs":
            self._log_errors_only = not self._log_errors_only
            self._render_filter_strips()
            self._render_logs()

    def action_cycle_group(self) -> None:
        tab = self._active_tab()
        if tab == "tab-loops":
            groups = ("all", *self._known_groups)
            self._group_filter = _cycle_value(groups, self._group_filter)
            self._render_filter_strips()
            self._render_loops()
        elif tab == "tab-logs":
            loops = ("all", *self._known_log_loops)
            self._log_loop_filter = _cycle_value(loops, self._log_loop_filter)
            self._render_filter_strips()
            self._render_logs()

    def action_cycle_mode(self) -> None:
        if self._active_tab() != "tab-loops":
            return
        self._mode_filter = _cycle_value(tui_data.MODE_FILTERS, self._mode_filter)
        self._render_filter_strips()
        self._render_loops()

    def action_cycle_sort(self) -> None:
        if self._active_tab() != "tab-loops":
            return
        self._sort_key = _cycle_value(tui_data.SORT_KEYS, self._sort_key)
        self._render_filter_strips()
        self._render_loops()

    def action_reverse_sort(self) -> None:
        if self._active_tab() != "tab-loops":
            return
        self._sort_reverse = not self._sort_reverse
        self._render_filter_strips()
        self._render_loops()

    def action_cursor_down(self) -> None:
        if isinstance(self.focused, DataTable):
            self.focused.action_cursor_down()
        elif isinstance(self.focused, VerticalScroll):
            self.focused.scroll_relative(y=1, animate=False)

    def action_cursor_up(self) -> None:
        if isinstance(self.focused, DataTable):
            self.focused.action_cursor_up()
        elif isinstance(self.focused, VerticalScroll):
            self.focused.scroll_relative(y=-1, animate=False)

    def action_scroll_left(self) -> None:
        if isinstance(self.focused, DataTable):
            self.focused.scroll_relative(x=-12, animate=False)

    def action_scroll_right(self) -> None:
        if isinstance(self.focused, DataTable):
            self.focused.scroll_relative(x=12, animate=False)

    def _scroll_detail(self, delta: int) -> None:
        if pane_id := _TAB_DETAIL_PANE_IDS.get(self._active_tab()):
            self.query_one(f"#{pane_id}", VerticalScroll).scroll_relative(y=delta, animate=False)

    def action_detail_scroll_up(self) -> None:
        self._scroll_detail(-4)

    def action_detail_scroll_down(self) -> None:
        self._scroll_detail(4)


def create_app(
    stores: Sequence[Store],
    *,
    no_color: bool = False,
    auto_refresh: bool = True,
    theme: ThemeMode = "auto",
    should_stop: Callable[[], bool] | None = None,
    dirty_event: threading.Event | None = None,
    on_quit: Callable[[], None] | None = None,
) -> BrainUiApp:
    """Instantiate the read-only `BrainUiApp` cockpit for one or more brain stores."""
    return BrainUiApp(
        stores,
        no_color=no_color,
        auto_refresh=auto_refresh,
        theme=theme,
        should_stop=should_stop,
        dirty_event=dirty_event,
        on_quit=on_quit,
    )


def run_watch_ui(
    stores: Sequence[Store],
    *,
    no_color: bool = False,
    theme: ThemeMode = "auto",
    should_stop: Callable[[], bool] | None = None,
    dirty_event: threading.Event | None = None,
    on_quit: Callable[[], None] | None = None,
) -> int:
    """Run the interactive Textual cockpit on the main thread alongside `bf watch` supervision."""
    resolved = tui_data.resolve_theme(theme, probe=(theme == "auto"))
    app = create_app(
        stores,
        no_color=no_color,
        auto_refresh=True,
        theme=resolved,
        should_stop=should_stop,
        dirty_event=dirty_event,
        on_quit=on_quit,
    )
    result = app.run()
    return int(result) if isinstance(result, int) else 0
