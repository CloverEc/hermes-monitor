#!/usr/bin/env python3
"""Build ``fleetwatch.pyz`` — the single-file collector shipped to remote hosts.

DESIGN §3 specifies ``python -m zipapp src/hermes_fleetwatch -m shim:main``. That
one-liner cannot run against the package directory as it stands: ``__main__.py`` at the
package root is the ``hermes-fleetwatch`` console entry, and zipapp refuses to combine an
explicit ``-m`` entry point with an existing ``__main__.py``. This script stages a copy of
the package without ``__main__.py`` (and bytecode caches) and builds the archive from the
staging copy, so the shipped entry point is exactly ``shim:main``.

Usage::

    python scripts/build_pyz.py [OUTPUT]     # default: dist/fleetwatch.pyz
"""

from __future__ import annotations

import shutil
import sys
import tempfile
import zipapp
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SOURCE = REPO_ROOT / "src" / "hermes_fleetwatch"
DEFAULT_OUTPUT = REPO_ROOT / "dist" / "fleetwatch.pyz"
ENTRY_POINT = "shim:main"
EXCLUDED = ("__main__.py", "__pycache__", "*.pyc")


def build(output: Path = DEFAULT_OUTPUT) -> Path:
    """Build the zipapp at ``output`` and return that path."""
    if not SOURCE.is_dir():
        raise SystemExit(f"package source not found: {SOURCE}")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="fleetwatch-pyz-") as tmp:
        staging = Path(tmp) / "hermes_fleetwatch"
        shutil.copytree(SOURCE, staging, ignore=shutil.ignore_patterns(*EXCLUDED))
        zipapp.create_archive(staging, target=output, main=ENTRY_POINT, compressed=True)
    return output


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    output = Path(args[0]).resolve() if args else DEFAULT_OUTPUT
    built = build(output)
    print(f"built {built} ({built.stat().st_size} bytes, entry point {ENTRY_POINT})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
