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
    parser.add_argument(
        "--brain", dest=dest, action="append", default=None, metavar="PATH", help="Brain directory path."
    )


def _add_cmd(sub: Any, name: str, help_text: str, *, with_brain: bool = True, epilog: str = "") -> _Parser:
    sp: _Parser = sub.add_parser(
        name,
        help=help_text,
        description=help_text,
        epilog=epilog or None,
        allow_abbrev=False,
        **_PARSER_EXTRA,
    )
    sp.add_argument(
        "--no-color",
        dest="no_color",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Disable ANSI color output.",
    )
    if with_brain:
        _add_brain_opt(sp)
    return sp


def _add_limit(sp: _Parser, dest: str, default_n: int, what: str) -> None:
    grp = sp.add_mutually_exclusive_group()
    grp.add_argument("-n", "--limit", type=int, default=None, metavar="N", help=f"Max {what} ({default_n}).")
    grp.add_argument("--all", dest=dest, action="store_true", help=f"Return all {what}.")


def _register_core_commands(sub: Any) -> None:
    sp = _add_cmd(sub, "init", "Initialize a new brain directory.", with_brain=False, epilog="Example: bf init ~/brain")
    sp.add_argument("path", help="Target directory (new or empty).")
    sp.add_argument("--name", default=None, help="Brain identifier (lowercase letters, digits, hyphens).")
    sp.add_argument("--description", default="", help="Short brain description written to bf.yaml.")

    sp = _add_cmd(
        sub,
        "build",
        "Incrementally compile notes to memories/_notes.jsonl and sync .bf/cache/index.sqlite3.",
        epilog="Example: bf build --dry-run",
    )
    sp.add_argument("--dry-run", action="store_true", help="Compile and validate notes without writing files.")

    q_h = "Search and filter notes and memories via disposable SQLite FTS5 BM25 cache (read-only)."
    sp = _add_cmd(sub, "query", q_h, epilog="Example: bf query 'retention policy' --kind note --format text")
    a = sp.add_argument
    a("query", nargs="?", default=None, help="Free-text BM25 query (multi-term, accent-folded; optional with filters).")
    a("--kind", choices=("note", "memory"), default="", help="Filter by record kind.")
    a("-s", "--scope", default=None, metavar="SCOPE", help="Restrict to a note folder/path or memory source.")
    a("--type", dest="rtype", default=None, metavar="TYPE", help="Filter by exact record type.")
    a("--status", default=None, metavar="STATUS", help="Filter by exact record status.")
    a("--tag", default=None, metavar="TAG", help="Filter by exact tag.")
    a("--since", default=None, metavar="DATE", help="Filter records updated/created on or after ISO date/timestamp.")
    a("--links-to", default=None, metavar="TARGET", help="Filter records linking to a note path, source:id, or URL.")
    a("--exclude", action="append", default=[], metavar="SOURCE", help="Exclude a noisy source (repeatable).")
    a("--all-sources", action="store_true", help="Include sources excluded by bf.yaml search.exclude.")
    _add_limit(sp, "all_items", 20, "results")
    a("--format", choices=("json", "jsonl", "text"), default="json", help="Output format (default: json).")

    read_h = "Read one or more notes, #anchor sections, source:id records, aliases, or declared bf:// URIs (read-only)."
    sp = _add_cmd(sub, "read", read_h, epilog="Example: bf read concepts/welcome.md --outline --format text")
    a = sp.add_argument
    a(
        "targets",
        nargs="+",
        metavar="TARGET",
        help="Note path, note#anchor, source:id, alias, or bf:// URI (one or more).",
    )
    a(
        "--format",
        choices=("json", "raw", "text"),
        default="json",
        help="Output format: json (default), raw UTF-8 text (single target), or calm human text.",
    )
    rgrp = sp.add_mutually_exclusive_group()
    rgrp.add_argument(
        "--outline",
        action="store_true",
        help="Return compact metadata and heading outline with per-section sizes (no body text).",
    )
    rgrp.add_argument(
        "--full",
        action="store_true",
        help="Include full compiled note arrays (headings, links, tasks, sha256) in JSON output.",
    )
    a(
        "--max-bytes",
        type=int,
        default=None,
        metavar="N",
        help="Maximum UTF-8 response size in bytes (per target in batch reads).",
    )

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
    _add_limit(sp, "all_items", 20, "stale items")
    sp.add_argument(
        "--format", choices=("json", "jsonl", "text"), default="json", help="Output format (default: json)."
    )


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
        default=None,
        help="Validate only one scope: config, loops, notes, or memories (default: all).",
    )
    a(
        "--strict",
        action="store_true",
        help="Fail validation on any warning.",
    )
    a("--format", choices=("json", "text"), default="json", help="Output format (default: json).")

    sp = _add_cmd(
        sub,
        "status",
        "Inspect brain health, counts, and attention loops (read-only; use --check to exit 1 or --watch for live refresh).",
        epilog="Example: bf status --watch",
    )
    a = sp.add_argument
    a("--loops", action="store_true", help="Include full per-loop status table/map (text and JSON).")
    a("--check", action="store_true", help="Exit 1 when brain health reports attention or config problems.")
    a(
        "--watch",
        nargs="?",
        const=2.0,
        default=None,
        type=float,
        metavar="SECONDS",
        help="Live-refresh the failure-first status table every SECONDS (default: 2, read-only).",
    )
    a(
        "--format",
        choices=("json", "text"),
        default=None,
        help="Output format (default: json; text for compact overview).",
    )

    sp = _add_cmd(
        sub,
        "schema",
        "Print bundled Draft 2020-12 JSON Schemas (read-only).",
        with_brain=False,
        epilog="Example: bf schema bf",
    )
    sp.add_argument("name", nargs="?", default=None, help="Schema name: bf or record.")


def _register_loop_commands(sub: Any) -> None:
    ing_h = "Validate and save JSON/JSONL records into memories/<source>.jsonl and sync .bf/cache/index.sqlite3."
    sp = _add_cmd(sub, "ingest", ing_h, epilog="Example: sensors/github.py | bf ingest github-issues --mode upsert")
    a = sp.add_argument
    a("source", help="Source name (memories/<source>.jsonl).")
    a("--input", default="-", metavar="FILE", help="Regular JSON/JSONL file path or '-' for stdin (default: -).")
    a("--mode", choices=("upsert", "snapshot"), default="upsert", help="Write mode (default: upsert).")
    a("--schema", default=None, metavar="NAME", help="Optional schemas/<NAME>.json override (for partitioned sources).")
    a("--allow-removal", action="store_true", help="Allow --mode snapshot to empty/drop >50%% of 10+ records.")
    a("--dry-run", action="store_true", help="Validate and preview counts without writing files.")

    run_h = "Execute named/glob, --all, --due, or --failed cycle loops."
    sp = _add_cmd(sub, "run", run_h, epilog="Pass extra args to one loop with `--`: bf run my-loop -- --verbose")
    sp.add_argument("loops", nargs="*", help="Enabled cycle loop names or glob patterns to run.")
    rgrp = sp.add_mutually_exclusive_group()
    rgrp.add_argument("--due", action="store_true", help="Run scheduled and event-triggered loops due now.")
    rgrp.add_argument("--all", dest="all_loops", action="store_true", help="Run all enabled cycle loops.")
    rgrp.add_argument(
        "--failed",
        dest="failed_only",
        action="store_true",
        help="Run enabled, unpaused cycle loops in failed state (excluding event-only loops).",
    )
    sp.add_argument("--dry-run", action="store_true", help="Validate and preview actions without running.")

    sp = _add_cmd(
        sub,
        "watch",
        "Supervisor for daemon loops, note rebuilds, and concurrent cycle loops.",
        epilog="Example: bf watch --format jsonl",
    )
    w_h = "Output mode: auto (live table on TTY, jsonl on pipe/TERM=dumb), live (in-place table), text (scrolling log), or jsonl."
    sp.add_argument("--format", choices=("auto", "live", "text", "jsonl"), default="auto", help=w_h)

    emit_e = 'Example: bf emit loop.wake --in 15m --data \'{"id":"ci-1"}\' --dedupe'
    sp = _add_cmd(
        sub, "emit", "Append a custom event to .bf/state/events.jsonl (or schedule via --in/--at).", epilog=emit_e
    )
    a = sp.add_argument
    a("kind", help="Event kind identifier (e.g. task.ready).")
    a("--source", default="bf", help="Event source name (default: bf).")
    a("--data", default=None, metavar="JSON", help="Optional JSON object payload, or '-' to read stdin.")
    dgrp = sp.add_mutually_exclusive_group()
    dgrp.add_argument("--in", dest="delay_in", default=None, metavar="DURATION", help="Delay delivery (e.g. 15m, 2h).")
    dgrp.add_argument("--at", dest="deliver_at", default=None, metavar="ISO", help="Deliver at ISO timestamp with TZ.")
    a("--dedupe", action="store_true", help="Deduplicate on kind, source, and string data.id.")
    a("--dry-run", action="store_true", help="Validate event without appending to .bf/state/.")


def _register_control_commands(sub: Any) -> None:
    sp = _add_cmd(
        sub,
        "events",
        "Inspect recent events in .bf/state/events.jsonl or pending delayed --timers (read-only).",
        epilog="Example: bf events --kind loop.message --format text",
    )
    a = sp.add_argument
    egrp = sp.add_mutually_exclusive_group()
    egrp.add_argument("--since", type=int, default=None, metavar="SEQ", help="Return events with seq > SEQ (forward).")
    egrp.add_argument("--timers", action="store_true", help="List pending delayed events in .bf/state/timers.jsonl.")
    a("--kind", default=None, metavar="KIND", help="Filter by exact event kind.")
    a("--source", default=None, metavar="NAME", help="Filter by exact event source.")
    _add_limit(sp, "all_items", 20, "events")
    a("--format", choices=("json", "jsonl", "text"), default="json", help="Output format (default: json).")

    sp = _add_cmd(
        sub,
        "pause",
        "Pause named/glob loops or --all indefinitely (or --for DURATION) without editing bf.yaml.",
        epilog="Example: bf pause dev --for 2h",
    )
    sp.add_argument("loops", nargs="*", help="Loop names or glob patterns to pause.")
    sp.add_argument("--all", dest="all_loops", action="store_true", help="Pause all loops in bf.yaml.")
    sp.add_argument("--for", dest="pause_for", default=None, metavar="DURATION", help="Optional auto-resume duration.")
    sp.add_argument("--dry-run", action="store_true", help="Preview paused loops without writing.")

    sp = _add_cmd(sub, "resume", "Resume paused named/glob loops or --all.", epilog="Example: bf resume dev")
    sp.add_argument("loops", nargs="*", help="Loop names or glob patterns to resume.")
    sp.add_argument("--all", dest="all_loops", action="store_true", help="Resume all loops in bf.yaml.")
    sp.add_argument("--dry-run", action="store_true", help="Preview resumed loops without writing.")

    st_sp = _add_cmd(
        sub,
        "state",
        "Inspect, reset, or prune .bf/state/, .bf/locks/, and logs/ loop state.",
        with_brain=False,
        epilog="Example: bf state show github-issues",
    )
    _add_brain_opt(st_sp, dest="state_brain")
    st_sub = st_sp.add_subparsers(dest="state_action", metavar="ACTION", parser_class=_Parser)
    st_sub.required = True
    st_show = _add_cmd(
        st_sub,
        "show",
        "Inspect one loop's .bf/state/<loop>.json state (read-only).",
        epilog="Example: bf state show my-loop",
    )
    st_show.add_argument("loop", help="Loop name declared in bf.yaml.")
    st_reset = _add_cmd(
        st_sub,
        "reset",
        "Reset .bf/state/<loop>.json state to idle anchored at current event_seq.",
        epilog="Example: bf state reset my-loop --dry-run",
    )
    st_reset.add_argument("loops", nargs="*", help="Loop names or glob patterns to reset.")
    st_reset.add_argument("--all", dest="all_loops", action="store_true", help="Reset all loops in bf.yaml.")
    st_reset.add_argument("--dry-run", action="store_true", help="Preview resets without writing.")
    st_prune = _add_cmd(
        st_sub,
        "prune",
        "Delete orphaned .bf/state/, unlocked .bf/locks/, and logs/ artifacts for removed loops.",
        epilog="Example: bf state prune --dry-run",
    )
    st_prune.add_argument("--dry-run", action="store_true", help="Preview orphans without deleting.")


def build_parser() -> _Parser:
    """Build the complete `bf` CLI `argparse` parser."""
    p_epilog = (
        "Start small (core):\n"
        "  init, build, query, read, review, check, status, schema\n\n"
        "Automate when ready (sensors, loops & supervision):\n"
        "  ingest, run, watch, emit, events, pause, resume, state\n\n"
        "Brain: --brain > BF_BRAIN > enclosing bf.yaml > ~/brain.\n"
        "Exit codes: 0=ok, 1=error, 2=invalid input, 130=SIGINT, 143=SIGTERM."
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
            if (tok := items[idx]) == "--brain" or tok.startswith("-"):
                idx += 2 if tok == "--brain" else 1
                continue
            return (items[:sep], items[sep + 1 :], True) if tok == "run" else (items, [], False)
    return items, [], False
