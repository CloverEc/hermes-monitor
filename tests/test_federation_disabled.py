"""Core-job proofs that federation is cleanly disabled without cryptography.

These tests belong to the base install (no ``federation`` extra). They simulate the
missing optional dependency with an import blocker, so the assertions hold both in CI's
core job and on a developer machine where ``cryptography`` happens to be installed.
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_ROOT = ROOT / "plugin"
VENDORED_ROOT = PLUGIN_ROOT / "hermes_fleetwatch"

_BLOCK_CRYPTO = """
class _BlockCrypto:
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "cryptography" or fullname.startswith("cryptography."):
            raise ModuleNotFoundError(
                "No module named 'cryptography' (simulated missing federation extra)",
                name=fullname,
            )
        return None

sys.meta_path.insert(0, _BlockCrypto())
"""


def _run(
    script: str,
    tmp_path: Path,
    extra_env: dict[str, str] | None = None,
    args: list[str] | None = None,
) -> str:
    env = dict(os.environ)
    if extra_env:
        env.update(extra_env)
    result = subprocess.run(
        [sys.executable, "-c", script, *(args or [])],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def _unconditional_top_level_imports(path: Path) -> list[str]:
    """Return module-level (import-time) federation/cryptography imports in one file."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: list[str] = []
    for node in tree.body:
        names: list[str] = []
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names = [node.module]
        for name in names:
            root = name.split(".")[0]
            if root == "cryptography" or name.startswith("hermes_fleetwatch.federation"):
                found.append(name)
    return found


def _all_cryptography_imports(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: list[str] = []
    for node in ast.walk(tree):
        names: list[str] = []
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names = [node.module]
        for name in names:
            if name.split(".")[0] == "cryptography":
                found.append(name)
    return found


def test_cli_doctor_reports_disabled_when_cryptography_unavailable(tmp_path: Path) -> None:
    script = (
        "import json, sys\n" + _BLOCK_CRYPTO + "from hermes_fleetwatch import __main__ as entry\n"
        "rc = entry.main(['federation', 'doctor', '--json'])\n"
        "print(json.dumps({'rc': rc, 'crypto_loaded': 'cryptography' in sys.modules}))\n"
    )
    lines = _run(script, tmp_path).strip().splitlines()
    assert len(lines) == 2, lines
    document = json.loads(lines[0])
    summary = json.loads(lines[1])
    assert document["enabled"] is False
    assert document["state"] == "unknown"
    assert document["code"] == "E_FEDERATION_DISABLED"
    assert "cryptography" in document["detail"]
    assert summary == {"rc": 3, "crypto_loaded": False}


def test_core_and_mcp_imports_work_without_federation_or_cryptography(tmp_path: Path) -> None:
    script = (
        "import json, sys\n" + _BLOCK_CRYPTO + "class _BlockFederation:\n"
        "    def find_spec(self, fullname, path=None, target=None):\n"
        "        if fullname == 'hermes_fleetwatch.federation' or fullname.startswith(\n"
        "            'hermes_fleetwatch.federation.'\n"
        "        ):\n"
        "            raise ModuleNotFoundError('No module named federation', name=fullname)\n"
        "        return None\n"
        "sys.meta_path.insert(0, _BlockFederation())\n"
        "import hermes_fleetwatch.core.config\n"
        "import hermes_fleetwatch.core.snapshot\n"
        "import hermes_fleetwatch.mcp_server\n"
        "import hermes_fleetwatch.mcp_server.tools\n"
        "from hermes_fleetwatch import __main__ as entry\n"
        "parser = entry.build_parser()\n"
        "parsed = parser.parse_args(['snapshot', '--home', sys.argv[1], '--json'])\n"
        "loaded = [\n"
        "    name for name in sys.modules\n"
        "    if name == 'hermes_fleetwatch.federation'\n"
        "    or name.startswith('hermes_fleetwatch.federation.')\n"
        "    or name == 'cryptography'\n"
        "    or name.startswith('cryptography.')\n"
        "]\n"
        "print(json.dumps({'command': parsed.command, 'loaded': loaded}))\n"
    )
    # The script needs an argument for --home; pass it through sys.argv.
    home = tmp_path / "home"
    home.mkdir()
    payload = json.loads(_run(script, tmp_path, args=[str(home)]))
    assert payload == {"command": "snapshot", "loaded": []}


def test_plugin_tree_never_vendors_or_imports_federation_or_cryptography(tmp_path: Path) -> None:
    assert not (VENDORED_ROOT / "federation").exists()
    plugin_files = sorted(VENDORED_ROOT.rglob("*.py"))
    assert plugin_files
    forbidden: list[str] = []
    for path in plugin_files:
        for name in _unconditional_top_level_imports(path):
            forbidden.append(f"{path.relative_to(ROOT)}: top-level {name}")
        for name in _all_cryptography_imports(path):
            forbidden.append(f"{path.relative_to(ROOT)}: {name}")
    assert not forbidden, "plugin must not import federation/cryptography:\n" + "\n".join(forbidden)

    script = (
        "import json, sys\n" + _BLOCK_CRYPTO + "sys.path.insert(0, sys.argv[1])\n"
        "import plugin as fw\n"
        "from hermes_fleetwatch import __main__ as vendored_main\n"
        "parser = vendored_main.build_parser()\n"
        "loaded = [\n"
        "    name for name in sys.modules\n"
        "    if name == 'hermes_fleetwatch.federation'\n"
        "    or name.startswith('hermes_fleetwatch.federation.')\n"
        "    or name == 'cryptography'\n"
        "    or name.startswith('cryptography.')\n"
        "]\n"
        "federation_available = False\n"
        "try:\n"
        "    parser.parse_args(['federation', 'doctor'])\n"
        "except SystemExit:\n"
        "    pass\n"
        "else:\n"
        "    federation_available = True\n"
        "print(json.dumps({\n"
        "    'plugin_file': fw.__file__,\n"
        "    'federation_available': federation_available,\n"
        "    'loaded': loaded,\n"
        "}))\n"
    )
    payload = json.loads(_run(script, tmp_path, {"PYTHONPATH": str(ROOT)}, args=[str(ROOT)]))
    assert Path(payload["plugin_file"]).resolve().is_relative_to(PLUGIN_ROOT.resolve())
    assert payload["federation_available"] is False
    assert payload["loaded"] == []


def test_mcp_tool_hub_route_refuses_when_provider_absent(tmp_path: Path) -> None:
    """Default-off Hub routing needs no federation import and never reads locally."""
    from hermes_fleetwatch.core.config import Config
    from hermes_fleetwatch.mcp_server import tools as tool_impl

    cfg = Config.from_mapping({"homes": [str(tmp_path)]})
    env = tool_impl.kanban_task_detail_document(
        cfg, "alpha", "t1", node_key="0123456789abcdef0123456789abcdef"
    )
    assert env["state"] == "unknown"
    assert env["code"] == "E_FEDERATION_DISABLED"
    assert env["value"] is None
