"""FM-4.2/FM-4.3: plugin registration and default-deny behavior with a fake Hermes context."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import plugin as fw  # noqa: E402

from tests.fixtures import build_hermes_home  # noqa: E402


class FakeCtx:
    def __init__(self, settings: dict[str, Any] | None = None) -> None:
        self.settings = settings if settings is not None else {}
        self.tools: list[dict[str, Any]] = []
        self.commands: dict[str, tuple[Any, dict[str, Any]]] = {}
        self.cli_commands: dict[str, dict[str, Any]] = {}
        self.hooks: list[tuple[str, Any]] = []

    def get_config(self, key: str, default: Any = None) -> Any:
        if key in self.settings:
            return self.settings[key]
        cursor: Any = self.settings
        for part in key.split("."):
            if not isinstance(cursor, dict) or part not in cursor:
                return default
            cursor = cursor[part]
        return cursor

    def register_tool(self, *args: Any, **kwargs: Any) -> None:
        self.tools.append({"args": args, "kwargs": kwargs})

    def register_command(self, name: str, handler: Any, **kwargs: Any) -> None:
        self.commands[name] = (handler, kwargs)

    def register_cli_command(self, name: str, **kwargs: Any) -> None:
        self.cli_commands[name] = kwargs

    def register_hook(self, hook_name: str, callback: Any, **kwargs: Any) -> None:
        self.hooks.append((hook_name, callback))


def _settings(home: Path, **extra: Any) -> dict[str, Any]:
    settings: dict[str, Any] = {"homes": [str(home)], "boards": {"include": ["*"]}}
    settings.update(extra)
    return settings


@pytest.fixture(autouse=True)
def _isolated_plugin_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    fw._reset_for_tests()
    monkeypatch.setattr(fw, "_DATA_DIR_OVERRIDE", tmp_path / "plugin-data" / "hermes-fleetwatch")
    yield
    fw._reset_for_tests()


def test_register_declares_all_tools_commands_and_no_hooks(tmp_path: Path) -> None:
    home = build_hermes_home(tmp_path)
    ctx = FakeCtx(_settings(home))
    fw.register(ctx)
    assert len(ctx.tools) == 18
    names = [entry["kwargs"]["name"] for entry in ctx.tools]
    assert names == list(fw._tools.TOOL_NAMES)
    assert set(names) == set(fw._TOOL_SCHEMAS)
    for entry in ctx.tools:
        kwargs = entry["kwargs"]
        assert kwargs["toolset"] == "fleet"
        assert "override" not in kwargs
        assert kwargs["schema"]["name"] == kwargs["name"]
        assert kwargs["description"]
        check_fn = kwargs["check_fn"]
        assert check_fn() is True
    assert "fleet" in ctx.commands
    assert "fleetwatch" in ctx.cli_commands
    assert ctx.hooks == []
    cli = ctx.cli_commands["fleetwatch"]
    assert callable(cli["setup_fn"]) and callable(cli["handler_fn"])
    assert "help" in cli


def test_register_does_no_io_thread_or_process_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = build_hermes_home(tmp_path)
    ctx = FakeCtx(_settings(home))

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("register() performed I/O, network or thread work")

    monkeypatch.setattr(fw.os, "open", boom)
    monkeypatch.setattr(fw.os, "mkdir", boom)
    monkeypatch.setattr(fw.Path, "mkdir", boom)
    monkeypatch.setattr(fw.Path, "open", boom)
    monkeypatch.setattr(fw.shutil, "rmtree", boom)
    monkeypatch.setattr(fw.threading, "Thread", boom)
    import socket

    monkeypatch.setattr(socket, "socket", boom)

    fw.register(ctx)

    assert len(ctx.tools) == 18
    assert not (tmp_path / "plugin-data").exists()


def test_check_fn_hides_tools_without_homes(tmp_path: Path) -> None:
    ctx = FakeCtx({})
    fw.register(ctx)
    assert all(entry["kwargs"]["check_fn"]() is False for entry in ctx.tools)
    ctx.settings["homes"] = [str(build_hermes_home(tmp_path))]
    assert all(entry["kwargs"]["check_fn"]() is True for entry in ctx.tools)
    ctx.settings["homes"] = "not-a-list"
    assert all(entry["kwargs"]["check_fn"]() is False for entry in ctx.tools)

    class BrokenCtx(FakeCtx):
        def get_config(self, key: str, default: Any = None) -> Any:
            if key == "homes":
                raise RuntimeError("broken settings")
            return default

    broken = BrokenCtx({})
    assert fw._has_homes(broken) is False


def test_missing_homes_is_default_deny_without_touching_data_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = FakeCtx({})

    def fail_data_dir() -> Path:
        raise AssertionError("data dir must not be resolved while homes is unset")

    monkeypatch.setattr(fw, "_data_dir", fail_data_dir)
    document = fw.invoke_tool(ctx, "fleet_info", {})
    assert document["state"] == "unknown"
    assert document["code"] == "E_SCHEMA_MISMATCH"
    assert "homes is not configured" in document["reason"]
    assert document["value"] is None


def test_handler_returns_json_envelope_and_rejects_unknown_args(tmp_path: Path) -> None:
    home = build_hermes_home(tmp_path)
    ctx = FakeCtx(_settings(home))
    fw.register(ctx)
    handler = next(e["kwargs"]["handler"] for e in ctx.tools if e["kwargs"]["name"] == "fleet_info")
    parsed = json.loads(handler({}))
    assert parsed["state"] == "ok"
    assert parsed["value"]["tool_count"] == 18
    bad = fw.invoke_tool(ctx, "fleet_status", {"bogus_arg": 1})
    assert bad["state"] == "unknown"
    assert bad["code"] == "E_SCHEMA_MISMATCH"
    assert "bogus_arg" in bad["reason"]


def test_flat_dotted_and_nested_config_are_both_accepted(tmp_path: Path) -> None:
    home = build_hermes_home(tmp_path)
    nested = FakeCtx(_settings(home, poll={"interval_s": 30}))
    flat = FakeCtx(
        {
            "homes": [str(home)],
            "boards.include": ["*"],
            "poll.interval_s": 30,
            "sessions.allow_profiles": ["maint"],
        }
    )
    cfg_nested, error_nested = fw._config_from_ctx(nested)
    cfg_flat, error_flat = fw._config_from_ctx(flat)
    assert error_nested is None and error_flat is None
    assert cfg_nested is not None and cfg_flat is not None
    assert cfg_nested.poll.interval_s == 30
    assert cfg_flat.poll.interval_s == 30
    assert cfg_nested.sessions.allow_profiles == ()
    assert cfg_flat.sessions.allow_profiles == ("maint",)


def test_sessions_default_deny_even_with_homes_configured(tmp_path: Path) -> None:
    home = build_hermes_home(tmp_path)
    ctx = FakeCtx(_settings(home))
    cfg, error = fw._config_from_ctx(ctx)
    assert error is None and cfg is not None
    assert cfg.sessions.allow_profiles == ()
    document = fw.invoke_tool(ctx, "fleet_sessions", {"profile": "maint"})
    assert document["state"] == "unreachable"
    assert document["value"] is None
    assert "allow_profiles" in (document.get("reason") or "")


def test_slash_fleet_status_doctor_and_help(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    home = build_hermes_home(tmp_path)
    ctx = FakeCtx(_settings(home))
    fw.register(ctx)
    slash = ctx.commands["fleet"][0]
    status = slash("status")
    assert "state=" in status
    help_text = slash("help")
    assert "usage: /fleet" in help_text
    doctor = json.loads(slash("doctor"))
    assert doctor["plugin"] == "hermes-fleetwatch"
    assert doctor["state"] == "ok"
    assert {check["name"] for check in doctor["checks"]} == {
        "config",
        "collector",
        "data_dir",
        "snapshot",
    }
    assert "state=" in slash("")


def test_cli_status_doctor_and_missing_homes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    home = build_hermes_home(tmp_path)
    ctx = FakeCtx(_settings(home))
    parser = fw.build_cli_parser()

    status_args = parser.parse_args(["fleetwatch", "status", "--json"])
    assert fw._run_cli(status_args, ctx) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["state"] == "ok"

    doctor_args = parser.parse_args(["fleetwatch", "doctor"])
    assert fw._run_cli(doctor_args, ctx) == 0
    out = capsys.readouterr().out
    assert "[ok] config:" in out and "[ok] collector:" in out

    missing_ctx = FakeCtx({})
    missing_doctor = parser.parse_args(["fleetwatch", "doctor", "--json"])
    assert fw._run_cli(missing_doctor, missing_ctx) == fw.EXIT_CONFIG
    missing_report = json.loads(capsys.readouterr().out)
    assert missing_report["state"] == "unknown"
    assert missing_report["checks"][0]["ok"] is False
    assert "homes is not configured" in missing_report["checks"][0]["detail"]

    missing_status = parser.parse_args(["fleetwatch", "status", "--json"])
    assert fw._run_cli(missing_status, missing_ctx) == fw.EXIT_CONFIG
    status_doc = json.loads(capsys.readouterr().out)
    assert status_doc["code"] == "E_SCHEMA_MISMATCH"


def test_standalone_snapshot_boundary_without_gateway(tmp_path: Path) -> None:
    home = build_hermes_home(tmp_path)
    ctx = FakeCtx(_settings(home))
    document = fw.invoke_tool(ctx, "fleet_snapshot", {})
    assert document["state"] == "ok"
    assert isinstance(document["value"], dict)
    assert "homes" in document["value"]
    assert "schema_version" in document["value"]
    snapshot_file = fw._DATA_DIR_OVERRIDE / "snapshot.json"  # type: ignore[operator]
    assert snapshot_file.is_file()
    stored = json.loads(snapshot_file.read_text(encoding="utf-8"))
    assert stored["document"]["signal"] == "fleet.snapshot"
    assert "written_at" in stored

    # Also prove the standalone core CLI snapshot path works with no Gateway process.
    import os
    import subprocess

    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    done = subprocess.run(
        [
            sys.executable,
            "-m",
            "hermes_fleetwatch",
            "snapshot",
            "--home",
            str(home),
            "--json",
        ],
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    raw = json.loads(done.stdout)
    assert isinstance(raw, dict) and raw
