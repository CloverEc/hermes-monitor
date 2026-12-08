"""``hermes-fleetwatch`` console entry point.

M0 placeholder: prints one envelope and exits 0. The real snapshot CLI (``--json``,
``--home``, ``--local``) arrives in M1.
"""

from __future__ import annotations

import json
import sys

from hermes_fleetwatch.core import envelope

__all__ = ["main"]


def main(argv: list[str] | None = None) -> int:
    """Print a single envelope; always exits 0 in M0."""
    payload = envelope(signal="cli", state="unknown", reason="snapshot CLI arrives in M1")
    print(json.dumps(payload, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
