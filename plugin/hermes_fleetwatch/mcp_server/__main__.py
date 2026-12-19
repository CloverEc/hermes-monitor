"""``python -m hermes_fleetwatch.mcp_server`` entry point."""

from __future__ import annotations

import sys

from hermes_fleetwatch.mcp_server import main

if __name__ == "__main__":
    sys.exit(main())
