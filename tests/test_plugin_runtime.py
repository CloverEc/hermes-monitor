"""FM-4.2/FM-4.3: collector flock, follower degradation, data survival and error paths."""

from __future__ import annotations

import errno
import json
import os
import shutil
import stat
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
    monkeypatch.setitem(sys.modules, "hermes_constants", None)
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


def _install_fake_hermes_constants(monkeypatch: pytest.MonkeyPatch) -> None:
    module = types.ModuleType("hermes_constants")

    def get_default_hermes_root() -> Path:
        env_path = Path(os.environ["HERMES_HOME"]).expanduser().resolve(strict=False)
        if env_path.parent.name == "profiles":
            return env_path.parent.parent
        return env_path

    module.get_default_hermes_root = get_default_hermes_root  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "hermes_constants", module)


def test_lock_scope_resolves_same_shared_dir_for_profiles_under_one_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "install"
    (root / "profiles" / "a").mkdir(parents=True)
    (root / "profiles" / "b").mkdir(parents=True)
    _install_fake_hermes_constants(monkeypatch)
    monkeypatch.setattr(fw, "_DATA_DIR_OVERRIDE", None)
    fw._reset_for_tests()

    monkeypatch.setenv("HERMES_HOME", str(root / "profiles" / "a"))
    dir_a, scope_a, warning_a = fw._resolve_data_dir()
    monkeypatch.setenv("HERMES_HOME", str(root / "profiles" / "b"))
    dir_b, scope_b, warning_b = fw._resolve_data_dir()

    shared = root / "plugin-data" / "hermes-fleetwatch"
    assert dir_a == dir_b == shared
    assert scope_a == scope_b == "root"
    assert warning_a == warning_b == ""
    assert fw._data_dir() == shared

    runtime = fw._CollectorRuntime()
    role, error, data_dir = runtime.acquire()
    try:
        assert role == "leader" and error == "" and data_dir == shared
        assert stat.S_IMODE(shared.stat().st_mode) == 0o700
        assert stat.S_IMODE((shared / fw.LOCK_NAME).stat().st_mode) == 0o600
    finally:
        runtime.release()


def test_lock_scope_against_real_hermes_constants_when_available(tmp_path: Path) -> None:
    hermes_agent = Path("/Users/eleven/.hermes/hermes-agent")
    if not (hermes_agent / "hermes_constants.py").is_file():
        pytest.skip("real Hermes hermes_constants.py is not available on this machine")
    root = tmp_path / "install"
    (root / "profiles" / "a").mkdir(parents=True)
    (root / "profiles" / "b").mkdir(parents=True)
    home = tmp_path / "home"
    home.mkdir()
    script = (
        "import json, sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "import plugin as fw\n"
        "data_dir, scope, warning = fw._resolve_data_dir()\n"
        "print(json.dumps({'data_dir': str(data_dir), 'scope': scope, 'warning': warning}))\n"
    )
    outputs = []
    for name in ("a", "b"):
        env = dict(os.environ)
        env["HERMES_HOME"] = str(root / "profiles" / name)
        env["HOME"] = str(home)
        env["PYTHONPATH"] = str(hermes_agent)
        res = subprocess.run(
            [sys.executable, "-c", script, str(ROOT)],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert res.returncode == 0, res.stderr
        outputs.append(json.loads(res.stdout))
    assert outputs[0]["data_dir"] == outputs[1]["data_dir"]
    assert outputs[0]["data_dir"] == str(root / "plugin-data" / "hermes-fleetwatch")
    assert outputs[0]["scope"] == outputs[1]["scope"] == "root"
    assert outputs[0]["warning"] == ""


_FAKE_HERMES_CONSTANTS_SOURCE = """import os
from pathlib import Path


def get_default_hermes_root():
    env_path = Path(os.environ["HERMES_HOME"]).expanduser().resolve(strict=False)
    if env_path.parent.name == "profiles":
        return env_path.parent.parent
    return env_path
"""

_CHILD_SCRIPT = """import json
import sys

repo, home, action = sys.argv[1], sys.argv[2], sys.argv[3]
sys.path.insert(0, repo)
import plugin as fw


class Ctx:
    def get_config(self, key, default=None):
        if key == "homes":
            return [home]
        if key == "boards":
            return {"include": ["*"]}
        return default


if action == "purge":
    ok, message = fw._purge_data()
    print(json.dumps({"ok": ok, "message": message}), flush=True)
    raise SystemExit(0)

if action == "resolve":
    data_dir, scope, warning = fw._resolve_data_dir()
    print(
        json.dumps(
            {"data_dir": str(data_dir), "scope": scope, "warning": warning}
        ),
        flush=True,
    )
    raise SystemExit(0)

role, error, data_dir = fw._runtime.acquire()
out = {
    "role": role,
    "error": error,
    "data_dir": str(data_dir) if data_dir is not None else None,
}
if role == "follower":
    doc = fw.invoke_tool(Ctx(), "fleet_status", {})
    out["state"] = doc.get("state")
    out["value"] = doc.get("value")
    out["value_none"] = doc.get("value") is None
    out["lock_scope"] = doc.get("lock_scope")
    out["lock_path"] = doc.get("lock_path")
print(json.dumps(out), flush=True)
sys.stdin.read()
"""


def _child_env(fake_dir: Path, profile_home: Path, home: Path) -> dict[str, str]:
    env = dict(os.environ)
    env["HERMES_HOME"] = str(profile_home)
    env["HOME"] = str(home)
    env["PYTHONPATH"] = str(fake_dir)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _write_child_setup(tmp_path: Path) -> tuple[Path, Path, Path]:
    fake_dir = tmp_path / "fake-hermes"
    fake_dir.mkdir()
    (fake_dir / "hermes_constants.py").write_text(_FAKE_HERMES_CONSTANTS_SOURCE, encoding="utf-8")
    script = tmp_path / "child.py"
    script.write_text(_CHILD_SCRIPT, encoding="utf-8")
    home = tmp_path / "child-home"
    home.mkdir()
    return fake_dir, script, home


def _start_child(
    script: Path, env: dict[str, str], home: Path, action: str
) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, str(script), str(ROOT), str(home), action],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )


def _stop_child(proc: subprocess.Popen[str]) -> None:
    if proc.stdin is not None:
        proc.stdin.close()
    try:
        rc = proc.wait(timeout=30)
    except subprocess.TimeoutExpired:
        proc.kill()
        raise
    stderr = proc.stderr.read() if proc.stderr is not None else ""
    assert rc == 0, stderr


def test_multi_profile_processes_share_one_collector_leader(tmp_path: Path) -> None:
    root = tmp_path / "install"
    (root / "profiles" / "a").mkdir(parents=True)
    (root / "profiles" / "b").mkdir(parents=True)
    fake_dir, script, home = _write_child_setup(tmp_path)
    env_a = _child_env(fake_dir, root / "profiles" / "a", home)
    env_b = _child_env(fake_dir, root / "profiles" / "b", home)

    leader = _start_child(script, env_a, home, "hold")
    try:
        leader_info = json.loads(leader.stdout.readline())  # type: ignore[union-attr]
        assert leader_info["role"] == "leader"
        assert leader_info["data_dir"] == str(root / "plugin-data" / "hermes-fleetwatch")

        follower = _start_child(script, env_b, home, "hold")
        try:
            follower_info = json.loads(follower.stdout.readline())  # type: ignore[union-attr]
        finally:
            _stop_child(follower)
        assert follower_info["role"] == "follower"
        assert follower_info["state"] == "unreachable"
        assert follower_info["value"] is None
        assert follower_info["value"] is not False
        assert follower_info["value_none"] is True
        assert follower_info["lock_scope"] == "root"
        assert follower_info["data_dir"] == leader_info["data_dir"]
    finally:
        _stop_child(leader)


def test_different_hermes_roots_have_independent_leaders(tmp_path: Path) -> None:
    fake_dir, script, home = _write_child_setup(tmp_path)
    leaders: list[subprocess.Popen[str]] = []
    infos = []
    try:
        for name in ("root1", "root2"):
            root = tmp_path / name
            (root / "profiles" / "a").mkdir(parents=True)
            env = _child_env(fake_dir, root / "profiles" / "a", home)
            proc = _start_child(script, env, home, "hold")
            leaders.append(proc)
            infos.append(json.loads(proc.stdout.readline()))  # type: ignore[union-attr]
    finally:
        for proc in leaders:
            _stop_child(proc)
    assert [info["role"] for info in infos] == ["leader", "leader"]
    assert infos[0]["data_dir"] != infos[1]["data_dir"]


def test_purge_from_profile_b_refuses_while_profile_a_leader_holds_lock(tmp_path: Path) -> None:
    root = tmp_path / "install"
    (root / "profiles" / "a").mkdir(parents=True)
    (root / "profiles" / "b").mkdir(parents=True)
    fake_dir, script, home = _write_child_setup(tmp_path)
    env_a = _child_env(fake_dir, root / "profiles" / "a", home)
    env_b = _child_env(fake_dir, root / "profiles" / "b", home)
    shared = root / "plugin-data" / "hermes-fleetwatch"

    leader = _start_child(script, env_a, home, "hold")
    try:
        leader_info = json.loads(leader.stdout.readline())  # type: ignore[union-attr]
        assert leader_info["role"] == "leader"
        assert (shared / fw.LOCK_NAME).is_file()

        purge_res = subprocess.run(
            [sys.executable, str(script), str(ROOT), str(home), "purge"],
            env=env_b,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert purge_res.returncode == 0, purge_res.stderr
        purge_info = json.loads(purge_res.stdout)
        assert purge_info["ok"] is False and "held" in purge_info["message"]
        assert shared.is_dir() and (shared / fw.LOCK_NAME).is_file()

        third = _start_child(script, env_b, home, "hold")
        try:
            third_info = json.loads(third.stdout.readline())  # type: ignore[union-attr]
        finally:
            _stop_child(third)
        assert third_info["role"] == "follower"
        assert third_info["state"] == "unreachable"
        assert third_info["value"] is None
        assert shared.is_dir() and (shared / fw.LOCK_NAME).is_file()
    finally:
        _stop_child(leader)


def test_purge_after_leader_exit_removes_only_shared_dir_and_refuses_symlinks(
    tmp_path: Path,
) -> None:
    fake_dir, script, home = _write_child_setup(tmp_path)
    root = tmp_path / "install"
    (root / "profiles" / "a").mkdir(parents=True)
    (root / "profiles" / "b").mkdir(parents=True)
    legacy = root / "profiles" / "a" / "plugin-data" / "hermes-fleetwatch"
    legacy.mkdir(parents=True)
    (legacy / "legacy.txt").write_text("keep", encoding="utf-8")
    sibling = root / "plugin-data" / "other"
    sibling.mkdir(parents=True)
    (sibling / "keep.txt").write_text("keep", encoding="utf-8")
    profile_keep = root / "profiles" / "a" / "keep.txt"
    profile_keep.write_text("keep", encoding="utf-8")
    env_b = _child_env(fake_dir, root / "profiles" / "b", home)

    leader = _start_child(script, _child_env(fake_dir, root / "profiles" / "a", home), home, "hold")
    info = json.loads(leader.stdout.readline())  # type: ignore[union-attr]
    assert info["role"] == "leader"
    _stop_child(leader)

    purge_res = subprocess.run(
        [sys.executable, str(script), str(ROOT), str(home), "purge"],
        env=env_b,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert purge_res.returncode == 0, purge_res.stderr
    purge_info = json.loads(purge_res.stdout)
    assert purge_info["ok"] is True and "purged" in purge_info["message"]
    assert not (root / "plugin-data" / "hermes-fleetwatch").exists()
    assert (sibling / "keep.txt").is_file()
    assert profile_keep.is_file()
    assert (legacy / "legacy.txt").is_file()

    # Symlinked shared data directory: refused, target untouched.
    link_root = tmp_path / "link-install"
    (link_root / "profiles" / "a").mkdir(parents=True)
    target = tmp_path / "link-target"
    target.mkdir()
    (target / "keep.txt").write_text("keep", encoding="utf-8")
    (link_root / "plugin-data").mkdir()
    (link_root / "plugin-data" / "hermes-fleetwatch").symlink_to(target, target_is_directory=True)
    link_env = _child_env(fake_dir, link_root / "profiles" / "a", home)
    link_res = subprocess.run(
        [sys.executable, str(script), str(ROOT), str(home), "purge"],
        env=link_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert link_res.returncode == 0, link_res.stderr
    link_info = json.loads(link_res.stdout)
    assert link_info["ok"] is False and "symlink" in link_info["message"]
    assert (target / "keep.txt").is_file()
    assert (link_root / "plugin-data" / "hermes-fleetwatch").is_symlink()

    # Symlinked collector lock inside the shared directory: refused.
    lock_root = tmp_path / "lock-link-install"
    (lock_root / "profiles" / "a").mkdir(parents=True)
    shared = lock_root / "plugin-data" / "hermes-fleetwatch"
    shared.mkdir(parents=True)
    (shared / "snapshot.json").write_text("{}", encoding="utf-8")
    external_lock = tmp_path / "external.lock"
    external_lock.write_text("", encoding="utf-8")
    (shared / fw.LOCK_NAME).symlink_to(external_lock)
    lock_env = _child_env(fake_dir, lock_root / "profiles" / "a", home)
    lock_res = subprocess.run(
        [sys.executable, str(script), str(ROOT), str(home), "purge"],
        env=lock_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert lock_res.returncode == 0, lock_res.stderr
    lock_info = json.loads(lock_res.stdout)
    assert lock_info["ok"] is False and "symlink" in lock_info["message"]
    assert external_lock.is_file()
    assert (shared / "snapshot.json").is_file()


def test_inode_mismatch_retries_once_then_degrades_without_leading(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_match = fw._lock_matches_path
    calls = {"count": 0}

    def mismatch_once(fd: int, path: Path) -> bool:
        calls["count"] += 1
        if calls["count"] == 1:
            return False
        return real_match(fd, path)

    monkeypatch.setattr(fw, "_lock_matches_path", mismatch_once)
    runtime = fw._CollectorRuntime()
    role, error, data_dir = runtime.acquire()
    try:
        assert role == "leader" and error == "" and data_dir is not None
        assert calls["count"] == 2
    finally:
        runtime.release()

    monkeypatch.setattr(fw, "_lock_matches_path", lambda fd, path: False)
    degraded = fw._CollectorRuntime()
    role2, error2, _data_dir2 = degraded.acquire()
    assert role2 != "leader"
    assert role2 == "error"
    assert "inode mismatch" in error2

    monkeypatch.setattr(fw, "_lock_matches_path", real_match)
    recovered = fw._CollectorRuntime()
    role3, error3, _data_dir3 = recovered.acquire()
    try:
        assert role3 == "leader" and error3 == ""
    finally:
        recovered.release()


def test_fallback_scope_is_profile_fallback_with_visible_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hermes_home = tmp_path / "profile-home"
    hermes_home.mkdir()
    _install_fake_plugin_storage(monkeypatch, hermes_home)
    monkeypatch.setitem(sys.modules, "hermes_constants", None)
    monkeypatch.setattr(fw, "_DATA_DIR_OVERRIDE", None)
    fw._reset_for_tests()

    data_dir, scope, warning = fw._resolve_data_dir()
    assert scope == "profile-fallback"
    assert data_dir == hermes_home / "plugin-data" / "hermes-fleetwatch"
    assert warning

    home = build_hermes_home(tmp_path)
    ctx = _ctx(home)
    report = fw._doctor_document(ctx)
    checks = {check["name"]: check for check in report["checks"]}
    assert report["lock_scope"] == "profile-fallback"
    assert report["lock_path"] == str(data_dir)
    assert "WARN" in checks["collector"]["detail"]
    assert "scope=profile-fallback" in checks["collector"]["detail"]
    assert report["warnings"] == [warning]

    status = fw.invoke_tool(ctx, "fleet_status", {})
    assert status["lock_scope"] == "profile-fallback"
    assert status["lock_path"] == str(data_dir)
    assert status["lock_warning"] == warning
    fw._reset_for_tests()
