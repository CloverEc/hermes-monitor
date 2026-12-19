"""FM-4.1: the vendored plugin package is generated and must never drift from source."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "vendor_plugin.py"
SOURCE = ROOT / "src" / "hermes_fleetwatch"
DEST = ROOT / "plugin" / "hermes_fleetwatch"


def test_vendor_check_passes_on_generated_copy() -> None:
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--check"], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "matches" in result.stdout


def test_plugin_dir_has_no_pyproject_or_hand_written_package_copy() -> None:
    assert not (ROOT / "plugin" / "pyproject.toml").exists()
    # Only the manifest, entrypoint and generated package live in plugin/.
    entries = {p.name for p in (ROOT / "plugin").iterdir() if p.name != "__pycache__"}
    assert entries == {"__init__.py", "plugin.yaml", "hermes_fleetwatch"}


def test_vendor_check_fails_on_content_drift(tmp_path: Path) -> None:
    dest = tmp_path / "hermes_fleetwatch"
    shutil.copytree(DEST, dest, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    target = dest / "core" / "config.py"
    target.write_text(target.read_text(encoding="utf-8") + "\n# hand edit\n", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--check", "--source", str(SOURCE), "--dest", str(dest)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert "content differs: core/config.py" in result.stdout


def test_vendor_check_fails_on_missing_and_extra_files(tmp_path: Path) -> None:
    dest = tmp_path / "hermes_fleetwatch"
    shutil.copytree(DEST, dest, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    (dest / "core" / "config.py").unlink()
    (dest / "stray.py").write_text("x = 1\n", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--check", "--source", str(SOURCE), "--dest", str(dest)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert "missing in vendored copy: core/config.py" in result.stdout
    assert "extra in vendored copy: stray.py" in result.stdout


def test_vendor_regenerate_is_idempotent(tmp_path: Path) -> None:
    source = tmp_path / "source"
    dest = tmp_path / "dest"
    source.mkdir()
    (source / "a.py").write_text("A = 1\n", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--source", str(source), "--dest", str(dest)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0
    assert (dest / "a.py").read_text(encoding="utf-8") == "A = 1\n"
    (dest / "junk.txt").write_text("junk\n", encoding="utf-8")
    subprocess.run(
        [sys.executable, str(SCRIPT), "--source", str(source), "--dest", str(dest)],
        check=True,
        capture_output=True,
    )
    assert not (dest / "junk.txt").exists()
