"""FM-4.1/FM-4.3: plugin.yaml manifest assertions and Hermes validator integration."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = ROOT / "plugin"
MANIFEST = PLUGIN_DIR / "plugin.yaml"
CORE_CONFIG_SCHEMA = ROOT / "src" / "hermes_fleetwatch" / "schema" / "fleetwatch-config.schema.json"

sys.path.insert(0, str(ROOT))
import plugin as fw  # noqa: E402

_TYPE_MAP = {
    "string": "str",
    "integer": "int",
    "number": "float",
    "boolean": "bool",
    "array": "list",
    "object": "dict",
}


def _parse_manifest(text: str) -> dict:
    """Parse the small YAML subset used by plugin.yaml without a third-party YAML dependency."""
    result: dict = {}
    current_list: list | None = None
    current_map: dict | None = None
    for raw in text.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        if raw.startswith("  - "):
            assert current_list is not None
            current_list.append(raw[4:].strip())
            continue
        if raw.startswith("  ") and not raw.startswith("   "):
            assert current_map is not None
            key, rest = raw.strip().split(": ", 1)
            current_map[key] = _parse_flow_map(rest)
            continue
        if raw.startswith("  "):
            raise AssertionError(f"unsupported indentation in manifest: {raw!r}")
        key, _, rest = raw.partition(":")
        rest = rest.strip()
        current_list = None
        current_map = None
        if rest == "":
            if key == "provides_tools":
                current_list = []
                result[key] = current_list
            elif key == "config_schema":
                current_map = {}
                result[key] = current_map
            else:
                result[key] = {}
        else:
            result[key] = _parse_scalar(rest)
    return result


def _parse_scalar(token: str):
    token = token.strip()
    if token in {"[]", "{}"} or token.startswith(("{", "[")):
        return json.loads(token.replace("{", "{").replace("'", '"'))
    if token.startswith('"'):
        return json.loads(token)
    if token == "true":
        return True
    if token == "false":
        return False
    if token == "null":
        return None
    if re.fullmatch(r"-?\d+", token):
        return int(token)
    if re.fullmatch(r"-?\d+\.\d+", token):
        return float(token)
    return token


def _parse_flow_map(token: str) -> dict:
    token = token.strip()
    assert token.startswith("{") and token.endswith("}")
    body = token[1:-1]
    entries: list[str] = []
    # Split on commas that are outside JSON double-quoted strings.
    in_string = False
    escaped = False
    current = ""
    for char in body:
        if in_string:
            current += char
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
            current += char
        elif char == ",":
            entries.append(current.strip())
            current = ""
        else:
            current += char
    if current.strip():
        entries.append(current.strip())
    parsed: dict = {}
    for entry in entries:
        key, _, raw_value = entry.partition(":")
        raw_value = raw_value.strip()
        if raw_value.startswith('"'):
            parsed[key.strip()] = json.loads(raw_value)
        elif raw_value.startswith("["):
            parsed[key.strip()] = json.loads(raw_value)
        elif raw_value == "true":
            parsed[key.strip()] = True
        elif raw_value == "false":
            parsed[key.strip()] = False
        elif raw_value == "null":
            parsed[key.strip()] = None
        elif re.fullmatch(r"-?\d+", raw_value):
            parsed[key.strip()] = int(raw_value)
        elif re.fullmatch(r"-?\d+\.\d+", raw_value):
            parsed[key.strip()] = float(raw_value)
        else:
            parsed[key.strip()] = raw_value
    return parsed


def _core_config_leaves() -> dict[str, dict]:
    schema = json.loads(CORE_CONFIG_SCHEMA.read_text(encoding="utf-8"))
    out: dict[str, dict] = {}

    def walk(properties: dict, prefix: str) -> None:
        for key, spec in properties.items():
            path = f"{prefix}.{key}" if prefix else key
            if "properties" in spec:
                walk(spec["properties"], path)
            else:
                out[path] = spec

    walk(schema["properties"], "")
    return out


@pytest.fixture(scope="module")
def manifest() -> dict:
    return _parse_manifest(MANIFEST.read_text(encoding="utf-8"))


def test_manifest_required_fields(manifest: dict) -> None:
    assert manifest["manifest_version"] == 2
    assert manifest["api_version"] == 1
    assert manifest["name"] == "hermes-fleetwatch"
    assert manifest["kind"] == "standalone"
    assert manifest["license"] == "MIT"
    assert manifest["requires_hermes"] == ">=0.23.6"
    assert manifest["version"] == "0.0.1"


def test_manifest_declares_no_capabilities_or_requires_env(manifest: dict) -> None:
    assert "capabilities" not in manifest
    assert "requires_env" not in manifest


def test_manifest_provides_tools_matches_registered_inventory(manifest: dict) -> None:
    assert manifest["provides_tools"] == list(fw._tools.TOOL_NAMES)
    assert len(manifest["provides_tools"]) == 18
    assert set(manifest["provides_tools"]) == set(fw._TOOL_SCHEMAS)


def test_manifest_config_schema_mirrors_core_schema(manifest: dict) -> None:
    schema = manifest["config_schema"]
    leaves = _core_config_leaves()
    assert set(schema) == set(leaves)
    assert set(schema) == set(fw._CONFIG_LEAVES)
    for path, spec in schema.items():
        raw_type = leaves[path].get("type", "string")
        if isinstance(raw_type, list):
            expected = "str"
        else:
            expected = _TYPE_MAP.get(raw_type, raw_type)
        assert spec["type"] == expected, path
        assert spec["required"] is False, path
        if "default" in leaves[path]:
            assert spec["default"] == leaves[path]["default"], path
    assert schema["homes"]["default"] == []
    assert schema["sessions.allow_profiles"]["default"] == []


def test_manifest_has_flat_dotted_keys_no_nested_mappings(manifest: dict) -> None:
    schema = manifest["config_schema"]
    assert "poll.interval_s" in schema and "sessions.allow_profiles" in schema
    assert "poll" not in schema and "sessions" not in schema


def test_plugin_import_bootstraps_vendored_package_without_mcp_sdk() -> None:
    script = (
        "import json, sys\n"
        "from pathlib import Path\n"
        f"sys.path.insert(0, {str(ROOT)!r})\n"
        "import plugin\n"
        "pkg = sys.modules['hermes_fleetwatch']\n"
        "print(json.dumps({\n"
        "  'first': sys.path[0],\n"
        "  'package': str(Path(pkg.__file__).resolve()),\n"
        "  'mcp_loaded': any(n == 'mcp' or n.startswith('mcp.') for n in sys.modules),\n"
        "  'tools': len(plugin._TOOL_SCHEMAS),\n"
        "}))\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    info = json.loads(done.stdout)
    assert info["first"] == str(PLUGIN_DIR)
    assert info["package"] == str(PLUGIN_DIR / "hermes_fleetwatch" / "__init__.py")
    assert info["mcp_loaded"] is False
    assert info["tools"] == 18


def _validator_runtime_python() -> str | None:
    override = os.environ.get("HERMES_VALIDATE_PYTHON")
    if override:
        return override
    hermes = shutil.which("hermes")
    if hermes:
        # Unique throwaway HERMES_HOME per probe: a fixed path collides when tests
        # run in parallel (pytest-xdist, CI shards, local concurrent invocations).
        with tempfile.TemporaryDirectory(prefix="fw-hermes-probe-home-") as probe_dir:
            env = dict(os.environ)
            env["HERMES_HOME"] = probe_dir
            try:
                done = subprocess.run(
                    [hermes, "--print-runtime-command"],
                    capture_output=True,
                    text=True,
                    timeout=30,
                    env=env,
                    check=False,
                )
                if done.returncode == 0 and done.stdout.strip().startswith("["):
                    command = json.loads(done.stdout.strip())
                    candidate = Path(command[0])
                    if candidate.is_file():
                        return str(candidate)
            except (OSError, ValueError, subprocess.SubprocessError):
                pass
    candidates = sorted((Path.home() / ".hermes" / "tools").glob("python-*/bin/python3"))
    if candidates:
        return str(candidates[-1])
    return None


def test_hermes_validator_accepts_temp_copy(tmp_path: Path) -> None:
    hermes_source = Path(
        os.environ.get("HERMES_SOURCE", str(Path.home() / ".hermes" / "hermes-agent"))
    )
    if not (hermes_source / "hermes_cli" / "plugin_validate.py").is_file():
        pytest.skip("local Hermes source not available; structural manifest tests still ran")
    python = _validator_runtime_python()
    if python is None:
        pytest.skip("no Hermes runtime python available for validator probe")

    plugin_copy = tmp_path / "plugin"
    shutil.copytree(PLUGIN_DIR, plugin_copy, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    temp_home = tmp_path / "hermes-home"
    temp_home.mkdir()
    script = (
        "import json, os, sys\n"
        f"sys.path.insert(0, {str(hermes_source)!r})\n"
        "import hermes_bootstrap\n"
        f"os.environ['HERMES_HOME'] = {str(temp_home)!r}\n"
        "from pathlib import Path\n"
        "from hermes_cli.plugin_validate import validate_plugin_dir\n"
        "report = validate_plugin_dir(Path(sys.argv[1]))\n"
        "print('HERMES_VALIDATE_JSON:' + json.dumps(report.to_dict()))\n"
        "raise SystemExit(report.exit_code)\n"
    )
    done = subprocess.run(
        [python, "-I", "-c", script, str(plugin_copy)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    marker = [line for line in done.stdout.splitlines() if line.startswith("HERMES_VALIDATE_JSON:")]
    assert marker, done.stdout + done.stderr
    report = json.loads(marker[-1].split(":", 1)[1])
    assert report["ok"] is True
    checks = {entry["name"]: entry["ok"] for entry in report["checks"]}
    for required in (
        "manifest",
        "manifest fields",
        "requires_hermes",
        "config schema",
        "loadable",
        "capability probe",
        "declared tools",
        "declared hooks",
        "no core override",
        "security scan",
    ):
        assert checks.get(required) is True, report
    assert report["warnings"] == []


def test_validator_probe_home_is_unique_per_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    capture = tmp_path / "probe-homes.txt"
    fake_hermes = tmp_path / "hermes"
    fake_hermes.write_text(
        "#!/bin/sh\n"
        'printf \'%s\\n\' "$HERMES_HOME" >> "$FW_PROBE_CAPTURE"\n'
        'printf \'["%s"]\\n\' "$FW_FAKE_PYTHON"\n',
        encoding="utf-8",
    )
    fake_hermes.chmod(0o755)
    monkeypatch.delenv("HERMES_VALIDATE_PYTHON", raising=False)
    monkeypatch.setenv("FW_PROBE_CAPTURE", str(capture))
    monkeypatch.setenv("FW_FAKE_PYTHON", sys.executable)
    monkeypatch.setattr(
        shutil, "which", lambda name: str(fake_hermes) if name == "hermes" else None
    )

    assert _validator_runtime_python() == sys.executable
    assert _validator_runtime_python() == sys.executable

    homes = [Path(line) for line in capture.read_text(encoding="utf-8").splitlines() if line]
    assert len(homes) == 2
    assert homes[0] != homes[1]
    assert all(not home.exists() for home in homes)
