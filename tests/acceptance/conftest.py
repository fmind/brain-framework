"""Pytest fixtures for black-box acceptance specs."""

from __future__ import annotations

from pathlib import Path

import pytest
from tests.acceptance.harness import BfCli


@pytest.fixture
def bf_cli(tmp_path: Path) -> BfCli:
    """Black-box runner for invoking the installed `bf` CLI."""
    return BfCli(tmp_path)


@pytest.fixture
def fresh_brain(bf_cli: BfCli) -> Path:
    """Starter brain initialized strictly through `bf init`."""
    return bf_cli.init()
