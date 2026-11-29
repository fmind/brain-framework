"""Command-line interface for Brain Framework (`bf`)."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from bf import models
from bf.cli_commands import HANDLERS
from bf.cli_parser import build_parser as _build_parser
from bf.cli_parser import split_run as _split_run
from bf.models import Error, InputError, failure, printable, redact_secrets
from bf.storage import expand


def _resolve_brain_arg(args: argparse.Namespace) -> str:
    cmd = args.command
    root_vals = getattr(args, "root_brain", None) or []
    state_vals = getattr(args, "state_brain", None) or []
    sub_vals = getattr(args, "brain", None) or []
    if cmd in {"init", "schema"} and root_vals:
        raise InputError(f"bf {cmd} does not accept --brain")
    vals = [*root_vals, *state_vals, *sub_vals]
    if any(not v.strip() for v in vals):
        raise InputError("--brain must be nonempty")
    normed = {expand(Path(v)).resolve() for v in vals}
    if len(normed) > 1:
        raise InputError("conflicting --brain values")
    return vals[0] if vals else ""


def run(argv: Sequence[str] | None = None) -> int:
    """Execute one CLI invocation and return its POSIX exit code (`0`, `1`, `2`, `130`, `143`)."""
    try:
        head, extra, has_passthrough = _split_run(list(sys.argv[1:] if argv is None else argv))
        args = _build_parser().parse_args(head)
        return HANDLERS[args.command](args, _resolve_brain_arg(args), extra, has_passthrough)
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:
        models.silence_broken_pipe()
        return 0
    except InputError as err:
        sys.stderr.write(f"bf: invalid input: {redact_secrets(printable(str(err)))}\n")
        return 2
    except (Error, OSError, UnicodeError) as err:
        sys.stderr.write(f"bf: {redact_secrets(printable(failure(err)))}\n")
        return 1


def main() -> None:
    raise SystemExit(run())
