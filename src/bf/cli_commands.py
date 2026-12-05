"""Lazy-importing CLI subcommand handlers for `bf`."""

from __future__ import annotations

import argparse
import os
import signal
import stat
import sys
import threading
from collections.abc import Callable, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any

from bf import models
from bf.models import MAX_BATCH, Error, InputError, printable, redact_secrets, terminal
from bf.render_text import stdout_color
from bf.storage import expand


class _SigFlag:
    """Signal-safe boolean cancellation flag for `bf run`."""

    __slots__ = ("_val",)

    def __init__(self) -> None:
        self._val = False

    def is_set(self) -> bool:
        return self._val

    def set(self) -> None:
        self._val = True


def _check_piped_stdin(hint: str) -> None:
    if sys.stdin is None or getattr(sys.stdin, "closed", False):
        raise InputError(f"stdin is closed; {hint}")
    try:
        if sys.stdin.isatty():
            raise InputError(f"stdin is a terminal; {hint}")
    except ValueError as err:
        raise InputError(f"stdin is closed; {hint}") from err
    if getattr(sys.stdin, "buffer", None) is None:
        raise InputError(f"stdin is closed; {hint}")


def _read_in(spec: str) -> bytes:
    try:
        if spec == "-":
            if sys.stdin is None or getattr(sys.stdin, "closed", False) or getattr(sys.stdin, "buffer", None) is None:
                raise InputError("stdin is closed; pipe input or pass a file path")
            data = sys.stdin.buffer.read(MAX_BATCH + 1)
        else:
            path = expand(Path(spec))
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)
            with os.fdopen(fd, "rb") as fh:
                if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                    raise InputError("--input must be a regular file (use '-' for pipes/stdin)")
                data = fh.read(MAX_BATCH + 1)
    except InputError:
        raise
    except (OSError, ValueError) as err:
        detail = getattr(err, "strerror", None)
        raise Error(f"cannot read input file{f' ({detail})' if detail else ''}") from err
    if len(data) > MAX_BATCH:
        raise Error(f"input exceeds {MAX_BATCH} bytes; split the batch")
    return data


def _use_color(args: argparse.Namespace) -> bool:
    return stdout_color(no_color=bool(getattr(args, "no_color", False)))


def _write_text(text: str) -> None:
    sys.stdout.buffer.write(text.encode("utf-8"))
    sys.stdout.flush()


def _emit(payload: object) -> None:
    sys.stdout.buffer.write(terminal(payload))
    sys.stdout.flush()


def _emit_fmt(res: dict[str, Any], fmt: str, *, review: bool = False) -> None:
    if fmt == "json":
        return _emit(res)
    rows = res["stale"] if review else res["items"]
    for row in rows:
        sys.stdout.buffer.write(terminal(row))
    sys.stdout.flush()
    if res.get("truncated"):
        sys.stderr.write(f"bf: warning: truncated to {len(rows)} items; pass -n/--limit or --all for more\n")
    return None


def _parse_emit_data(raw: bytes | str, max_bytes: int, *, dedupe: bool, empty_msg: str) -> dict[str, Any]:
    size = len(raw) if isinstance(raw, bytes) else len(raw.encode("utf-8"))
    if size > max_bytes:
        raise Error(f"--data exceeds {max_bytes} bytes")
    if not raw.strip():
        raise InputError(empty_msg)
    try:
        parsed = models.decode(raw, "--data")
    except Error as err:
        raise InputError(str(err)) from err
    if not isinstance(parsed, dict):
        raise InputError("--data must be a JSON object")
    if dedupe and (not isinstance(parsed.get("id"), str) or not str(parsed["id"]).strip()):
        raise InputError("--dedupe requires a non-empty string 'id' in --data")
    return parsed


def _nonempty_opts(*pairs: tuple[str, str | None]) -> None:
    for flag, val in pairs:
        if val is not None and not val.strip():
            raise InputError(f"{flag} must be nonempty")


def _check_limit(limit: int | None, *, default: int, all_items: bool) -> int:
    lim = default if limit is None else limit
    if not all_items and not (1 <= lim <= 5000):
        raise InputError("limit must be between 1 and 5000")
    return lim


def _check_loop_xor(loop_names: Sequence[str], all_loops: bool) -> None:
    if bool(loop_names) == bool(all_loops):
        raise InputError("specify loop names/patterns or --all (mutually exclusive)")


def _cmd_schema(args: argparse.Namespace, _brain_arg: str, _extra: list[str], _has_pt: bool) -> int:
    from bf import schemas

    _emit(schemas.get_schema(args.name) if args.name is not None else schemas.export_schemas())
    return 0


def _cmd_init(args: argparse.Namespace, _brain_arg: str, _extra: list[str], _has_pt: bool) -> int:
    from bf import engine

    _nonempty_opts(("path", args.path), ("--name", args.name))
    _emit(engine.init_brain(Path(args.path), name=args.name or "", description=args.description))
    return 0


def _cmd_watch(args: argparse.Namespace, brain_arg: str, _extra: list[str], _has_pt: bool) -> int:
    from bf import config, watch

    return int(watch.serve(config.select(brain_arg), fmt=args.format, color=_use_color(args)).get("exit_code", 0))


def _cmd_status(args: argparse.Namespace, brain_arg: str, _extra: list[str], _has_pt: bool) -> int:
    from bf import config, status

    if args.watch is not None:
        if args.format == "json":
            raise InputError("--watch cannot be combined with --format json")
        if args.check:
            raise InputError("--watch cannot be combined with --check")
        status.validate_watch_interval(args.watch)
        return status.watch_status(config.select(brain_arg), interval=args.watch, color=_use_color(args))
    eff_fmt = args.format or "json"
    res = status.status_summary(config.select(brain_arg), include_loops=args.loops)
    if eff_fmt == "text":
        from bf import render

        _write_text(render.format_status_text(res, color=_use_color(args)))
    else:
        _emit(res)
    return (0 if res.get("ok", True) else 1) if args.check else 0


def _cmd_pause(args: argparse.Namespace, brain_arg: str, _extra: list[str], _has_pt: bool) -> int:
    from bf import config, state

    _check_loop_xor(args.loops, args.all_loops)
    dur_s: int | None = None
    if args.pause_for is not None:
        try:
            dur_s = models.parse_duration(args.pause_for, "--for", maximum=31_557_600)
        except Error as err:
            raise InputError(str(err)) from err
    store = config.select(brain_arg)
    _emit(state.pause_loops(store, args.loops, all_loops=args.all_loops, duration_s=dur_s, dry_run=args.dry_run))
    return 0


def _cmd_resume(args: argparse.Namespace, brain_arg: str, _extra: list[str], _has_pt: bool) -> int:
    from bf import config, state

    _check_loop_xor(args.loops, args.all_loops)
    _emit(state.resume_loops(config.select(brain_arg), args.loops, all_loops=args.all_loops, dry_run=args.dry_run))
    return 0


def _cmd_events(args: argparse.Namespace, brain_arg: str, _extra: list[str], _has_pt: bool) -> int:
    from bf import config, events

    _nonempty_opts(("--kind", args.kind), ("--source", args.source))
    lim = 20 if args.limit is None else args.limit
    events.validate_list_events_args(
        since=args.since, kind=args.kind or "", source=args.source or "", limit=lim, all_items=args.all_items
    )
    store = config.select(brain_arg)
    res = events.list_events(
        store,
        config.load(store).name,
        since=args.since,
        kind=args.kind or "",
        source=args.source or "",
        timers_only=args.timers,
        limit=lim,
        all_items=args.all_items,
    )
    if args.format == "text":
        from bf import render_text

        _write_text(render_text.format_events_text(res, color=_use_color(args)))
    else:
        _emit_fmt(res, args.format, review=False)
    return 0


def _cmd_state(args: argparse.Namespace, brain_arg: str, _extra: list[str], _has_pt: bool) -> int:
    from bf import config, state

    if args.state_action == "show":
        if not models.NAME_RE.fullmatch(args.loop):
            raise InputError("loop name must use lowercase letters, digits, and hyphens")
        _emit(state.show_loop_state(config.select(brain_arg), args.loop))
        return 0
    if args.state_action == "prune":
        _emit(state.prune_state(config.select(brain_arg), dry_run=args.dry_run))
        return 0
    _check_loop_xor(args.loops, args.all_loops)
    _emit(state.reset_loops(config.select(brain_arg), args.loops, all_loops=args.all_loops, dry_run=args.dry_run))
    return 0


def _parse_emit_schedule(args: argparse.Namespace) -> tuple[int | None, Any]:
    from datetime import datetime

    if args.delay_in is None and args.deliver_at is None:
        return None, None
    try:
        if args.delay_in is not None:
            return models.parse_duration(args.delay_in, "--in", maximum=31_557_600), None
        return None, datetime.fromisoformat(models.normalize_time(args.deliver_at, "--at"))
    except Error as err:
        raise InputError(str(err)) from err


def _cmd_emit(args: argparse.Namespace, brain_arg: str, _extra: list[str], _has_pt: bool) -> int:
    from datetime import UTC, datetime, timedelta

    from bf import config, events

    if not models.EVENT_KIND_RE.fullmatch(args.kind):
        raise InputError("event kind must match ^[a-z][a-z0-9._-]{0,127}$")
    if not models.NAME_RE.fullmatch(args.source):
        raise InputError("event source must use lowercase letters, digits, and hyphens")
    delay_s, target_dt = _parse_emit_schedule(args)
    raw_data: dict[str, Any] = {}
    if args.data is not None and args.data != "-":
        raw_data = _parse_emit_data(
            args.data, events.MAX_EVENT_LINE, dedupe=args.dedupe, empty_msg="--data must be a JSON object or '-'"
        )
    elif args.data is None and args.dedupe:
        raise InputError("--dedupe requires a non-empty string 'id' in --data")
    store = config.select(brain_arg)
    brain_name = config.load(store).name
    if args.data == "-":
        _check_piped_stdin("pipe JSON object or pass --data JSON")
        raw_in = sys.stdin.buffer.read(events.MAX_EVENT_LINE + 1)
        raw_data = _parse_emit_data(
            raw_in, events.MAX_EVENT_LINE, dedupe=args.dedupe, empty_msg="--data - received empty stdin"
        )
    if delay_s is not None or target_dt is not None:
        now_dt = datetime.now(UTC)
        eff_target = now_dt + timedelta(seconds=delay_s) if delay_s is not None else target_dt
        assert eff_target is not None  # noqa: S101
        tmr, deduped = events.schedule_event(
            store,
            args.kind,
            args.source,
            raw_data,
            deliver_at=eff_target,
            dedupe=args.dedupe,
            dry_run=args.dry_run,
            now=now_dt,
        )
        _emit(
            {
                "ok": True,
                "brain": brain_name,
                "mode": "timer",
                "timer": tmr,
                "deduped": deduped,
                "dry_run": args.dry_run,
            }
        )
        return 0
    ev, deduped = events.append_event(store, args.kind, args.source, raw_data, dedupe=args.dedupe, dry_run=args.dry_run)
    _emit({"ok": True, "brain": brain_name, "mode": "event", "event": ev, "deduped": deduped, "dry_run": args.dry_run})
    return 0


def _cmd_check(args: argparse.Namespace, brain_arg: str, _extra: list[str], _has_pt: bool) -> int:
    from bf import config, verify

    lim = _check_limit(args.limit, default=50, all_items=args.all_problems)
    res = verify.validate(
        config.select(brain_arg), limit=lim, all_problems=args.all_problems, strict=args.strict, only=args.only or ""
    )
    if args.format == "text":
        from bf import render_text

        _write_text(render_text.format_check_text(res, color=_use_color(args)))
    else:
        _emit(res)
    return 0 if res["ok"] else 1


def _cmd_run(args: argparse.Namespace, brain_arg: str, extra: list[str], has_passthrough: bool) -> int:
    from bf import config, loops

    if bool(args.loops) + bool(args.due) + bool(args.all_loops) + bool(args.failed_only) != 1:
        raise InputError("specify loop names/patterns, --due, --all, or --failed (mutually exclusive)")
    if (extra or has_passthrough) and (args.due or args.all_loops or args.failed_only):
        raise InputError("passthrough -- arguments require a single loop")
    store = config.select(brain_arg)
    stop_ev, term_ev = _SigFlag(), _SigFlag()
    on_main = threading.current_thread() is threading.main_thread()

    def _on_term(*_a: object) -> None:
        term_ev.set()
        stop_ev.set()

    prev_term = signal.signal(signal.SIGTERM, _on_term) if on_main else None
    try:
        res = loops.run_loops(
            store,
            args.loops,
            due_only=args.due,
            all_loops=args.all_loops,
            failed_only=args.failed_only,
            extra_args=extra,
            has_passthrough=has_passthrough,
            dry_run=args.dry_run,
            stop_event=stop_ev,
            term_event=term_ev,
        )
    finally:
        if on_main and prev_term is not None:
            with suppress(OSError, ValueError):
                signal.signal(signal.SIGTERM, prev_term)
    _emit(res)
    return 143 if term_ev.is_set() else (0 if res["ok"] else 1)


def _cmd_ingest(args: argparse.Namespace, brain_arg: str, _extra: list[str], _has_pt: bool) -> int:
    from bf import config, records

    _nonempty_opts(("--input", args.input), ("--schema", args.schema))
    records.validate_ingest_args(
        args.source, mode=args.mode, schema_name=args.schema or "", allow_removal=args.allow_removal
    )
    store = config.select(brain_arg)
    if args.input == "-":
        _check_piped_stdin("pipe JSON records or pass --input FILE")
    res = records.ingest(
        store,
        args.source,
        _read_in(args.input),
        mode=args.mode,
        schema_name=args.schema or "",
        allow_removal=args.allow_removal,
        dry_run=args.dry_run,
    )
    _emit(res)
    if warn := res.get("index_warning"):
        sys.stderr.write(f"bf: warning: {warn}\n")
    return 0


def _cmd_read(args: argparse.Namespace, brain_arg: str, _extra: list[str], _has_pt: bool) -> int:
    from bf import config, reader

    targets: list[str] = args.targets
    if len(targets) == 1:
        reader.validate_read_args(
            targets[0], fmt=args.format, max_bytes=args.max_bytes, outline=args.outline, full=args.full
        )
        res_r = reader.read_target(
            config.select(brain_arg),
            targets[0],
            fmt=args.format,
            max_bytes=args.max_bytes,
            warn_raw_trunc=args.format in {"raw", "text"},
            color=_use_color(args),
            outline=args.outline,
            full=args.full,
        )
        if isinstance(res_r, str):
            _write_text(res_r)
        else:
            _emit(res_r)
        return 0
    reader.validate_read_many_args(
        targets, fmt=args.format, max_bytes=args.max_bytes, outline=args.outline, full=args.full
    )
    batch_res = reader.read_targets(
        config.select(brain_arg),
        targets,
        max_bytes=None if args.format == "text" else args.max_bytes,
        outline=args.outline,
        full=args.full,
        include_markdown=args.format == "text",
    )
    if args.format == "text":
        _write_text(
            reader.format_read_targets_text(
                batch_res,
                max_bytes=args.max_bytes,
                warn_raw_trunc=True,
                color=_use_color(args),
            )
        )
    else:
        _emit(batch_res)
    return 0 if batch_res["ok"] else 1


def _cmd_query(args: argparse.Namespace, brain_arg: str, _extra: list[str], _has_pt: bool) -> int:
    from bf import config, query

    _nonempty_opts(
        ("--scope", args.scope),
        ("--type", args.rtype),
        ("--status", args.status),
        ("--tag", args.tag),
        ("--since", args.since),
        ("--links-to", args.links_to),
    )
    if any(not e.strip() for e in args.exclude):
        raise InputError("--exclude must be nonempty")
    lim = 20 if args.limit is None else args.limit
    q_kw: dict[str, Any] = {
        "kind": args.kind,
        "scope": args.scope or "",
        "rtype": args.rtype or "",
        "status": args.status or "",
        "tag": args.tag or "",
        "since": args.since or "",
        "links_to": args.links_to or "",
        "exclude": args.exclude,
        "limit": lim,
        "all_items": args.all_items,
    }
    query.validate_query_args(args.query, **q_kw)
    res = query.query(config.select(brain_arg), args.query, all_sources=args.all_sources, **q_kw)
    if args.format == "text":
        from bf import render_text

        _write_text(render_text.format_query_text(res, color=_use_color(args)))
    else:
        _emit_fmt(res, args.format, review=False)
        if args.format == "jsonl":
            if excl_n := int(res.get("excluded_count") or 0):
                sys.stderr.write(f"bf: hint: {excl_n} excluded source(s); pass --all-sources\n")
            if unbuilt := res.get("unbuilt_notes"):
                sys.stderr.write(f"bf: hint: unbuilt notes in {', '.join(unbuilt)}; run bf build\n")
            if res.get("index_stale"):
                sys.stderr.write("bf: hint: search index stale; run bf build\n")
    return 0


def _cmd_build(args: argparse.Namespace, brain_arg: str, _extra: list[str], _has_pt: bool) -> int:
    from bf import config, engine

    res = engine.build(config.select(brain_arg), dry_run=args.dry_run)
    _emit(res)
    if warn := res.get("index_warning"):
        sys.stderr.write(f"bf: warning: {warn}\n")
    return 0 if res["ok"] else 1


def _cmd_review(args: argparse.Namespace, brain_arg: str, _extra: list[str], _has_pt: bool) -> int:
    from bf import config, review

    lim_rev = _check_limit(args.limit, default=20, all_items=args.all_items)
    clean_refs = review.validate_review_refs(args.refs)
    res = review.review(config.select(brain_arg), limit=lim_rev, all_items=args.all_items, refs=clean_refs)
    if args.format == "text":
        from bf import render_text

        _write_text(render_text.format_review_text(res, color=_use_color(args)))
    else:
        _emit_fmt(res, args.format, review=True)
        if args.format == "jsonl":
            if unbuilt := res.get("unbuilt_notes"):
                sys.stderr.write(f"bf: hint: unbuilt notes in {', '.join(unbuilt)}; run bf build\n")
            if res.get("index_stale"):
                sys.stderr.write("bf: hint: search index stale; run bf build\n")
            if not res["ok"] and res.get("problems"):
                sys.stderr.write(f"bf: {redact_secrets(printable('; '.join(str(p) for p in res['problems'])))}\n")
    return 0 if res["ok"] else 1


HANDLERS: dict[str, Callable[[argparse.Namespace, str, list[str], bool], int]] = {
    "schema": _cmd_schema,
    "init": _cmd_init,
    "watch": _cmd_watch,
    "status": _cmd_status,
    "pause": _cmd_pause,
    "resume": _cmd_resume,
    "events": _cmd_events,
    "state": _cmd_state,
    "emit": _cmd_emit,
    "check": _cmd_check,
    "run": _cmd_run,
    "ingest": _cmd_ingest,
    "read": _cmd_read,
    "query": _cmd_query,
    "build": _cmd_build,
    "review": _cmd_review,
}
