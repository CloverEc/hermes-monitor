"""Zipapp entry point for the remote collector shim (DESIGN §3) — real collector in M4.

Build with::

    python -m zipapp src/hermes_fleetwatch -m shim:main -o fleetwatch.pyz

A zipapp puts the *contents* of the package at the archive root, so this module is loaded
as a top-level module named ``shim`` with no package parent: absolute
``hermes_fleetwatch.*`` imports are unavailable and relative imports have no parent
package. The envelope is therefore built locally and kept key-for-key identical to
:func:`hermes_fleetwatch.core.envelope` — ``tests/test_smoke.py`` asserts that parity so
the two copies cannot drift.
"""

from __future__ import annotations

import json
import sys
import time
from collections.abc import Sequence
from typing import Any

__all__ = ["main"]

SCHEMA_VERSION = 1


def _envelope(signal: str, state: str, reason: str, code: str | None) -> dict[str, Any]:
    """Minimal DESIGN §3.2 envelope (see module docstring for why this is not imported).

    ``code`` is mandatory for every non-``ok``/``empty`` state (DESIGN §3.3).
    """
    return {
        "signal": signal,
        "value": None,
        "source": "",
        "read_at": int(time.time()),
        "staleness_s": 0,
        "schema_version": SCHEMA_VERSION,
        "state": state,
        "reason": reason,
        "code": code,
    }


def main(argv: Sequence[str] | None = None) -> int:
    """Print the shim placeholder envelope; exits 0 so probe ladders can be rehearsed."""
    payload = _envelope(
        "shim", "unknown", "collector shim arrives in M4", "E_PARTIAL_NODE"
    )
    print(json.dumps(payload, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
