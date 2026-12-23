"""Argument parser and `bf run ... --` passthrough splitter for Brain Framework (`bf`)."""

from __future__ import annotations

import argparse
import sys
from typing import Any, NoReturn, override

from bf.models import InputError


class _VersionAction(argparse.Action):
    def __init__(
        self, option_strings: list[str], dest: str = argparse.SUPPRESS, default: str = argparse.SUPPRESS
    ) -> None:
        super().__init__(
            option_strings=option_strings,
            dest=dest,
            default=default,
            nargs=0,
            help="Show program's version number and exit.",
        )

    @override
    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: Any,
        option_string: str | None = None,
    ) -> None:
        import bf

        sys.stdout.write(f"{bf.__version__}\n")
        sys.stdout.flush()
        parser.exit(0)


_PARSER_EXTRA: dict[str, Any] = {"suggest_on_error": True} if sys.version_info >= (3, 14) else {}


class _Parser(argparse.ArgumentParser):
    @override
    def error(self, message: str) -> NoReturn:
        missing_sub = (
            "the following arguments are required: COMMAND" in message
            or "the following arguments are required: ACTION" in message
        )
        hint = f"{message}; run {self.prog} --help" if missing_sub else message
        raise InputError(hint)

    @override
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
    sp = sub.add_parser(
        name,
        help=help_text,
        description=help_text,
        epilog=epilog or None,
        allow_abbrev=False,
        **_PARSER_EXTRA,
    )
    if not isinstance(sp, _Parser):
        raise TypeError(f"expected _Parser subcommand for {name!r}")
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
    a(
        "-C",
        "--context",
        type=int,
        default=0,
        metavar="N",
        help="Include N adjacent blocks before and after each --match hit (0..20).",
    )
    a("--max-bytes", type=int, metavar="N", help="Maximum UTF-8 response size in bytes (per target in batch reads).")
    a(
        "--budget",
        type=int,
        metavar="N",
        help="Total UTF-8 byte budget shared across targets in --format text batch reads.",
    )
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
    a("-v", "--verbose", action="store_true", help="Show loop descriptions for healthy loops in --loops text output.")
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
    w_h = "Output mode: auto (live cockpit on TTY, jsonl on pipe/TERM=dumb), live, text, or jsonl."
    _add_format(sp, ("auto", "live", "text", "jsonl"), default="auto", help_text=w_h)
    sp.add_argument(
        "--theme",
        choices=("auto", "light", "dark"),
        default="auto",
        help="Cockpit palette mode: auto (detect terminal light/dark), light, or dark.",
    )

    sp = _add_cmd(
        sub,
        "emit",
        "Append a custom event to .bf/state/events.jsonl (or schedule a one-shot timer with --at/--in).",
        epilog='Example: bf emit loop.wake --data \'{"id":"ci-1"}\' --dedupe',
        dry_run="Validate event or timer without appending to .bf/state/.",
    )
    a = sp.add_argument
    a("kind", help="Event kind identifier (e.g. task.ready).")
    a("--source", default="bf", help="Event source name (default: bf).")
    a("--data", metavar="JSON", help="Optional JSON object payload, or '-' to read stdin.")
    a("--dedupe", action="store_true", help="Deduplicate on kind, source, and string data.id.")
    tgrp = sp.add_mutually_exclusive_group()
    tgrp.add_argument("--at", metavar="ISO", help="Schedule one-shot timer at ISO date/timestamp.")
    tgrp.add_argument(
        "--in", dest="in_dur", metavar="DUR", help="Schedule one-shot timer after duration (e.g. 30m, 2d)."
    )
    a("--id", dest="timer_id", metavar="ID", help="Optional stable timer ID for replacement (requires --at or --in).")


def _register_state_command(sub: Any) -> None:
    st_sp = _add_cmd(
        sub,
        "state",
        "Inspect, store KV, reset, or prune .bf/state/, .bf/locks/, and logs/ loop state.",
        with_brain=False,
        epilog="Example: bf state show github-issues --format text",
    )
    _add_brain_opt(st_sp, dest="state_brain")
    st_sub = st_sp.add_subparsers(dest="state_action", metavar="ACTION", parser_class=_Parser)
    st_sub.required = True
    st_show = _add_cmd(
        st_sub,
        "show",
        "Inspect one loop's .bf/state/<loop>.json state (read-only).",
        epilog="Example: bf state show my-loop --format text",
    )
    st_show.add_argument("loop", help="Loop name declared in bf.yaml.")
    _add_format(st_show, ("json", "text"))

    kv_sp = _add_cmd(
        st_sub,
        "kv",
        "Read or atomically update per-loop JSON key-value state (.bf/state/<loop>/kv.json).",
        with_brain=False,
        epilog="Example: bf state kv set --loop my-loop cursor 42 --json",
    )
    _add_brain_opt(kv_sp, dest="kv_brain")
    kv_sub = kv_sp.add_subparsers(dest="kv_action", metavar="KV_ACTION", parser_class=_Parser)
    kv_sub.required = True

    kv_get = _add_cmd(
        kv_sub,
        "get",
        "Read one key or all keys from .bf/state/<loop>/kv.json (read-only).",
        epilog="Example: bf state kv get --loop my-loop cursor",
    )
    kv_get.add_argument("--loop", default="", help="Loop name declared in bf.yaml (defaults to BF_LOOP).")
    kv_get.add_argument("key", nargs="?", default="", help="Optional key to read (omit to list all keys).")
    _add_format(kv_get, ("json", "text", "raw"))

    kv_set = _add_cmd(
        kv_sub,
        "set",
        "Atomically store a key in .bf/state/<loop>/kv.json (0600).",
        epilog="Example: bf state kv set --loop my-loop cursor 42 --json",
        dry_run="Validate KV update without writing.",
    )
    kv_set.add_argument("--loop", default="", help="Loop name declared in bf.yaml (defaults to BF_LOOP).")
    kv_set.add_argument("key", help="Key name (letters, digits, '.', '_', '-').")
    kv_set.add_argument("value", help="Value string, or '-' to read stdin.")
    kv_set.add_argument("--json", dest="as_json", action="store_true", help="Parse VALUE as JSON.")
    kv_set.add_argument("--ttl", default="", metavar="DUR", help="Optional key expiry duration (e.g. 1h, 14d).")

    kv_del = _add_cmd(
        kv_sub,
        "del",
        "Atomically delete a key from .bf/state/<loop>/kv.json.",
        epilog="Example: bf state kv del --loop my-loop cursor",
        dry_run="Preview deletion without writing.",
    )
    kv_del.add_argument("--loop", default="", help="Loop name declared in bf.yaml (defaults to BF_LOOP).")
    kv_del.add_argument("key", help="Key name to remove.")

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
    a(
        "--exclude-kind",
        dest="exclude_kinds",
        action="append",
        default=[],
        metavar="KIND",
        help="Exclude event kind (repeatable).",
    )
    a("--all-kinds", action="store_true", help="Include noisy kinds such as notes.built excluded by default.")
    _add_limit(sp, "all_items", 20, "events")
    _add_format(sp, ("json", "jsonl", "text"))

    sp = _add_cmd(
        sub,
        "logs",
        "Inspect recent structured log entries in logs/<loop>.jsonl (read-only).",
        epilog="Example: bf logs --errors --since 24h -f text",
    )
    a = sp.add_argument
    a("loop", nargs="?", help="Optional loop name declared in bf.yaml (omit to merge all loops).")
    a("--errors", dest="errors_only", action="store_true", help="Show only error or non-zero exit log entries.")
    a("--run", dest="run_id", metavar="ID", help="Filter by exact BF_RUN execution identifier.")
    a(
        "--since",
        default="",
        metavar="WHEN",
        help="Filter entries at or after duration (e.g. 24h, 7d) or ISO date/timestamp.",
    )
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

    _register_state_command(sub)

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

    _register_timers_and_intents_commands(sub)


def _register_timers_and_intents_commands(sub: Any) -> None:
    tm_sp = _add_cmd(
        sub,
        "timers",
        "Inspect or cancel pending one-shot event timers (.bf/state/timers.json).",
        with_brain=False,
        epilog="Example: bf timers list -f text",
    )
    _add_brain_opt(tm_sp, dest="timers_brain")
    tm_sub = tm_sp.add_subparsers(dest="timers_action", metavar="ACTION", parser_class=_Parser)
    tm_sub.required = True
    tm_ls = _add_cmd(tm_sub, "list", "List pending one-shot timers sorted by fire_at (read-only).")
    tm_ls.add_argument("--kind", default="", metavar="KIND", help="Filter by exact event kind.")
    tm_ls.add_argument("--source", default="", metavar="NAME", help="Filter by exact event source.")
    _add_limit(tm_ls, "all_items", 20, "timers")
    _add_format(tm_ls, ("json", "jsonl", "text"))
    tm_cn = _add_cmd(tm_sub, "cancel", "Cancel a pending timer by ID.", dry_run="Preview cancellation without writing.")
    tm_cn.add_argument("timer_id", metavar="ID", help="Pending timer ID.")

    in_sp = _add_cmd(
        sub,
        "intent",
        "Propose, inspect, approve, reject, or prune SHA-256-sealed action intents.",
        with_brain=False,
        epilog="Example: bf intent list -f text",
    )
    _add_brain_opt(in_sp, dest="intent_brain")
    in_sub = in_sp.add_subparsers(dest="intent_action", metavar="ACTION", parser_class=_Parser)
    in_sub.required = True

    in_prop = _add_cmd(in_sub, "propose", "Propose a pending action intent.", dry_run="Preview intent without writing.")
    in_prop.add_argument("kind", help="Intent kind identifier (e.g. gmail.draft).")
    in_prop.add_argument("--title", required=True, metavar="TEXT", help="Short single-line summary for humans.")
    in_prop.add_argument("--source", default="bf", metavar="NAME", help="Originating source/loop name (default: bf).")
    in_prop.add_argument("--data", default=None, metavar="JSON", help="Optional JSON object payload, or '-' for stdin.")
    in_prop.add_argument("--expires", default="7d", metavar="DUR", help="Pending expiry duration (default: 7d).")
    itgrp = in_prop.add_mutually_exclusive_group()
    itgrp.add_argument("--at", default="", metavar="ISO", help="Optional earliest execution time (ISO date/timestamp).")
    itgrp.add_argument("--in", dest="in_dur", default="", metavar="DUR", help="Optional earliest execution delay.")
    in_prop.add_argument("--dedupe-key", default="", metavar="KEY", help="Deduplicate active pending intents by key.")
    _add_view_opt(in_prop)

    in_ls = _add_cmd(in_sub, "list", "List action intents (read-only).")
    in_ls.add_argument("--status", default="pending", choices=("pending", "approved", "rejected", "expired", "all"))
    in_ls.add_argument("--kind", default="", metavar="KIND", help="Filter by exact intent kind.")
    _add_limit(in_ls, "all_items", 20, "intents")
    _add_format(in_ls, ("json", "jsonl", "text"))

    in_sh = _add_cmd(in_sub, "show", "Inspect one action intent by ID (read-only).")
    in_sh.add_argument("intent_id", metavar="ID", help="Intent ID.")
    _add_format(in_sh, ("json", "text"))

    in_app = _add_cmd(
        in_sub,
        "approve",
        "Approve a pending intent and emit or schedule intent.approved.",
        dry_run="Preview approval without writing.",
    )
    in_app.add_argument("intent_id", metavar="ID", help="Intent ID.")
    in_app.add_argument(
        "--sha256",
        dest="sha256_prefix",
        default="",
        metavar="HEX",
        help="Optional SHA-256 prefix check (7..64 hex chars).",
    )
    in_app.add_argument("--reason", default="", metavar="TEXT", help="Optional approval note.")
    iagrp = in_app.add_mutually_exclusive_group()
    iagrp.add_argument("--at", default="", metavar="ISO", help="Schedule execution at ISO date/timestamp.")
    iagrp.add_argument("--in", dest="in_dur", default="", metavar="DUR", help="Schedule execution after duration.")

    in_rej = _add_cmd(
        in_sub,
        "reject",
        "Reject a pending intent and emit intent.rejected.",
        dry_run="Preview rejection without writing.",
    )
    in_rej.add_argument("intent_id", metavar="ID", help="Intent ID.")
    in_rej.add_argument("--reason", default="", metavar="TEXT", help="Optional rejection reason.")

    in_pr = _add_cmd(
        in_sub,
        "prune",
        "Remove non-pending/expired intents older than --older-than.",
        dry_run="Preview prune without writing.",
    )
    in_pr.add_argument("--older-than", default="30d", metavar="DUR", help="Retention duration (default: 30d).")


def build_parser() -> _Parser:
    """Build the complete `bf` CLI `argparse` parser."""
    p_epilog = (
        "Start small (core):\n"
        "  init, build, query, read, review, check, status, schema\n\n"
        "Automate when ready (sensors, loops & supervision):\n"
        "  ingest, run, watch, emit, timers, intent, events, logs, pause, resume, state, view\n\n"
        "Brain: --brain > enclosing bf.yaml > BF_BRAIN > ~/brain (BF_BRAIN locked when BF_VIEW is set).\n"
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
    p.add_argument("--version", action=_VersionAction)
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
