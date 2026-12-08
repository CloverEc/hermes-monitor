"""Console entry point for ``hermes-fleetwatch-mcp`` (placeholder until M3).

M0 keeps the console script wired so packaging, entry points and CI are exercised early.
The stub deliberately returns exit code :data:`EXIT_NOT_IMPLEMENTED` (2) instead of 0: a
health check must not mistake "server not implemented yet" for a healthy server. M3
replaces this with the real stdio/StreamableHTTP server built on the ``mcp`` SDK.
"""

from __future__ import annotations

import json

from hermes_fleetwatch.core import envelope

__all__ = ["EXIT_NOT_IMPLEMENTED", "main_stub"]

EXIT_NOT_IMPLEMENTED = 2


def main_stub(argv: list[str] | None = None) -> int:
    """Print one envelope and return exit code 2 (documented "not implemented")."""
    payload = envelope(
        signal="mcp", state="unknown", reason="MCP server ships in M3", code="E_PARTIAL_NODE"
    )
    print(json.dumps(payload, sort_keys=True))
    return EXIT_NOT_IMPLEMENTED
