"""FM-4.2/FM-4.3: collector flock, follower degradation, data survival and error paths."""

from __future__ import annotations

import errno
import json
import os
import shutil
import subprocess
import sys
import types
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import plugin as fw  # noqa: E402

from tests.fixtures import build_hermes_home  # noqa: E402


class FakeCtx:
    def __init__(self, settings: dict[str, Any] | None = None) -> None:
        self.settings = settings or {}

    def get_config(self, key: str, default: Any = None) -> Any:
        if key in self.settings:
            return self.settings[key]
        cursor: Any = self.settings
        for part in key.split("."):
            if not isinstance(cursor, dict) or part not in cursor:
                return default
            cursor = cursor[part]
        return cursor


def _ctx(home: Path) -> FakeCtx:
    return FakeCtx({"homes": [str(home)], "boards": {"include": ["*"]}})


def _hold_lock(path: Path) -> int:
    import fcntl

    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return fd


@pytest.fixture(autouse=True)
def _isolated_plugin_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "plugin-data" / "hermes-fleetwatch"
    fw._reset_for_tests()
    monkeypatch.setattr(fw, "_DATA_DIR_OVERRIDE", data_dir)
    yield
    fw._reset_for_tests()


def test_runtime_becomes_leader_then_follower_when_lock_is_held(tmp_path: Path) -> None:
    first = fw._CollectorRuntime()
    role, error, data_dir = first.acquire()
    assert role == "leader" and error == "" and data_dir is not None
    assert (data_dir / fw.LOCK_NAME).is_file()

    second = fw._CollectorRuntime()
    role2, error2, data_dir2 = second.acquire()
    assert role2 == "follower" and error2 == "" and data_dir2 == data_dir
    second.release()
    first.release()

    # An external holder (any other process or fd) is seen as the leader.
    fd = _hold_lock(fw._DATA_DIR_OVERRIDE / fw.LOCK_NAME)  # type: ignore[operator]
    try:
        third = fw._CollectorRuntime()
        role3, _error3, _data_dir3 = third.acquire()
        assert role3 == "follower"
        third.release()
    finally:
        os.close(fd)

    fourth = fw._CollectorRuntime()
    assert fourth.acquire()[0] == "leader"
    fourth.release()


def test_duplicate_start_prevention_across_processes(tmp_path: Path) -> None:
    data_dir = fw._DATA_DIR_OVERRIDE
    assert data_dir is not None
    child = (
        "import json, sys\n"
        "from pathlib import Path\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "import plugin as fw\n"
        "fw._DATA_DIR_OVERRIDE = Path(sys.argv[2])\n"
        "runtime = fw._CollectorRuntime()\n"
        "role, error, _ = runtime.acquire()\n"
        "print(json.dumps({'role': role, 'error': error}), flush=True)\n"
        "if role == 'leader':\n"
        "    sys.stdin.readline()\n"
    )
    command = [sys.executable, "-c", child, str(ROOT), str(data_dir)]
    leader = subprocess.Popen(
        command,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        line = leader.stdout.readline() if leader.stdout is not None else ""
        assert line, leader.stderr.read() if leader.stderr is not None else ""
        assert json.loads(line)["role"] == "leader"
        follower = subprocess.run(
            command,
            input="",
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert follower.returncode == 0, follower.stderr
        assert json.loads(follower.stdout.strip().splitlines()[-1])["role"] == "follower"
        another = subprocess.run(
            command,
            input="",
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert json.loads(another.stdout.strip().splitlines()[-1])["role"] == "follower"
    finally:
        if leader.stdin is not None:
            leader.stdin.close()
        leader.wait(timeout=15)

    # Releasing the leader's process-lifetime lock lets a new process take over.
    after = subprocess.run(
        command, input="", capture_output=True, text=True, timeout=30, check=False
    )
    assert json.loads(after.stdout.strip().splitlines()[-1])["role"] == "leader"


def test_follower_returns_degraded_envelope_and_never_empty_list(tmp_path: Path) -> None:
    home = build_hermes_home(tmp_path)
    ctx = _ctx(home)
    leader_doc = fw.invoke_tool(ctx, "fleet_snapshot", {})
    assert leader_doc["state"] == "ok"
    fw._reset_for_tests()

    fd = _hold_lock(fw._DATA_DIR_OVERRIDE / fw.LOCK_NAME)  # type: ignore[operator]
    try:
        snapshot = fw.invoke_tool(ctx, "fleet_snapshot", {})
        assert snapshot["state"] == "stale"
        assert snapshot["code"] == "E_PARTIAL_NODE"
        assert "collector_not_leader" in snapshot["reason"]
        assert snapshot["value"] is not None
        assert "homes" in snapshot["value"]
        assert isinstance(snapshot["staleness_s"], int)

        status = fw.invoke_tool(ctx, "fleet_status", {})
        assert status["state"] == "unreachable"
        assert status["code"] == "E_PARTIAL_NODE"
        assert status["value"] is None
        assert "collector_not_leader" in status["reason"]

        sessions = fw.invoke_tool(ctx, "fleet_sessions", {"profile": "maint"})
        assert sessions["state"] == "unreachable"
        assert sessions["code"] == "E_PARTIAL_NODE"
        assert sessions["value"] is None
        assert not isinstance(sessions["value"], list)
    finally:
        os.close(fd)
        fw._reset_for_tests()


def test_follower_without_snapshot_degrades_cleanly(tmp_path: Path) -> None:
    home = build_hermes_home(tmp_path)
    ctx = _ctx(home)
    fd = _hold_lock(fw._DATA_DIR_OVERRIDE / fw.LOCK_NAME)  # type: ignore[operator]
    try:
        snapshot = fw.invoke_tool(ctx, "fleet_snapshot", {})
        assert snapshot["state"] == "unreachable"
        assert snapshot["code"] == "E_PARTIAL_NODE"
        assert snapshot["value"] is None
        assert "no snapshot" in snapshot["reason"]
    finally:
        os.close(fd)
        fw._reset_for_tests()


def test_corrupt_or_unreadable_snapshot_degrades(tmp_path: Path) -> None:
    home = build_hermes_home(tmp_path)
    ctx = _ctx(home)
    data_dir = fw._DATA_DIR_OVERRIDE
    assert data_dir is not None
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / fw.SNAPSHOT_NAME).write_text("{not-json", encoding="utf-8")
    fd = _hold_lock(data_dir / fw.LOCK_NAME)
    try:
        snapshot = fw.invoke_tool(ctx, "fleet_snapshot", {})
        assert snapshot["state"] == "unreachable"
        assert snapshot["code"] == "E_PARTIAL_NODE"
        assert snapshot["value"] is None
        assert "not valid JSON" in snapshot["reason"]
    finally:
        os.close(fd)
        fw._reset_for_tests()


def test_unwritable_data_dir_degrades_without_crashing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = build_hermes_home(tmp_path)
    ctx = _ctx(home)
    blocked = tmp_path / "blocked"
    blocked.mkdir()
    blocked.chmod(0o500)
    try:
        monkeypatch.setattr(fw, "_DATA_DIR_OVERRIDE", blocked / "hermes-fleetwatch")
        fw._reset_for_tests()
        document = fw.invoke_tool(ctx, "fleet_status", {})
        assert document["state"] == "unreachable"
        assert document["code"] == "E_PARTIAL_NODE"
        assert "data directory unavailable" in document["reason"]
        assert document["value"] is None
        report = fw._doctor_document(ctx)
        assert report["state"] == "unknown"
        checks = {check["name"]: check for check in report["checks"]}
        assert checks["config"]["ok"] is True
        assert checks["collector"]["ok"] is False
        assert checks["data_dir"]["ok"] is False
    finally:
        blocked.chmod(0o700)


def test_purge_data_refuses_while_lock_held(tmp_path: Path) -> None:
    data_dir = fw._DATA_DIR_OVERRIDE
    assert data_dir is not None
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "snapshot.json").write_text("{}", encoding="utf-8")
    fd = _hold_lock(data_dir / fw.LOCK_NAME)
    try:
        ok, message = fw._purge_data()
        assert ok is False
        assert "held" in message
        assert (data_dir / "snapshot.json").is_file()
    finally:
        os.close(fd)
    ok, message = fw._purge_data()
    assert ok is True and "purged" in message
    assert not data_dir.exists()


def _install_fake_plugin_storage(monkeypatch: pytest.MonkeyPatch, hermes_home: Path) -> None:
    package = types.ModuleType("plugins")
    package.__path__ = []  # type: ignore[attr-defined]
    storage = types.ModuleType("plugins.plugin_storage")

    def plugin_data_dir(name: str) -> Path:
        path = hermes_home / "plugin-data" / name
        path.mkdir(parents=True, exist_ok=True)
        return path

    storage.plugin_data_dir = plugin_data_dir  # type: ignore[attr-defined]
    package.plugin_storage = storage  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "plugins", package)
    monkeypatch.setitem(sys.modules, "plugins.plugin_storage", storage)


def test_plugin_data_survives_uninstall_and_purge_deletes_only_its_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    hermes_home = tmp_path / "hermes-home"
    hermes_home.mkdir()
    _install_fake_plugin_storage(monkeypatch, hermes_home)
    monkeypatch.setattr(fw, "_DATA_DIR_OVERRIDE", None)
    fw._reset_for_tests()

    home = build_hermes_home(tmp_path)
    ctx = _ctx(home)
    assert fw._data_dir() == hermes_home / "plugin-data" / "hermes-fleetwatch"
    doc = fw.invoke_tool(ctx, "fleet_snapshot", {})
    assert doc["state"] == "ok"
    data_dir = hermes_home / "plugin-data" / "hermes-fleetwatch"
    snapshot = data_dir / "snapshot.json"
    assert snapshot.is_file()

    # Simulated uninstall: remove only the installed plugin directory.
    installed = hermes_home / "plugins" / "hermes-fleetwatch"
    installed.mkdir(parents=True)
    (installed / "plugin.yaml").write_text("name: hermes-fleetwatch\n", encoding="utf-8")
    shutil.rmtree(installed)
    assert not installed.exists()
    assert snapshot.is_file(), "plugin-data must survive plugin removal"
    sibling = hermes_home / "plugin-data" / "other-plugin" / "keep.txt"
    sibling.parent.mkdir(parents=True)
    sibling.write_text("keep\n", encoding="utf-8")

    fw._reset_for_tests()
    parser = fw.build_cli_parser()
    args = parser.parse_args(["fleetwatch", "purge-data", "--yes"])
    assert fw._run_cli(args, ctx) == 0
    out = capsys.readouterr().out
    assert "purged" in out
    assert not data_dir.exists()
    assert sibling.is_file()
    assert (hermes_home / "plugins").exists()

    # Purging again is a safe no-op success (plugin_data_dir recreates the empty directory).
    assert fw._run_cli(args, ctx) == 0
    assert "purged" in capsys.readouterr().out
    assert not data_dir.exists()


def test_doctor_reports_leader_and_snapshot(tmp_path: Path) -> None:
    home = build_hermes_home(tmp_path)
    ctx = _ctx(home)
    before = fw._doctor_document(ctx)
    assert before["state"] == "ok"
    checks = {check["name"]: check for check in before["checks"]}
    assert checks["config"]["ok"] is True
    assert checks["collector"]["ok"] is True and "role=leader" in checks["collector"]["detail"]
    assert checks["data_dir"]["ok"] is True
    assert checks["snapshot"]["ok"] is True
    fw.invoke_tool(ctx, "fleet_snapshot", {})
    after = fw._doctor_document(ctx)
    checks = {check["name"]: check for check in after["checks"]}
    assert "present, age=" in checks["snapshot"]["detail"]


def test_collector_lock_uses_os_flock_error_codes() -> None:
    # Sanity: the lock helper maps EAGAIN/EACCES to False rather than raising.
    import fcntl

    assert errno.EAGAIN == errno.EWOULDBLOCK
    path = Path(os.environ.get("TMPDIR", "/tmp")) / f"fw-lock-probe-{os.getpid()}"
    fd1 = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o600)
    fd2 = os.open(str(path), os.O_RDWR)
    try:
        fcntl.flock(fd1, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert fw._try_exclusive_lock(fd2) is False
        os.close(fd1)
        fd1 = -1
        assert fw._try_exclusive_lock(fd2) is True
    finally:
        if fd1 >= 0:
            os.close(fd1)
        os.close(fd2)
        path.unlink(missing_ok=True)


def test_snapshot_write_failure_is_reported_on_live_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = build_hermes_home(tmp_path)
    ctx = _ctx(home)

    def fail_write(data_dir: Path, document: dict[str, Any]) -> str | None:
        return "cannot write snapshot cache: disk full"

    monkeypatch.setattr(fw, "_write_snapshot", fail_write)
    doc = fw.invoke_tool(ctx, "fleet_snapshot", {})
    assert doc["state"] == "ok"
    assert "disk full" in doc["reason"]
    assert not (fw._DATA_DIR_OVERRIDE / fw.SNAPSHOT_NAME).exists()  # type: ignore[operator]
