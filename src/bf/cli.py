"""Command-line interface and lazy-importing subcommand handlers for Brain Framework (`bf`)."""

from __future__ import annotations

import argparse
import os
import signal
import stat
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from bf import models, render_text
from bf.cli_parser import build_parser as _build_parser
from bf.cli_parser import split_run as _split_run
from bf.models import MAX_BATCH, Error, InputError, as_input, printable, redact_secrets, safe_error, terminal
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
            _check_piped_stdin("pipe JSON records or pass --input FILE")
            data = bytes(sys.stdin.buffer.read(MAX_BATCH + 1))
        else:
            path = expand(Path(spec))
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)
            with os.fdopen(fd, "rb") as fh:
                if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                    raise InputError("--input must be a regular file (use '-' for pipes/stdin)")
                data = bytes(fh.read(MAX_BATCH + 1))
    except InputError:
        raise
    except (OSError, ValueError) as err:
        detail = getattr(err, "strerror", None)
        raise Error(f"cannot read input file{f' ({detail})' if detail else ''}") from err
    if len(data) > MAX_BATCH:
        raise Error(f"input exceeds {MAX_BATCH} bytes; split the batch")
    return data


def _use_color(args: argparse.Namespace) -> bool:
    return render_text.stdout_color(no_color=bool(getattr(args, "no_color", False)))


def _write_text(text: str) -> None:
    sys.stdout.buffer.write(text.encode("utf-8"))
    sys.stdout.flush()


def _emit(payload: object) -> None:
    sys.stdout.buffer.write(terminal(payload))
    sys.stdout.flush()


def _emit_result(
    res: dict[str, Any],
    fmt: str,
    args: argparse.Namespace,
    text_fn: Callable[..., str] | None = None,
    *,
    review: bool = False,
) -> None:
    if fmt == "text" and text_fn is not None:
        _write_text(text_fn(res, color=_use_color(args)))
        return
    if fmt == "jsonl":
        rows = (res["due_tasks"] if "due_tasks" in res else res["stale"]) if review else res["items"]
        for row in rows:
            sys.stdout.buffer.write(terminal(row))
        sys.stdout.flush()
        trunc = bool(res.get("due_truncated") if (review and "due_tasks" in res) else res.get("truncated"))
        if trunc:
            sys.stderr.write(f"bf: warning: truncated to {len(rows)} items; pass -n/--limit or --all for more\n")
        if excl_n := int(res.get("excluded_count") or 0):
            sys.stderr.write(f"bf: hint: {excl_n} excluded source(s); pass --all-sources\n")
        if unbuilt := res.get("unbuilt_notes"):
            sys.stderr.write(f"bf: hint: unbuilt notes in {', '.join(unbuilt)}; run bf build\n")
        if res.get("index_stale"):
            sys.stderr.write("bf: hint: search index stale; run bf build\n")
        if review and not res.get("ok", True) and res.get("problems"):
            sys.stderr.write(f"bf: {redact_secrets(printable('; '.join(str(p) for p in res['problems'])))}\n")
        return
    _emit(res)
    if warn := res.get("index_warning"):
        sys.stderr.write(f"bf: warning: {warn}\n")


def _parse_emit_data(raw: bytes | str, max_bytes: int, *, dedupe: bool, empty_msg: str) -> dict[str, Any]:
    size = len(raw) if isinstance(raw, bytes) else len(raw.encode("utf-8"))
    if size > max_bytes:
        raise Error(f"--data exceeds {max_bytes} bytes")
    if not raw.strip():
        raise InputError(empty_msg)
    parsed = as_input(models.decode, raw, "--data")
    if not isinstance(parsed, dict):
        raise InputError("--data must be a JSON object")
    if dedupe and (not isinstance(parsed.get("id"), str) or not str(parsed["id"]).strip()):
        raise InputError("--dedupe requires a non-empty string 'id' in --data")
    return parsed


def _nonempty_opts(*pairs: tuple[str, str | Sequence[str] | None]) -> None:
    for flag, val in pairs:
        vals = (val,) if isinstance(val, str) else (val or ())
        if any(not v.strip() for v in vals):
            raise InputError(f"{flag} must be nonempty")


def _check_loop_xor(loop_names: Sequence[str], all_loops: bool) -> None:
    if bool(loop_names) == bool(all_loops):
        raise InputError("specify loop names/patterns or --all (mutually exclusive)")


def _cmd_schema(args: argparse.Namespace, _brain_arg: str) -> int:
    from bf import schemas

    _emit(schemas.get_schema(args.name) if args.name is not None else schemas.export_schemas())
    return 0


def _cmd_init(args: argparse.Namespace, _brain_arg: str) -> int:
    from bf import engine

    _nonempty_opts(("path", args.path), ("--name", args.name))
    _emit(engine.init_brain(Path(args.path), name=args.name or "", description=args.description))
    return 0


def _cmd_watch(args: argparse.Namespace, brain_arg: str) -> int:
    from bf import config, watch

    return int(
        watch.serve(config.select(brain_arg), fmt=args.format, color=_use_color(args), theme=args.theme).get(
            "exit_code", 0
        )
    )


def _cmd_status(args: argparse.Namespace, brain_arg: str) -> int:
    from bf import config, status

    view_arg = getattr(args, "active_view", "")
    group_arg = str(args.group or "")
    if group_arg and (args.watch is not None or view_arg or not args.loops):
        raise InputError("--group requires --loops and cannot be combined with --watch or --view")
    if args.watch is not None:
        if view_arg:
            raise InputError("--watch is not permitted under --view / BF_VIEW")
        if args.format == "json":
            raise InputError("--watch cannot be combined with --format json")
        if args.check:
            raise InputError("--watch cannot be combined with --check")
        status.validate_watch_interval(args.watch)
        return status.watch_status(config.select(brain_arg), interval=args.watch, color=_use_color(args))
    res = status.status_summary(config.select(brain_arg), include_loops=args.loops, group=group_arg, view=view_arg)
    if (args.format or "json") == "text":
        _write_text(status.render.format_status_text(res, color=_use_color(args), verbose=bool(args.verbose)))
    else:
        _emit_result(res, args.format or "json", args, status.render.format_status_text)
    return (0 if res.get("ok", True) else 1) if args.check else 0


def _cmd_pause(args: argparse.Namespace, brain_arg: str) -> int:
    from bf import config, state

    _check_loop_xor(args.loops, args.all_loops)
    dur_s = (
        as_input(models.parse_duration, args.pause_for, "--for", maximum=31_557_600)
        if args.pause_for is not None
        else None
    )
    _emit(
        state.pause_loops(
            config.select(brain_arg), args.loops, all_loops=args.all_loops, duration_s=dur_s, dry_run=args.dry_run
        )
    )
    return 0


def _cmd_resume(args: argparse.Namespace, brain_arg: str) -> int:
    from bf import config, state

    _check_loop_xor(args.loops, args.all_loops)
    _emit(state.resume_loops(config.select(brain_arg), args.loops, all_loops=args.all_loops, dry_run=args.dry_run))
    return 0


def _cmd_events(args: argparse.Namespace, brain_arg: str) -> int:
    from bf import config, events

    _nonempty_opts(("--kind", args.kind), ("--source", args.source))
    excl_kinds = tuple(args.exclude_kinds or ())
    if not args.kind and not args.all_kinds and not excl_kinds:
        excl_kinds = ("notes.built",)
    kw: dict[str, Any] = {
        "since": args.since,
        "kind": args.kind or "",
        "source": args.source or "",
        "exclude_kinds": excl_kinds,
        "limit": 20 if args.limit is None else args.limit,
        "all_items": args.all_items,
    }
    events.validate_list_events_args(**kw)
    store = config.select(brain_arg)
    res = events.list_events(store, config.load(store).name, **kw)
    _emit_result(res, args.format, args, render_text.format_events_text)
    return 0


def _cmd_logs(args: argparse.Namespace, brain_arg: str) -> int:
    from bf import config, logs

    _nonempty_opts(("loop", args.loop), ("--run", args.run_id))
    kw: dict[str, Any] = {
        "run_id": args.run_id or "",
        "since": args.since or "",
        "limit": 20 if args.limit is None else args.limit,
        "all_items": args.all_items,
    }
    logs.validate_logs_args(args.loop or "", **kw)
    res = logs.read_logs(config.select(brain_arg), args.loop or "", errors_only=args.errors_only, **kw)
    _emit_result(res, args.format, args, render_text.format_logs_text)
    return 0


def _cmd_state_kv(args: argparse.Namespace, brain_arg: str) -> int:
    from bf import config, state

    store = config.select(brain_arg)
    if args.kv_action == "get":
        if args.format == "raw" and not args.key:
            raise InputError("--format raw requires a KEY")
        res = state.kv_get(store, loop=args.loop, key=args.key)
        if args.format == "raw":
            if res["exists"]:
                val = res["value"]
                if isinstance(val, str):
                    _write_text(f"{val}\n")
                else:
                    _emit(val)
            return 0
        _emit_result(res, args.format, args, render_text.format_state_kv_text)
        return 0
    if args.kv_action == "del":
        _emit(state.kv_delete(store, args.key, loop=args.loop, dry_run=args.dry_run))
        return 0
    raw_val = args.value
    if raw_val == "-":
        _check_piped_stdin("pipe value bytes or pass VALUE directly")
        raw_bytes = sys.stdin.buffer.read((1 << 20) + 1)
        if len(raw_bytes) > (1 << 20):
            raise Error("KV value exceeds 1048576 bytes")
        raw_val = raw_bytes.decode("utf-8").rstrip("\r\n")
    parsed_val = as_input(models.decode, raw_val, "VALUE") if args.as_json else raw_val
    _emit(state.kv_set(store, args.key, parsed_val, loop=args.loop, ttl=args.ttl or "", dry_run=args.dry_run))
    return 0


def _cmd_state(args: argparse.Namespace, brain_arg: str) -> int:
    from bf import config, state

    if args.state_action == "show":
        if not models.NAME_RE.fullmatch(args.loop):
            raise InputError("loop name must use lowercase letters, digits, and hyphens")
        store = config.select(brain_arg)
        _emit_result(state.show_loop_state(store, args.loop), args.format, args, render_text.format_state_show_text)
        return 0
    if args.state_action == "kv":
        return _cmd_state_kv(args, brain_arg)
    if args.state_action == "prune":
        _emit(state.prune_state(config.select(brain_arg), dry_run=args.dry_run))
        return 0
    _check_loop_xor(args.loops, args.all_loops)
    _emit(
        state.reset_loops(
            config.select(brain_arg),
            args.loops,
            all_loops=args.all_loops,
            errors_only=args.errors_only,
            dry_run=args.dry_run,
        )
    )
    return 0


def _cmd_emit(args: argparse.Namespace, brain_arg: str) -> int:
    from bf import config, events, timers

    if not models.EVENT_KIND_RE.fullmatch(args.kind):
        raise InputError("event kind must match ^[a-z][a-z0-9._-]{0,127}$")
    if not models.NAME_RE.fullmatch(args.source):
        raise InputError("event source must use lowercase letters, digits, and hyphens")
    scheduled = bool(args.at or args.in_dur)
    if args.timer_id and not scheduled:
        raise InputError("--id requires --at or --in")
    raw_data: dict[str, Any] = {}
    if args.data is not None and args.data != "-":
        raw_data = _parse_emit_data(
            args.data, events.MAX_EVENT_LINE, dedupe=args.dedupe, empty_msg="--data must be a JSON object or '-'"
        )
    elif args.data is None and args.dedupe:
        raise InputError("--dedupe requires a non-empty string 'id' in --data")
    store = config.select(brain_arg)
    cfg = config.load(store)
    if args.data == "-":
        _check_piped_stdin("pipe JSON object or pass --data JSON")
        raw_in = sys.stdin.buffer.read(events.MAX_EVENT_LINE + 1)
        raw_data = _parse_emit_data(
            raw_in, events.MAX_EVENT_LINE, dedupe=args.dedupe, empty_msg="--data - received empty stdin"
        )
    if scheduled:
        fire_at = timers.resolve_fire_at(at=args.at or "", in_dur=args.in_dur or "")
        tm = timers.schedule_timer(
            store,
            args.kind,
            args.source,
            raw_data,
            fire_at=fire_at,
            timer_id=args.timer_id or "",
            dedupe=args.dedupe,
            dry_run=args.dry_run,
        )
        _emit({"ok": True, "brain": cfg.name, "timer": tm, "scheduled": True, "dry_run": args.dry_run})
        return 0
    ev, deduped = events.append_event(store, args.kind, args.source, raw_data, dedupe=args.dedupe, dry_run=args.dry_run)
    _emit({"ok": True, "brain": cfg.name, "event": ev, "deduped": deduped, "dry_run": args.dry_run})
    return 0


def _cmd_timers(args: argparse.Namespace, brain_arg: str) -> int:
    from bf import config, timers

    store = config.select(brain_arg)
    cfg = config.load(store)
    if args.timers_action == "cancel":
        _emit(timers.cancel_timer(store, cfg.name, args.timer_id, dry_run=args.dry_run))
        return 0
    res = timers.list_timers(
        store,
        cfg.name,
        kind=args.kind or "",
        source=args.source or "",
        limit=20 if args.limit is None else args.limit,
        all_items=args.all_items,
    )
    _emit_result(res, args.format, args, render_text.format_timers_text)
    return 0


def _cmd_intent(args: argparse.Namespace, brain_arg: str) -> int:
    from bf import config, events, intents

    store = config.select(brain_arg)
    cfg = config.load(store)
    act = args.intent_action
    if act == "propose":
        raw_data: dict[str, Any] = {}
        if args.data is not None and args.data != "-":
            raw_data = _parse_emit_data(
                args.data, events.MAX_EVENT_LINE, dedupe=False, empty_msg="--data must be a JSON object or '-'"
            )
        elif args.data == "-":
            _check_piped_stdin("pipe JSON object or pass --data JSON")
            raw_in = sys.stdin.buffer.read(events.MAX_EVENT_LINE + 1)
            raw_data = _parse_emit_data(
                raw_in, events.MAX_EVENT_LINE, dedupe=False, empty_msg="--data - received empty stdin"
            )
        _emit(
            intents.propose_intent(
                store,
                args.kind,
                args.title,
                source=args.source or "bf",
                data=raw_data,
                expires=args.expires,
                at=args.at or "",
                in_dur=args.in_dur or "",
                dedupe_key=args.dedupe_key or "",
                view=getattr(args, "active_view", ""),
                dry_run=args.dry_run,
            )
        )
        return 0
    if act == "list":
        res = intents.list_intents(
            store,
            cfg.name,
            status=args.status,
            kind=args.kind or "",
            limit=20 if args.limit is None else args.limit,
            all_items=args.all_items,
        )
        _emit_result(res, args.format, args, render_text.format_intents_text)
        return 0
    if act == "show":
        _emit_result(
            intents.show_intent(store, cfg.name, args.intent_id), args.format, args, render_text.format_intent_show_text
        )
        return 0
    if act == "approve":
        _emit(
            intents.approve_intent(
                store,
                cfg.name,
                args.intent_id,
                sha256_prefix=args.sha256_prefix or "",
                reason=args.reason or "",
                at=args.at or "",
                in_dur=args.in_dur or "",
                dry_run=args.dry_run,
            )
        )
        return 0
    if act == "reject":
        _emit(intents.reject_intent(store, cfg.name, args.intent_id, reason=args.reason or "", dry_run=args.dry_run))
        return 0
    _emit(intents.prune_intents(store, cfg.name, older_than=args.older_than, dry_run=args.dry_run))
    return 0


def _cmd_check(args: argparse.Namespace, brain_arg: str) -> int:
    from bf import config, verify

    kw: dict[str, Any] = {
        "only": args.only or "",
        "limit": 50 if args.limit is None else args.limit,
        "all_problems": args.all_problems,
        "max_section_lines": args.max_section_lines,
        "max_section_bytes": args.max_section_bytes,
    }
    verify.validate_check_args(**kw)
    res = verify.validate(config.select(brain_arg), strict=args.strict, check_citations=args.citations, **kw)
    _emit_result(res, args.format, args, render_text.format_check_text)
    return 0 if res["ok"] else 1


def _cmd_run(args: argparse.Namespace, brain_arg: str, extra: list[str], has_passthrough: bool) -> int:
    from bf import config, loops

    group_arg = str(args.group or "")
    loops.validate_run_selectors(
        args.loops, group=group_arg, due_only=args.due, all_loops=args.all_loops, failed_only=args.failed_only
    )
    if (extra or has_passthrough) and (args.due or args.all_loops or args.failed_only or group_arg):
        raise InputError("passthrough -- arguments require a single loop")
    store = config.select(brain_arg)
    stop_ev, term_ev = _SigFlag(), _SigFlag()

    def _on_term(*_a: object) -> None:
        term_ev.set()
        stop_ev.set()

    with models.signal_guard(signal.SIGTERM, _on_term):
        res = loops.run_loops(
            store,
            args.loops,
            group=group_arg,
            due_only=args.due,
            all_loops=args.all_loops,
            failed_only=args.failed_only,
            extra_args=extra,
            has_passthrough=has_passthrough,
            dry_run=args.dry_run,
            stop_event=stop_ev,
            term_event=term_ev,
        )
    _emit(res)
    return 143 if term_ev.is_set() else (0 if res["ok"] else 1)


def _cmd_ingest(args: argparse.Namespace, brain_arg: str) -> int:
    from bf import config, records

    _nonempty_opts(("--input", args.input), ("--schema", args.schema))
    records.validate_ingest_args(
        args.source, mode=args.mode, schema_name=args.schema or "", allow_removal=args.allow_removal
    )
    res = records.ingest(
        config.select(brain_arg),
        args.source,
        _read_in(args.input),
        mode=args.mode,
        schema_name=args.schema or "",
        allow_removal=args.allow_removal,
        dry_run=args.dry_run,
    )
    _emit_result(res, "json", args)
    return 0


def _cmd_read(args: argparse.Namespace, brain_arg: str) -> int:
    from bf import config, reader

    targets: list[str] = [str(target) for target in args.targets]
    eff_fmt = args.format
    view_arg = getattr(args, "active_view", "")
    if args.budget is not None and args.max_bytes is not None:
        raise InputError("--budget and --max-bytes are mutually exclusive")
    if args.budget is not None and args.budget < 256:
        raise InputError("--budget must be at least 256 bytes")
    if args.budget is not None and eff_fmt != "text":
        raise InputError("--budget requires --format text")
    eff_max_bytes = args.max_bytes if len(targets) > 1 or args.budget is None else args.budget
    opts: dict[str, Any] = {
        "max_bytes": eff_max_bytes,
        "meta": args.meta,
        "outline": args.outline,
        "shallow": args.shallow,
        "full": args.full,
        "no_urls": args.no_urls,
        "link_ids": args.link_ids,
        "links": args.links,
        "match": args.match,
        "context": args.context,
    }
    reader.validate_read_many_args(targets, fmt=eff_fmt, **opts)
    store = config.select(brain_arg)
    if len(targets) == 1:
        res_r = reader.read_target(
            store,
            targets[0],
            fmt=eff_fmt,
            warn_raw_trunc=eff_fmt in {"raw", "text"},
            color=_use_color(args),
            view=view_arg,
            **opts,
        )
        if isinstance(res_r, str):
            _write_text(res_r)
        else:
            _emit(res_r)
        return 0
    if eff_fmt == "text":
        ok_b, rendered = reader.read_targets_text(
            store,
            targets,
            max_bytes=args.max_bytes,
            budget=args.budget,
            warn_raw_trunc=True,
            color=_use_color(args),
            meta=args.meta,
            outline=args.outline,
            shallow=args.shallow,
            no_urls=args.no_urls,
            link_ids=args.link_ids,
            links=args.links,
            match=args.match,
            context=args.context,
            view=view_arg,
        )
        _write_text(rendered)
        return 0 if ok_b else 1
    batch_res = reader.read_targets(store, targets, view=view_arg, **opts)
    _emit(batch_res)
    return 0 if batch_res["ok"] else 1


def _cmd_query(args: argparse.Namespace, brain_arg: str) -> int:
    from bf import config, query

    _nonempty_opts(
        ("--type", args.rtype),
        ("--status", args.status),
        ("--tag", args.tag),
        ("--since", args.since),
        ("--until", args.until),
        ("--links-to", args.links_to),
        ("--scope", args.scopes),
        ("--exclude", args.exclude),
    )
    q_kw: dict[str, Any] = {
        "kind": args.kind,
        "scope": args.scopes,
        "rtype": args.rtype or "",
        "status": args.status or "",
        "tag": args.tag or "",
        "since": args.since or "",
        "until": args.until or "",
        "links_to": args.links_to or "",
        "exclude": args.exclude,
        "limit": 20 if args.limit is None else args.limit,
        "all_items": args.all_items,
    }
    query.validate_query_args(args.query, **q_kw)
    res = query.query(
        config.select(brain_arg),
        args.query,
        all_sources=args.all_sources,
        all_statuses=args.all_statuses,
        view=getattr(args, "active_view", ""),
        **q_kw,
    )
    _emit_result(res, args.format, args, render_text.format_query_text)
    return 0


def _cmd_build(args: argparse.Namespace, brain_arg: str) -> int:
    from bf import config, engine

    res = engine.build(config.select(brain_arg), dry_run=args.dry_run)
    _emit_result(res, "json", args)
    return 0 if res["ok"] else 1


def _cmd_view(args: argparse.Namespace, brain_arg: str) -> int:
    from bf import config, views

    res = views.export_view(
        config.select(brain_arg),
        args.view_name,
        args.dest,
        force=args.force,
        dry_run=args.dry_run,
    )
    _emit_result(res, args.format, args, render_text.format_view_export_text)
    return 0


def _cmd_review(args: argparse.Namespace, brain_arg: str) -> int:
    from bf import config, review

    lim_rev = models.check_limit(args.limit, default=20, all_items=args.all_items)
    clean_refs = review.validate_review_refs(args.refs)
    res = review.review(
        config.select(brain_arg),
        limit=lim_rev,
        all_items=args.all_items,
        refs=clean_refs,
        due=args.due,
        view=getattr(args, "active_view", ""),
    )
    _emit_result(res, args.format, args, render_text.format_review_text, review=True)
    return 0 if res["ok"] else 1


HANDLERS: dict[str, Callable[[argparse.Namespace, str], int]] = {
    "schema": _cmd_schema,
    "init": _cmd_init,
    "watch": _cmd_watch,
    "status": _cmd_status,
    "pause": _cmd_pause,
    "resume": _cmd_resume,
    "events": _cmd_events,
    "logs": _cmd_logs,
    "state": _cmd_state,
    "emit": _cmd_emit,
    "timers": _cmd_timers,
    "intent": _cmd_intent,
    "check": _cmd_check,
    "ingest": _cmd_ingest,
    "read": _cmd_read,
    "query": _cmd_query,
    "build": _cmd_build,
    "review": _cmd_review,
    "view": _cmd_view,
}


def _resolve_brain_arg(args: argparse.Namespace) -> str:
    root_vals = getattr(args, "root_brain", None) or []
    if args.command in {"init", "schema"} and root_vals:
        raise InputError(f"bf {args.command} does not accept --brain")
    vals = [
        *root_vals,
        *(getattr(args, "state_brain", None) or ()),
        *(getattr(args, "kv_brain", None) or ()),
        *(getattr(args, "view_brain", None) or ()),
        *(getattr(args, "timers_brain", None) or ()),
        *(getattr(args, "intent_brain", None) or ()),
        *(getattr(args, "brain", None) or ()),
    ]
    _nonempty_opts(("--brain", vals))
    if len({expand(Path(v)).resolve() for v in vals}) > 1:
        raise InputError("conflicting --brain values")
    return str(vals[0]) if vals else ""


_VIEW_COMMANDS = frozenset(("query", "read", "review", "status"))


def _resolve_view_arg(args: argparse.Namespace) -> str:
    from bf import config

    vals = [*(getattr(args, "root_view", None) or ()), *(getattr(args, "view", None) or ())]
    _nonempty_opts(("--view", vals))
    cleaned = [v.strip() for v in vals]
    if len(set(cleaned)) > 1:
        raise InputError("conflicting --view values")
    active = config.active_view_name(cleaned[0] if cleaned else "")
    intent_propose = args.command == "intent" and getattr(args, "intent_action", "") == "propose"
    if active and args.command not in _VIEW_COMMANDS and not intent_propose:
        raise InputError(f"bf {args.command} is not permitted when a read-only view is active (--view / BF_VIEW)")
    return active


def run(argv: Sequence[str] | None = None) -> int:
    """Execute one CLI invocation and return its POSIX exit code (`0`, `1`, `2`, `130`, `143`)."""
    try:
        head, extra, has_passthrough = _split_run(list(sys.argv[1:] if argv is None else argv))
        args = _build_parser().parse_args(head)
        brain_arg = _resolve_brain_arg(args)
        args.active_view = _resolve_view_arg(args)
        if args.command == "run":
            return _cmd_run(args, brain_arg, extra, has_passthrough)
        return HANDLERS[args.command](args, brain_arg)
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:
        models.silence_broken_pipe()
        return 0
    except InputError as err:
        sys.stderr.write(f"bf: invalid input: {redact_secrets(printable(str(err)))}\n")
        return 2
    except (Error, OSError, UnicodeError) as err:
        sys.stderr.write(f"bf: {safe_error(err)}\n")
        return 1


def main() -> None:
    raise SystemExit(run())
