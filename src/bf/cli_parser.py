"""Argument parser and `bf run ... --` passthrough splitter for Brain Framework (`bf`)."""

from __future__ import annotations

import argparse
import sys
from typing import Any, NoReturn

from bf import __version__
from bf.models import InputError

_PARSER_EXTRA: dict[str, Any] = {"suggest_on_error": True} if sys.version_info >= (3, 14) else {}


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        missing_sub = (
            "the following arguments are required: COMMAND" in message
            or "the following arguments are required: ACTION" in message
        )
        hint = f"{message}; run {self.prog} --help" if missing_sub else message
        raise InputError(hint)

    def _print_message(self, message: str, file: Any = None) -> None:
        super()._print_message(message, file)
        if message and (target := file or sys.stderr) is not None:
            target.flush()


def _add_brain_opt(parser: argparse.ArgumentParser, dest: str = "brain") -> None:
    parser.add_argument("--brain", dest=dest, action="append", metavar="PATH", help="Brain directory path.")


def _add_view_opt(parser: argparse.ArgumentParser, dest: str = "view") -> None:
    parser.add_argument(
        "--view", dest=dest, action="append", metavar="NAME", help="Restrict to a read-only view declared in bf.yaml."
    )


def _add_cmd(
    sub: Any,
    name: str,
    help_text: str,
    *,
    with_brain: bool = True,
    epilog: str = "",
    dry_run: str = "",
    loop_verb: str = "",
) -> _Parser:
    sp: _Parser = sub.add_parser(
        name,
        help=help_text,
        description=help_text,
        epilog=epilog or None,
        allow_abbrev=False,
        **_PARSER_EXTRA,
    )
    sp.add_argument(
        "--no-color", dest="no_color", action="store_true", default=argparse.SUPPRESS, help="Disable ANSI color output."
    )
    if with_brain:
        _add_brain_opt(sp)
    if dry_run:
        sp.add_argument("--dry-run", action="store_true", help=dry_run)
    if loop_verb:
        sp.add_argument("loops", nargs="*", help=f"Loop names or glob patterns to {loop_verb}.")
        sp.add_argument(
            "--all", dest="all_loops", action="store_true", help=f"{loop_verb.capitalize()} all loops in bf.yaml."
        )
    return sp


def _add_limit(sp: _Parser, dest: str, default_n: int, what: str) -> None:
    grp = sp.add_mutually_exclusive_group()
    grp.add_argument("-n", "--limit", type=int, metavar="N", help=f"Max {what} ({default_n}).")
    grp.add_argument("--all", dest=dest, action="store_true", help=f"Return all {what}.")


def _add_format(sp: _Parser, choices: tuple[str, ...], *, default: str | None = "json", help_text: str = "") -> None:
    desc = help_text or f"Output format: {', '.join(choices)} (default: {default or 'json'})."
    sp.add_argument("-f", "--format", choices=choices, default=default, help=desc)


def _register_core_commands(sub: Any) -> None:
    sp = _add_cmd(sub, "init", "Initialize a new brain directory.", with_brain=False, epilog="Example: bf init ~/brain")
    sp.add_argument("path", help="Target directory (new or empty).")
    sp.add_argument("--name", help="Brain identifier (lowercase letters, digits, hyphens).")
    sp.add_argument("--description", default="", help="Short brain description written to bf.yaml.")

    _add_cmd(
        sub,
        "build",
        "Incrementally compile notes to memories/_notes.jsonl and sync .bf/cache/index.sqlite3.",
        epilog="Example: bf build --dry-run",
        dry_run="Compile and validate notes without writing files.",
    )

    q_h = "Search and filter notes and memories via disposable SQLite FTS5 BM25 cache (read-only)."
    sp = _add_cmd(sub, "query", q_h, epilog="Example: bf query 'retention policy' --kind note --format text")
    a = sp.add_argument
    a("query", nargs="?", help="Free-text BM25 query (multi-term, accent-folded; optional with filters).")
    a("--kind", choices=("note", "memory"), default="", help="Filter by record kind.")
    a(
        "-s",
        "--scope",
        dest="scopes",
        action="append",
        default=[],
        metavar="SCOPE",
        help="Restrict to a note folder/path or memory source (repeatable).",
    )
    a("--type", dest="rtype", metavar="TYPE", help="Filter by exact record type.")
    a("--status", metavar="STATUS", help="Filter by exact record status.")
    a("--tag", metavar="TAG", help="Filter by exact tag.")
    a("--since", metavar="DATE", help="Filter records updated/created on or after ISO date/timestamp.")
    a("--until", metavar="DATE", help="Filter records updated/created on or before ISO date/timestamp.")
    a("--links-to", metavar="TARGET", help="Filter records linking to a note path, source:id, or URL.")
    a("--exclude", action="append", default=[], metavar="SOURCE", help="Exclude a noisy source (repeatable).")
    a(
        "--all-sources",
        action="store_true",
        help="Include sources excluded via sources.<name>.search or loops.<name>.ingest.search.",
    )
    a("--all-statuses", action="store_true", help="Include closed actions/ notes (status: done or cancelled).")
    _add_view_opt(sp)
    _add_limit(sp, "all_items", 20, "results")
    _add_format(sp, ("json", "jsonl", "text"))

    read_h = "Read notes, #anchor sections, source:id records, aliases, or declared sibling notes (read-only)."
    sp = _add_cmd(sub, "read", read_h, epilog="Example: bf read concepts/welcome.md --outline -f text")
    a = sp.add_argument
    a(
        "targets",
        nargs="+",
        metavar="TARGET",
        help="Note path, note#anchor, source:id, alias, or declared sibling path (one or more).",
    )
    _add_format(
        sp, ("json", "raw", "text"), help_text="Output format: json (default), raw UTF-8 text (single target), or text."
    )
    rgrp = sp.add_mutually_exclusive_group()
    rgrp.add_argument(
        "--meta",
        action="store_true",
        help="Return frontmatter/record metadata and byte size only (no body text or heading AST).",
    )
    rgrp.add_argument(
        "--outline",
        action="store_true",
        help="Return compact metadata and heading outline with per-section sizes (no body text).",
    )
    rgrp.add_argument(
        "--full",
        action="store_true",
        help="Include full compiled note arrays (headings, links, tasks, sources, sha256) in JSON output.",
    )
    a(
        "--shallow",
        action="store_true",
        help="Stop note or #anchor read at child subheadings and list skipped subheadings with sizes.",
    )
    a(
        "--no-urls",
        action="store_true",
        help="Strip inline Markdown link targets and URL autolinks (preserving code spans/fences) for token-lean reads.",
    )
    a(
        "--link-ids",
        action="store_true",
        help="Replace inline Markdown link targets and autolinks with deterministic [label][N] / [N] IDs for lazy lookup.",
    )
    a(
        "--links",
        default=None,
        metavar="SPEC",
        help="Resolve per-note link IDs: 'all' or comma-separated positive IDs/ranges (e.g. 1,4,10-12).",
    )
    a(
        "--match",
        default=None,
        metavar="QUERY",
        help="Filter blocks matching QUERY terms (accent-folded, case-insensitive, keeping enclosing headings).",
    )
    a("--max-bytes", type=int, metavar="N", help="Maximum UTF-8 response size in bytes (per target in batch reads).")
    _add_view_opt(sp)

    sp = _add_cmd(
        sub,
        "review",
        "Review stale notes, newer linked evidence, and open tasks (read-only).",
        epilog="Example: bf review --format text",
    )
    sp.add_argument(
        "--ref",
        dest="refs",
        action="append",
        default=[],
        metavar="REF",
        help="Restrict review to specific compiled note ref(s) (repeatable).",
    )
    sp.add_argument(
        "--due",
        nargs="?",
        const="30d",
        default=None,
        metavar="WINDOW",
        help="List open tasks with {: due=YYYY-MM-DD} due within WINDOW (default: 30d) or 'all'.",
    )
    _add_view_opt(sp)
    _add_limit(sp, "all_items", 20, "stale items")
    _add_format(sp, ("json", "jsonl", "text"))


def _register_inspect_commands(sub: Any) -> None:
    sp = _add_cmd(
        sub,
        "check",
        "Validate bf.yaml, schemas, notes, JSONL memories, loops, and links (read-only).",
        epilog="Example: bf check --only notes --format text",
    )
    _add_limit(sp, "all_problems", 50, "problems")
    a = sp.add_argument
    a(
        "--only",
        choices=("config", "loops", "notes", "memories"),
        help="Validate only one scope: config, loops, notes, or memories (default: all).",
    )
    a("--strict", action="store_true", help="Fail validation on any warning.")
    a(
        "--citations",
        action="store_true",
        help="Warn on unresolved inline <source>:<id> or alias citations in Markdown notes.",
    )
    a("--max-section-lines", type=int, metavar="N", help="Warn when any leaf Markdown section exceeds N lines.")
    a("--max-section-bytes", type=int, metavar="N", help="Warn when any leaf Markdown section exceeds N UTF-8 bytes.")
    _add_format(sp, ("json", "text"))

    sp = _add_cmd(
        sub,
        "status",
        "Inspect brain health, counts, and attention loops (read-only; --check exits 1, --watch refreshes live).",
        epilog="Example: bf status --watch",
    )
    a = sp.add_argument
    a("--loops", action="store_true", help="Include full per-loop status table/map (text and JSON).")
    a("--group", metavar="GROUP", help="Filter --loops output to loops in GROUP.")
    a("--check", action="store_true", help="Exit 1 when brain health reports attention or config problems.")
    a(
        "--watch",
        nargs="?",
        const=2.0,
        type=float,
        metavar="SECONDS",
        help="Live-refresh the failure-first status table every SECONDS (default: 2, read-only).",
    )
    _add_view_opt(sp)
    _add_format(sp, ("json", "text"), default=None)

    sp = _add_cmd(
        sub,
        "schema",
        "Print bundled Draft 2020-12 JSON Schemas (read-only).",
        with_brain=False,
        epilog="Example: bf schema bf",
    )
    sp.add_argument("name", nargs="?", help="Schema name: bf or record.")


def _register_loop_commands(sub: Any) -> None:
    ing_h = "Validate and save JSON/JSONL records into memories/<source>.jsonl and sync .bf/cache/index.sqlite3."
    sp = _add_cmd(
        sub,
        "ingest",
        ing_h,
        epilog="Example: sensors/github.py | bf ingest github-issues --mode upsert",
        dry_run="Validate and preview counts without writing files.",
    )
    a = sp.add_argument
    a("source", help="Source name (memories/<source>.jsonl).")
    a("--input", default="-", metavar="FILE", help="Regular JSON/JSONL file path or '-' for stdin (default: -).")
    a("--mode", choices=("upsert", "snapshot"), default="upsert", help="Write mode (default: upsert).")
    a("--schema", metavar="NAME", help="Optional schemas/<NAME>.json override (for partitioned sources).")
    a("--allow-removal", action="store_true", help="Allow --mode snapshot to empty/drop >50%% of 10+ records.")

    sp = _add_cmd(
        sub,
        "run",
        "Execute named/glob, --all, --due, or --failed cycle loops.",
        epilog="Pass extra args to one loop with `--`: bf run my-loop -- --verbose",
        dry_run="Validate and preview actions without running.",
    )
    sp.add_argument("loops", nargs="*", help="Enabled cycle loop names or glob patterns to run.")
    sp.add_argument("--group", metavar="GROUP", help="Select enabled cycle loops declared in GROUP.")
    rgrp = sp.add_mutually_exclusive_group()
    rgrp.add_argument("--due", action="store_true", help="Run scheduled and event-triggered loops due now.")
    rgrp.add_argument("--all", dest="all_loops", action="store_true", help="Run all enabled cycle loops.")
    rgrp.add_argument(
        "--failed",
        dest="failed_only",
        action="store_true",
        help="Run enabled, unpaused cycle loops in failed state (excluding event-only loops).",
    )

    sp = _add_cmd(
        sub,
        "watch",
        "Supervisor for daemon loops, note rebuilds, and concurrent cycle loops.",
        epilog="Example: bf watch --format jsonl",
    )
    w_h = "Output mode: auto (live table on TTY, jsonl on pipe/TERM=dumb), live, text, or jsonl."
    _add_format(sp, ("auto", "live", "text", "jsonl"), default="auto", help_text=w_h)

    sp = _add_cmd(
        sub,
        "emit",
        "Append a custom event to .bf/state/events.jsonl.",
        epilog='Example: bf emit loop.wake --data \'{"id":"ci-1"}\' --dedupe',
        dry_run="Validate event without appending to .bf/state/.",
    )
    a = sp.add_argument
    a("kind", help="Event kind identifier (e.g. task.ready).")
    a("--source", default="bf", help="Event source name (default: bf).")
    a("--data", metavar="JSON", help="Optional JSON object payload, or '-' to read stdin.")
    a("--dedupe", action="store_true", help="Deduplicate on kind, source, and string data.id.")


def _register_control_commands(sub: Any) -> None:
    sp = _add_cmd(
        sub,
        "events",
        "Inspect recent events in .bf/state/events.jsonl (read-only).",
        epilog="Example: bf events --kind loop.message --format text",
    )
    a = sp.add_argument
    a("--since", type=int, metavar="SEQ", help="Return events with seq > SEQ (forward).")
    a("--kind", metavar="KIND", help="Filter by exact event kind.")
    a("--source", metavar="NAME", help="Filter by exact event source.")
    _add_limit(sp, "all_items", 20, "events")
    _add_format(sp, ("json", "jsonl", "text"))

    sp = _add_cmd(
        sub,
        "logs",
        "Inspect recent structured log entries in logs/<loop>.jsonl (read-only).",
        epilog="Example: bf logs --errors -f text",
    )
    a = sp.add_argument
    a("loop", nargs="?", help="Optional loop name declared in bf.yaml (omit to merge all loops).")
    a("--errors", dest="errors_only", action="store_true", help="Show only error or non-zero exit log entries.")
    a("--run", dest="run_id", metavar="ID", help="Filter by exact BF_RUN execution identifier.")
    _add_limit(sp, "all_items", 20, "log entries")
    _add_format(sp, ("json", "jsonl", "text"))

    sp = _add_cmd(
        sub,
        "pause",
        "Pause named/glob loops or --all indefinitely (or --for DURATION) without editing bf.yaml.",
        epilog="Example: bf pause dev --for 2h",
        dry_run="Preview paused loops without writing.",
        loop_verb="pause",
    )
    sp.add_argument("--for", dest="pause_for", metavar="DURATION", help="Optional auto-resume duration.")

    _add_cmd(
        sub,
        "resume",
        "Resume paused named/glob loops or --all.",
        epilog="Example: bf resume dev",
        dry_run="Preview resumed loops without writing.",
        loop_verb="resume",
    )

    st_sp = _add_cmd(
        sub,
        "state",
        "Inspect, acknowledge, reset, or prune .bf/state/, .bf/locks/, and logs/ loop state.",
        with_brain=False,
        epilog="Example: bf state show github-issues --format text",
    )
    _add_brain_opt(st_sp, dest="state_brain")
    st_sub = st_sp.add_subparsers(dest="state_action", metavar="ACTION", parser_class=_Parser)
    st_sub.required = True
    for act, help_text, epilog, dry_run in (
        (
            "show",
            "Inspect one loop's .bf/state/<loop>.json state (read-only).",
            "Example: bf state show my-loop --format text",
            "",
        ),
        (
            "ack",
            "Clear historical dead-letter counters in one loop's .bf/state/<loop>.json without wiping history.",
            "Example: bf state ack my-loop -f text",
            "Preview dead-letter acknowledgment without writing.",
        ),
    ):
        act_sp = _add_cmd(st_sub, act, help_text, epilog=epilog, dry_run=dry_run)
        act_sp.add_argument("loop", help="Loop name declared in bf.yaml.")
        _add_format(act_sp, ("json", "text"))
    st_reset = _add_cmd(
        st_sub,
        "reset",
        "Reset .bf/state/<loop>.json state to idle anchored at current event_seq (or clear only errors with --errors).",
        epilog="Example: bf state reset my-loop --errors",
        dry_run="Preview resets without writing.",
        loop_verb="reset",
    )
    st_reset.add_argument(
        "--errors",
        dest="errors_only",
        action="store_true",
        help="Clear failure, backoff, lag, and dead-letter state without wiping cursor, watermarks, or history.",
    )
    _add_cmd(
        st_sub,
        "prune",
        "Delete orphaned .bf/state/, unlocked .bf/locks/, and logs/ artifacts for removed loops.",
        epilog="Example: bf state prune --dry-run",
        dry_run="Preview orphans without deleting.",
    )

    vw_sp = _add_cmd(
        sub,
        "view",
        "Materialize declared read-only views from bf.yaml.",
        with_brain=False,
        epilog="Example: bf view export foyer .bf/cache/views/foyer",
    )
    _add_brain_opt(vw_sp, dest="view_brain")
    vw_sub = vw_sp.add_subparsers(dest="view_action", metavar="ACTION", parser_class=_Parser)
    vw_sub.required = True
    vw_exp = _add_cmd(
        vw_sub,
        "export",
        "Export a declared view as a standalone, scrubbed, indexed brain directory.",
        epilog="Example: bf view export foyer ~/exports/foyer",
        dry_run="Validate and preview exported counts without writing files.",
    )
    vw_exp.add_argument("view_name", metavar="VIEW", help="View name declared under bf.yaml views:.")
    vw_exp.add_argument("dest", metavar="DEST", help="Target directory for the standalone projection.")
    vw_exp.add_argument("--force", action="store_true", help="Rebuild projection even when source fingerprint matches.")
    _add_format(vw_exp, ("json", "text"))


def build_parser() -> _Parser:
    """Build the complete `bf` CLI `argparse` parser."""
    p_epilog = (
        "Start small (core):\n"
        "  init, build, query, read, review, check, status, schema\n\n"
        "Automate when ready (sensors, loops & supervision):\n"
        "  ingest, run, watch, emit, events, logs, pause, resume, state, view\n\n"
        "Brain: --brain > BF_BRAIN > enclosing bf.yaml > ~/brain.\n"
        "Exit codes: 0=ok, 1=error, 2=invalid input, 130=SIGINT, 143=SIGTERM (loop scripts: 10=skipped, 75=deferred)."
    )
    p = _Parser(
        prog="bf",
        description="Brain Framework CLI.",
        epilog=p_epilog,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
        **_PARSER_EXTRA,
    )
    p.add_argument("--version", action="version", version=__version__)
    p.add_argument("--no-color", dest="no_color", action="store_true", help="Disable ANSI color output.")
    _add_brain_opt(p, dest="root_brain")
    _add_view_opt(p, dest="root_view")
    sub = p.add_subparsers(dest="command", metavar="COMMAND", parser_class=_Parser)
    sub.required = True
    _register_core_commands(sub)
    _register_inspect_commands(sub)
    _register_loop_commands(sub)
    _register_control_commands(sub)
    return p


def split_run(items: list[str]) -> tuple[list[str], list[str], bool]:
    """Split `bf run ... -- extra` into `(head, extra, has_passthrough)`."""
    if "--" in items:
        sep, idx = items.index("--"), 0
        while idx < sep:
            if (tok := items[idx]).startswith("-"):
                idx += 2 if tok in {"--brain", "--view"} else 1
                continue
            return (items[:sep], items[sep + 1 :], True) if tok == "run" else (items, [], False)
    return items, [], False
