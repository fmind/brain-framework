"""Brain Framework: YAML-frontmatter Markdown notes, JSONL memories, JSON Schema contracts, and offline retrieval."""

import os


def __getattr__(name: str) -> str:
    if name == "__version__":
        from importlib.metadata import PackageNotFoundError, version

        try:
            resolved = version("brain-framework")
        except PackageNotFoundError:  # pragma: no cover - uninstalled source checkout
            resolved = "0.0.0+unknown"
        globals()["__version__"] = resolved
        return resolved
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def main() -> None:
    """Run the console interface."""
    if os.name != "posix":
        raise SystemExit("bf: Brain Framework requires Linux or macOS")
    from bf.cli import main as run

    run()
