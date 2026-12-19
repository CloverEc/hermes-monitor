"""MCP server surface for hermes-fleetwatch (DESIGN §6.2) — requires the ``mcp`` extra.

Importing this package must work in a base install: ``hermes_fleetwatch.core``, the CLI and
the plugin adapter stay stdlib-only, and only actually *serving* needs ``pip install
hermes-fleetwatch[mcp]``. The SDK is imported inside :func:`main`, so
``import hermes_fleetwatch.mcp_server`` never drags a third-party dependency into a base
environment (CI asserts both directions: base env imports cleanly, ``--extra mcp`` serves).

``python -m hermes_fleetwatch.mcp_server`` runs :func:`main` through ``__main__.py``.
"""

from __future__ import annotations

import sys
from collections.abc import Sequence

__all__ = ["main"]

#: Exit code for "the optional dependency set is not installed".
EXIT_MISSING_EXTRA = 4

_INSTALL_HINT = (
    "the hermes-fleetwatch MCP server needs the optional dependency set: "
    "install it with `pip install 'hermes-fleetwatch[mcp]'` or run with `uv run --extra mcp`"
)


def main(argv: Sequence[str] | None = None) -> int:
    """Run the MCP server; returns a process exit code."""
    try:
        from hermes_fleetwatch.mcp_server.server import main as _main
    except ImportError as exc:  # pragma: no cover - exercised via a sabotaged sys.modules
        print(f"hermes-fleetwatch-mcp: {_INSTALL_HINT}: {exc}", file=sys.stderr)
        return EXIT_MISSING_EXTRA
    return _main(argv)
