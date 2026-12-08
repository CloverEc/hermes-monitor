"""Import guard (DESIGN §7 invariant 1, §9.2): core must be stdlib-only.

The engine under ``src/hermes_fleetwatch/core/`` is shipped to remote hosts as a zipapp
with nothing but ``python3`` available, and it must never reach into Hermes internals
(allowlisted-import rules differ per surface). Both constraints are asserted here over
the AST, not over installed packages.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
CORE_DIR = REPO_ROOT / "src" / "hermes_fleetwatch" / "core"

#: Roots that must never appear, even if someone vendors them into stdlib names.
BANNED_ROOTS = frozenset({"hermes", "hermes_cli", "hermes_agent", "agent"})

STDLIB = frozenset(sys.stdlib_module_names)
INTERNAL_ROOT = "hermes_fleetwatch"


def imported_names(source: str, filename: str = "<string>") -> list[str]:
    """Return every absolute import target in ``source`` (relative imports are internal)."""
    tree = ast.parse(source, filename=filename)
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names.append(node.module)
    return names


def core_files() -> list[Path]:
    return sorted(CORE_DIR.rglob("*.py"))


def test_core_package_exists() -> None:
    files = core_files()
    assert files, f"no modules found under {CORE_DIR}"
    assert any(path.name == "__init__.py" for path in files)


def test_guard_detects_bad_imports() -> None:
    # Self-check: the detector must actually flag third-party and hermes imports.
    assert imported_names("import hermes_cli.kanban\n") == ["hermes_cli.kanban"]
    assert imported_names("from psutil import Process\n") == ["psutil"]
    assert imported_names("from . import rules\n") == []


def test_core_imports_are_stdlib_or_internal() -> None:
    offenders: list[str] = []
    for path in core_files():
        source = path.read_text(encoding="utf-8")
        for name in imported_names(source, str(path)):
            root = name.split(".")[0]
            if root in BANNED_ROOTS:
                offenders.append(f"{path.relative_to(REPO_ROOT)}: banned import {name!r}")
            elif root in STDLIB or root == INTERNAL_ROOT:
                continue
            else:
                offenders.append(f"{path.relative_to(REPO_ROOT)}: third-party import {name!r}")
    assert not offenders, "core must be stdlib-only:\n" + "\n".join(offenders)
