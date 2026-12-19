"""hermes-fleetwatch — read-only, token-free multi-host monitor for Hermes Agent.

The importable core is stdlib-only by construction; CI enforces it
(``tests/test_import_guard.py``). Surfaces (native plugin, MCP server, zipapp shim) are
thin adapters over :mod:`hermes_fleetwatch.core`.
"""

from __future__ import annotations

__all__ = ["__version__"]

__version__ = "0.0.1"
