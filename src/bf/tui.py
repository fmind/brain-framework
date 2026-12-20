"""Interactive Textual cockpit for `bf watch` (loops, events, logs, and health in read-only inspection mode)."""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from datetime import UTC, datetime
from typing import Any

from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, VerticalScroll
from textual.content import Content
from textual.widgets import DataTable, Footer, Input, Select, Static, Switch, TabbedContent, TabPane
from textual.widgets.data_table import RowDoesNotExist

from bf import models, render_text, tui_data
from bf.models import InputError, printable, redact_secrets
from bf.storage import Store
from bf.tui_data import CorpusCache, LoopRow, UiSnapshot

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
_LOOP_COLUMN_SORTS = {
    "loop": "name",
    "group": "name",
    "state": "urgency",
    "when": "recent",
    "dur": "duration",
    "runs": "failures",
}


def _color_enabled(no_color: bool) -> bool:
    return not (no_color or os.environ.get("NO_COLOR", ""))


def _severity_style(severity: str) -> str:
    if severity == "err":
        return "bold red"
    if severity == "warn":
        return "bold yellow"
    if severity == "run":
        return "bold cyan"
    if severity == "ok":
        return "bold green"
    return "dim"


def _format_loop_detail_text(
    row: LoopRow, recent_logs: Sequence[Mapping[str, Any]], now: datetime
) -> list[tuple[str, str]]:
    """Build sanitized `(text, style)` chunks for the selected loop detail panel."""
    chunks: list[tuple[str, str]] = [
        (row.name, "bold"),
        ("  ", ""),
        (row.state, _severity_style(row.severity)),
        (f"  mode={row.mode}", "dim"),
    ]
    if row.group:
        chunks.append((f"  group={row.group}", "dim"))
    if row.pool:
        chunks.append((f"  pool={row.pool}", "dim"))
    chunks.append((f"  trigger={row.trigger}\n", "dim"))
    if row.description:
        chunks.append((f"{row.description}\n", ""))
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
    chunks.append(("  ".join(meta) + "\n", "cyan"))
    if row.error:
        chunks.extend([("error: ", "bold red"), (f"{redact_secrets(row.error)}\n", "red")])
    if isinstance(lr := row.raw.get("last_run"), Mapping) and lr:
        chunks.extend(
            [
                ("last_run: ", "dim"),
                (f"{printable(json.dumps(models.redact_value(dict(lr)), ensure_ascii=False))}\n", ""),
            ]
        )
    if recent_logs:
        chunks.append(("\nrecent logs:\n", "bold"))
        for entry in recent_logs[:5]:
            ts = printable(str(entry.get("time") or "")[11:19])
            sev = printable(str(entry.get("severity") or "INFO"))
            msg = render_text.single_line(entry.get("error") or entry.get("message") or "", 180)
            chunks.append(
                (f"  {ts} {sev:<5} {redact_secrets(msg)}\n", "red" if tui_data.is_error_log(entry) else "dim")
            )
    return chunks


def _format_json_detail(label: str, entry: Mapping[str, Any] | None) -> list[tuple[str, str]]:
    if entry is None:
        return [(f"Select a {label} row to inspect details.", "dim")]
    safe = models.redact_value(dict(entry))
    return [(printable(json.dumps(safe, ensure_ascii=False, indent=2)), "")]


def _format_health_chunks(snap: UiSnapshot) -> list[tuple[str, str]]:
    badge_style = "bold green" if snap.ok else "bold red"
    chunks: list[tuple[str, str]] = [
        (f"Brain: {snap.brain}  ", "bold"),
        ("HEALTHY" if snap.ok else "ATTENTION", badge_style),
        ("\n", ""),
    ]
    if snap.description:
        chunks.append((f"{snap.description}\n", "dim"))
    chunks.append(("\nCounts\n", "bold"))
    chunks.extend(
        (f"  {key:<10} {snap.counts.get(key, 0):,}\n", "") for key in ("notes", "memories", "sources", "loops")
    )
    chunks.append((f"  {'events':<10} {snap.events_seq:,}\n", ""))
    if snap.paused:
        chunks.append((f"\nPaused loops: {', '.join(snap.paused)}\n", "yellow"))
    if snap.index_stale:
        chunks.append(("\nSearch index: stale (run: bf build)\n", "yellow"))
    if snap.unbuilt_notes:
        chunks.append((f"\nUnbuilt notes: {', '.join(snap.unbuilt_notes)} (run: bf build)\n", "yellow"))
    orphan_items = sorted({v for vals in snap.orphans.values() for v in vals})
    if orphan_items:
        chunks.append((f"\nOrphans: {', '.join(orphan_items)} (run: bf state prune)\n", "yellow"))
    if snap.scale_warnings:
        chunks.append(("\nScale warnings\n", "bold yellow"))
        chunks.extend((f"  - {printable(warn)}\n", "yellow") for warn in snap.scale_warnings)
    if snap.problems:
        chunks.append(("\nProblems\n", "bold red"))
        chunks.extend((f"  - {redact_secrets(printable(prob))}\n", "red") for prob in snap.problems)
    if snap.ok and not snap.index_stale and not snap.unbuilt_notes and not orphan_items and not snap.scale_warnings:
        chunks.append(("\nNo issues detected.\n", "green"))
    return chunks


def _event_preview(entry: Mapping[str, Any]) -> str:
    data = entry.get("data")
    if isinstance(data, Mapping) and data:
        safe = models.redact_value(dict(data))
        return render_text.single_line(json.dumps(safe, ensure_ascii=False, separators=(",", ":")), 160)
    return ""


def _log_detail_preview(entry: Mapping[str, Any]) -> str:
    raw = entry.get("error") or entry.get("stderr") or entry.get("message") or ""
    return redact_secrets(render_text.single_line(raw, 160))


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
    #top-bar {
        height: 1;
        background: $surface;
        padding: 0 1;
    }
    .filter-bar {
        height: 3;
        padding: 0 1;
        background: $panel;
    }
    .filter-search {
        width: 1fr;
        min-width: 18;
        margin-right: 1;
    }
    .filter-select {
        width: 20;
        margin-right: 1;
    }
    .filter-select-wide {
        width: 24;
        margin-right: 1;
    }
    .err-switch-label {
        width: auto;
        padding: 1 1 0 0;
    }
    DataTable {
        height: 1fr;
    }
    .detail-pane {
        height: 9;
        border-top: solid $accent;
        padding: 0 1;
        background: $surface;
    }
    #health-scroll {
        padding: 1 2;
    }
    """

    BINDINGS = [  # noqa: RUF012
        Binding("q", "quit_app", "Quit"),
        Binding("r", "refresh_now", "Refresh"),
        Binding("p", "toggle_pause", "Pause/Resume"),
        Binding("1", "tab_1", "Loops", show=False),
        Binding("2", "tab_2", "Events", show=False),
        Binding("3", "tab_3", "Logs", show=False),
        Binding("4", "tab_4", "Health", show=False),
        Binding("slash", "focus_search", "Search"),
        Binding("escape", "escape_search", "Back", show=False),
        Binding("f", "cycle_filter", "Filter"),
        Binding("s", "cycle_sort", "Sort"),
        Binding("o", "reverse_sort", "Order"),
        Binding("j", "cursor_down", "Down", show=False),
        Binding("k", "cursor_up", "Up", show=False),
    ]

    def __init__(
        self,
        stores: Sequence[Store],
        *,
        no_color: bool = False,
        auto_refresh: bool = True,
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
        self._sort_key = "urgency"
        self._sort_reverse = False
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
        self._updating_selects = False

    @property
    def active_store(self) -> Store:
        return self._stores[self._active_index]

    def _content(self, text: str, style: str = "") -> Content:
        return Content.styled(text, style) if (self._use_color and style) else Content(text)

    def _assemble(self, chunks: Sequence[tuple[str, str]]) -> Content:
        if not self._use_color:
            return Content("".join(text for text, _ in chunks))
        return Content.assemble(*[(t, s) if s else t for t, s in chunks])

    def compose(self) -> ComposeResult:
        yield Static("Loading brain...", id="top-bar")
        with TabbedContent(initial="tab-loops", id="tabs"):
            with TabPane("1 Loops", id="tab-loops"):
                with Horizontal(classes="filter-bar"):
                    yield Input(placeholder="Filter loops (/ to focus)...", id="loops-search", classes="filter-search")
                    yield Select(
                        [(s.capitalize(), s) for s in tui_data.STATE_FILTERS],
                        value="all",
                        allow_blank=False,
                        id="loops-state",
                        classes="filter-select",
                    )
                    yield Select(
                        [("All groups", "all")],
                        value="all",
                        allow_blank=False,
                        id="loops-group",
                        classes="filter-select",
                    )
                    yield Select(
                        [("All modes", "all"), ("cycle", "cycle"), ("daemon", "daemon")],
                        value="all",
                        allow_blank=False,
                        id="loops-mode",
                        classes="filter-select",
                    )
                    yield Select(
                        [(f"Sort: {k}", k) for k in tui_data.SORT_KEYS],
                        value="urgency",
                        allow_blank=False,
                        id="loops-sort",
                        classes="filter-select-wide",
                    )
                yield DataTable(id="loops-table", cursor_type="row", zebra_stripes=True)
                with VerticalScroll(classes="detail-pane"):
                    yield Static("Loading...", id="loops-detail")
            with TabPane("2 Events", id="tab-events"):
                with Horizontal(classes="filter-bar"):
                    yield Input(
                        placeholder="Filter events (/ to focus)...", id="events-search", classes="filter-search"
                    )
                    yield Select(
                        [("All kinds", "all")],
                        value="all",
                        allow_blank=False,
                        id="events-kind",
                        classes="filter-select-wide",
                    )
                yield DataTable(id="events-table", cursor_type="row", zebra_stripes=True)
                with VerticalScroll(classes="detail-pane"):
                    yield Static("Select an event row to inspect details.", id="events-detail")
            with TabPane("3 Logs", id="tab-logs"):
                with Horizontal(classes="filter-bar"):
                    yield Input(placeholder="Filter logs (/ to focus)...", id="logs-search", classes="filter-search")
                    yield Select(
                        [("All loops", "all")],
                        value="all",
                        allow_blank=False,
                        id="logs-loop",
                        classes="filter-select-wide",
                    )
                    yield Static("Errors only", classes="err-switch-label")
                    yield Switch(value=False, id="logs-errors")
                yield DataTable(id="logs-table", cursor_type="row", zebra_stripes=True)
                with VerticalScroll(classes="detail-pane"):
                    yield Static("Select a log row to inspect details.", id="logs-detail")
            with TabPane("4 Health", id="tab-health"), VerticalScroll(id="health-scroll"):
                yield Static("Loading...", id="health-body")
        yield Footer()

    def on_mount(self) -> None:
        loops_tbl = self.query_one("#loops-table", DataTable)
        for label, key in (
            ("LOOP", "loop"),
            ("GROUP", "group"),
            ("TRIGGER", "trigger"),
            ("STATE", "state"),
            ("WHEN", "when"),
            ("DUR", "dur"),
            ("RUNS/FAIL", "runs"),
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
        self._sync_dynamic_selects(snap)
        self._render_top_bar()
        self._render_loops()
        self._render_events()
        self._render_logs()
        self._render_health()
        self._schedule_next()

    def _sync_select_options(self, widget_id: str, options: list[tuple[str, str]]) -> None:
        sel = self.query_one(f"#{widget_id}", Select)
        cur = sel.value
        self._updating_selects = True
        try:
            sel.set_options(options)
            sel.value = cur if cur in {val for _, val in options} else "all"
        finally:
            self._updating_selects = False

    def _sync_dynamic_selects(self, snap: UiSnapshot) -> None:
        if snap.groups != self._known_groups:
            self._known_groups = snap.groups
            self._sync_select_options("loops-group", [("All groups", "all"), *((g, g) for g in snap.groups)])
        if snap.event_kinds != self._known_event_kinds:
            self._known_event_kinds = snap.event_kinds
            self._sync_select_options("events-kind", [("All kinds", "all"), *((k, k) for k in snap.event_kinds)])
        log_loops = tuple(sorted({str(it.get("loop") or "") for it in snap.logs if it.get("loop")}))
        if log_loops != self._known_log_loops:
            self._known_log_loops = log_loops
            self._sync_select_options("logs-loop", [("All loops", "all"), *((lp, lp) for lp in log_loops)])

    def _render_top_bar(self) -> None:
        snap = self._snap
        if snap is None:
            return
        att_n = len(snap.attention) or len(snap.problems)
        badge = ("HEALTHY", "bold green") if snap.ok else (f"ATTENTION ({att_n})", "bold red")
        rate_lbl = "PAUSED" if self._paused_refresh else f"{self._refresh_interval:g}s"
        rate_style = "yellow" if self._paused_refresh else ("cyan" if snap.has_running else "dim")
        dir_mark = "↓" if not self._sort_reverse else "↑"
        counts_txt = (
            f"  notes={snap.counts.get('notes', 0):,}"
            f"  memories={snap.counts.get('memories', 0):,}"
            f"  loops={len(snap.loops):,}"
            f"  events={snap.events_seq:,}"
        )
        chunks = [
            ("bf watch  ", "bold cyan"),
            (f"{snap.brain}  ", "bold"),
            badge,
            (counts_txt, ""),
            (f"  sort={self._sort_key}{dir_mark}", "dim"),
            (f"  refresh={rate_lbl}", rate_style),
            (f"  {self._last_updated}Z", "dim"),
            ("  [watching]", "dim" if self._on_quit is None else "cyan"),
        ]
        self.query_one("#top-bar", Static).update(self._assemble(chunks))

    def _render_loops(self) -> None:
        snap = self._snap
        if snap is None:
            return
        search = self.query_one("#loops-search", Input).value
        state = str(self.query_one("#loops-state", Select).value)
        group = str(self.query_one("#loops-group", Select).value)
        mode = str(self.query_one("#loops-mode", Select).value)
        filtered = tui_data.filter_loops(snap.loops, search=search, state=state, group=group, mode=mode)
        ordered = tui_data.sort_loops(filtered, key=self._sort_key, reverse=self._sort_reverse)
        now = datetime.now(UTC)
        sig = (
            self._sort_key,
            self._sort_reverse,
            search,
            state,
            group,
            mode,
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
                    self._content(row.name, "dim" if not row.enabled else "bold"),
                    self._content(row.group or "-", "dim"),
                    self._content(row.trigger, "dim" if not row.enabled else ""),
                    self._content(row.state, _severity_style(row.severity)),
                    self._content(when_s, "cyan" if row.state == "running" else ""),
                    self._content(dur_s, "dim" if dur_s == "-" else ""),
                    self._content(rf_s, "red" if row.consecutive_failures else ("dim" if rf_s == "-" else "")),
                    self._content(row.detail, "dim" if not row.enabled else ""),
                    key=row.name,
                )
            self._selected_loop = _restore_cursor(
                tbl, self._loop_rows_by_name, self._selected_loop, ordered[0].name if ordered else ""
            )
        self._render_loop_detail(now)

    def _render_loop_detail(self, now: datetime) -> None:
        detail_w = self.query_one("#loops-detail", Static)
        row = self._loop_rows_by_name.get(self._selected_loop)
        if row is None:
            detail_w.update(self._content("No matching loops.", "dim"))
            return
        recent = [it for it in self._snap.logs if str(it.get("loop") or "") == row.name][:5] if self._snap else []
        detail_w.update(self._assemble(_format_loop_detail_text(row, recent, now)))

    def _render_events(self) -> None:
        snap = self._snap
        if snap is None:
            return
        search = self.query_one("#events-search", Input).value
        kind = str(self.query_one("#events-kind", Select).value)
        items = tui_data.filter_events(snap.events, search=search, kind=kind)
        keyed = [(str(it.get("seq") or idx), it) for idx, it in enumerate(items)]
        self._event_rows_by_key = dict(keyed)
        sig = (search, kind, tuple(k for k, _ in keyed))
        if sig != self._rendered_events_sig:
            self._rendered_events_sig = sig
            tbl = self.query_one("#events-table", DataTable)
            tbl.clear(columns=False)
            for key, it in keyed:
                tbl.add_row(
                    self._content(str(it.get("seq") or ""), "dim"),
                    self._content(printable(str(it.get("time") or "")[11:19]), "dim"),
                    self._content(printable(str(it.get("kind") or "")), "cyan"),
                    self._content(printable(str(it.get("source") or "")), ""),
                    self._content(_event_preview(it), ""),
                    key=key,
                )
            self._selected_event_key = _restore_cursor(
                tbl, self._event_rows_by_key, self._selected_event_key, keyed[0][0] if keyed else ""
            )
        self.query_one("#events-detail", Static).update(
            self._assemble(_format_json_detail("event", self._event_rows_by_key.get(self._selected_event_key)))
        )

    def _render_logs(self) -> None:
        snap = self._snap
        if snap is None:
            return
        search = self.query_one("#logs-search", Input).value
        loop = str(self.query_one("#logs-loop", Select).value)
        errors_only = bool(self.query_one("#logs-errors", Switch).value)
        items = tui_data.filter_logs(snap.logs, search=search, loop=loop, errors_only=errors_only)
        keyed = [(f"{idx}:{it.get('time', '')}:{it.get('loop', '')}", it) for idx, it in enumerate(items)]
        self._log_rows_by_key = dict(keyed)
        sig = (search, loop, errors_only, tuple((k, str(it.get("message") or "")) for k, it in keyed))
        if sig != self._rendered_logs_sig:
            self._rendered_logs_sig = sig
            tbl = self.query_one("#logs-table", DataTable)
            tbl.clear(columns=False)
            for key, it in keyed:
                is_err = tui_data.is_error_log(it)
                ec, dur = it.get("exit_code"), it.get("duration_ms")
                tbl.add_row(
                    self._content(printable(str(it.get("time") or "")[11:19]), "dim"),
                    self._content(printable(str(it.get("loop") or "")), "bold"),
                    self._content(
                        printable(str(it.get("severity") or ("ERROR" if is_err else "INFO"))),
                        "bold red" if is_err else "dim",
                    ),
                    self._content(printable(str(it.get("message") or "")), "red" if is_err else ""),
                    self._content("" if ec is None else str(ec), "red" if isinstance(ec, int) and ec != 0 else "dim"),
                    self._content(render_text.fmt_ms(int(dur)) if isinstance(dur, int) else "-", "dim"),
                    self._content(_log_detail_preview(it), "red" if is_err else ""),
                    key=key,
                )
            self._selected_log_key = _restore_cursor(
                tbl, self._log_rows_by_key, self._selected_log_key, keyed[0][0] if keyed else ""
            )
        self.query_one("#logs-detail", Static).update(
            self._assemble(_format_json_detail("log", self._log_rows_by_key.get(self._selected_log_key)))
        )

    def _render_health(self) -> None:
        if self._snap is not None:
            self.query_one("#health-body", Static).update(self._assemble(_format_health_chunks(self._snap)))

    def _active_tab(self) -> str:
        return str(self.query_one("#tabs", TabbedContent).active)

    def on_input_changed(self, event: Input.Changed) -> None:
        handlers = {
            "loops-search": self._render_loops,
            "events-search": self._render_events,
            "logs-search": self._render_logs,
        }
        if fn := handlers.get(event.input.id or ""):
            fn()

    def on_select_changed(self, event: Select.Changed) -> None:
        if self._updating_selects or event.value is Select.NULL:
            return
        sid = event.select.id
        if sid == "loops-sort":
            self._sort_key = str(event.value)
            self._render_top_bar()
            self._render_loops()
        elif sid in {"loops-state", "loops-group", "loops-mode"}:
            self._render_loops()
        elif sid == "events-kind":
            self._render_events()
        elif sid == "logs-loop":
            self._render_logs()

    def on_switch_changed(self, event: Switch.Changed) -> None:
        if event.switch.id == "logs-errors":
            self._render_logs()

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        row_key = str(event.row_key.value) if event.row_key is not None and event.row_key.value is not None else ""
        tid = event.data_table.id
        if tid == "loops-table":
            self._selected_loop = row_key
            self._render_loop_detail(datetime.now(UTC))
        elif tid == "events-table":
            self._selected_event_key = row_key
            self.query_one("#events-detail", Static).update(
                self._assemble(_format_json_detail("event", self._event_rows_by_key.get(row_key)))
            )
        elif tid == "logs-table":
            self._selected_log_key = row_key
            self.query_one("#logs-detail", Static).update(
                self._assemble(_format_json_detail("log", self._log_rows_by_key.get(row_key)))
            )

    def on_data_table_header_selected(self, event: DataTable.HeaderSelected) -> None:
        if event.data_table.id != "loops-table":
            return
        sort_key = _LOOP_COLUMN_SORTS.get(str(event.column_key.value or ""))
        if not sort_key:
            return
        self._sort_reverse = (not self._sort_reverse) if self._sort_key == sort_key else False
        self._sort_key = sort_key
        self._updating_selects = True
        try:
            self.query_one("#loops-sort", Select).value = sort_key
        finally:
            self._updating_selects = False
        self._render_top_bar()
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

    def _switch_tab(self, idx: int) -> None:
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
            self.query_one(f"#{search_id}", Input).focus()

    def action_escape_search(self) -> None:
        tab = self._active_tab()
        if isinstance(self.focused, Input):
            if self.focused.value:
                self.focused.value = ""
            if tbl_id := _TAB_TABLE_IDS.get(tab):
                self.query_one(f"#{tbl_id}", DataTable).focus()

    def action_cycle_filter(self) -> None:
        tab = self._active_tab()
        if tab == "tab-loops":
            sel = self.query_one("#loops-state", Select)
            cur = str(sel.value)
            sel.value = tui_data.STATE_FILTERS[(tui_data.STATE_FILTERS.index(cur) + 1) % len(tui_data.STATE_FILTERS)]
        elif tab == "tab-logs":
            sw = self.query_one("#logs-errors", Switch)
            sw.value = not sw.value

    def action_cycle_sort(self) -> None:
        if self._active_tab() != "tab-loops":
            return
        sel = self.query_one("#loops-sort", Select)
        cur = str(sel.value)
        sel.value = tui_data.SORT_KEYS[(tui_data.SORT_KEYS.index(cur) + 1) % len(tui_data.SORT_KEYS)]

    def action_reverse_sort(self) -> None:
        if self._active_tab() != "tab-loops":
            return
        self._sort_reverse = not self._sort_reverse
        self._render_top_bar()
        self._render_loops()

    def action_cursor_down(self) -> None:
        if isinstance(self.focused, DataTable):
            self.focused.action_cursor_down()

    def action_cursor_up(self) -> None:
        if isinstance(self.focused, DataTable):
            self.focused.action_cursor_up()


def create_app(
    stores: Sequence[Store],
    *,
    no_color: bool = False,
    auto_refresh: bool = True,
    should_stop: Callable[[], bool] | None = None,
    dirty_event: threading.Event | None = None,
    on_quit: Callable[[], None] | None = None,
) -> BrainUiApp:
    """Instantiate the read-only `BrainUiApp` cockpit for one or more brain stores."""
    return BrainUiApp(
        stores,
        no_color=no_color,
        auto_refresh=auto_refresh,
        should_stop=should_stop,
        dirty_event=dirty_event,
        on_quit=on_quit,
    )


def run_watch_ui(
    stores: Sequence[Store],
    *,
    no_color: bool = False,
    should_stop: Callable[[], bool] | None = None,
    dirty_event: threading.Event | None = None,
    on_quit: Callable[[], None] | None = None,
) -> int:
    """Run the interactive Textual cockpit on the main thread alongside `bf watch` supervision."""
    app = create_app(
        stores,
        no_color=no_color,
        auto_refresh=True,
        should_stop=should_stop,
        dirty_event=dirty_event,
        on_quit=on_quit,
    )
    result = app.run()
    return int(result) if isinstance(result, int) else 0
