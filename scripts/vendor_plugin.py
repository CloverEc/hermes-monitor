#!/usr/bin/env python3
"""Vendor ``src/hermes_fleetwatch`` into / verify ``plugin/hermes_fleetwatch``.

The native Hermes plugin directory must be self-contained: Hermes installs the
``plugin/`` subdirectory as the plugin root and has no access to this repository's
``pyproject.toml`` or source tree. The vendored package is generated, never edited by
hand; ``--check`` is the parity gate used by tests and CI and fails on any drifted,
missing or extra file.

The top-level ``federation/`` package is intentionally NOT vendored: M5 federation is a
manual-start hub/node surface that depends on the optional ``cryptography`` extra, while
the native plugin must stay a stdlib-only package (the plugin entrypoint never imports
federation).  Excluding the whole directory here keeps the vendored tree at its pre-M5
file set and prevents the optional dependency from leaking into the plugin path.

Usage:
    python scripts/vendor_plugin.py            # regenerate plugin/hermes_fleetwatch
    python scripts/vendor_plugin.py --check    # compare only; exit 1 when drifted
"""

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SOURCE = REPO_ROOT / "src" / "hermes_fleetwatch"
DEST = REPO_ROOT / "plugin" / "hermes_fleetwatch"

IGNORED_NAMES = ("__pycache__", "*.pyc", "*.pyo", ".DS_Store")
#: Top-level source directories excluded from the stdlib-only plugin vendor copy.
EXCLUDED_TOP_LEVEL = frozenset({"federation"})


def _ignore(_directory: str, names: list[str]) -> set[str]:
    ignored: set[str] = set()
    for name in names:
        if name == "__pycache__" or name.endswith((".pyc", ".pyo")) or name == ".DS_Store":
            ignored.add(name)
        if name in EXCLUDED_TOP_LEVEL:
            ignored.add(name)
    return ignored


def _tree(root: Path) -> dict[str, Path]:
    """Relative POSIX path -> absolute path for every regular file under *root*."""
    files: dict[str, Path] = {}
    if not root.is_dir():
        return files
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root)
        if any(part == "__pycache__" for part in rel.parts):
            continue
        if rel.parts and rel.parts[0] in EXCLUDED_TOP_LEVEL:
            continue
        if path.suffix in {".pyc", ".pyo"} or path.name == ".DS_Store":
            continue
        files[rel.as_posix()] = path
    return files


def diff_trees(source: Path = SOURCE, dest: Path = DEST) -> list[str]:
    """Return human-readable drift lines; empty means byte-for-byte parity."""
    src = _tree(source)
    dst = _tree(dest)
    problems: list[str] = []
    for rel in sorted(set(src) - set(dst)):
        problems.append(f"missing in vendored copy: {rel}")
    for rel in sorted(set(dst) - set(src)):
        problems.append(f"extra in vendored copy: {rel}")
    for rel in sorted(set(src) & set(dst)):
        if src[rel].read_bytes() != dst[rel].read_bytes():
            problems.append(f"content differs: {rel}")
    return problems


def vendor(source: Path = SOURCE, dest: Path = DEST) -> int:
    """Replace *dest* with an exact copy of *source*; return file count."""
    if dest.exists():
        shutil.rmtree(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(source, dest, ignore=_ignore)
    return len(_tree(dest))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="compare only; exit 1 on drift")
    parser.add_argument("--source", type=Path, default=SOURCE, help="source package directory")
    parser.add_argument("--dest", type=Path, default=DEST, help="vendored package directory")
    args = parser.parse_args(argv)

    if not args.source.is_dir():
        print(f"error: source package not found: {args.source}", file=sys.stderr)
        return 2
    if args.check:
        problems = diff_trees(args.source, args.dest)
        if problems:
            print("plugin/hermes_fleetwatch is out of date; run scripts/vendor_plugin.py")
            for line in problems:
                print(f"  {line}")
            return 1
        print(f"plugin/hermes_fleetwatch matches {args.source} ({len(_tree(args.source))} files)")
        return 0
    count = vendor(args.source, args.dest)
    print(f"vendored {count} files into {args.dest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
