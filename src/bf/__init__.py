"""Brain Framework: YAML-frontmatter Markdown notes, JSONL memories, JSON Schema contracts, and offline retrieval."""

import os
from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("brain-framework")
except PackageNotFoundError:  # pragma: no cover - uninstalled source checkout
    __version__ = "0.0.0+unknown"


def main() -> None:
    """Run the console interface."""
    if os.name != "posix":
        raise SystemExit("bf: Brain Framework requires Linux or macOS")
    from bf.cli import main as run

    run()
