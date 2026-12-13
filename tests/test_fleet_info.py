"""FM-35: ``fleet_info`` is FleetWatch's *own* identity, captured once at import.

Two properties matter more than any field value:

* the build commit (and dirty flag) is read from the git tree the running package lives in at
  import time and **never** re-read — a ``git checkout`` after start-up cannot change what the
  running server answers, and a non-git tree must never get a plausible-but-wrong SHA;
* ``started_at`` is the process/import instant, not the call time.

The subprocess tests below run a real interpreter against synthetic git repositories so the
import-time capture is exercised exactly as a deployed server exercises it.

Transport-dependent tests (stdio/HTTP parity, ``--check``) import ``mcp``/``httpx`` lazily and
self-skip in the base CI matrix (no optional extra installed), mirroring the Q1b precedent in
``tests/test_qa_q1b_residuals.py``; the dedicated ``mcp`` job and both local full runs execute
them. All identity-capture tests are stdlib-only and run everywhere.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from hermes_fleetwatch.core import FleetwatchError, identity, proc
from hermes_fleetwatch.core.config import Config
from hermes_fleetwatch.mcp_server import tools as tools_mod
from tests.qa_scope_fixtures import build_qa_home, qa_mapping, write_qa_config

WORKTREE = Path(__file__).resolve().parents[1]
SRC = WORKTREE / "src"
SCHEMA = SRC / "hermes_fleetwatch" / "schema"

#: Absolute-path shapes that must never appear in the document (macOS, Linux, Windows, temp).
_PATH_SHAPES = re.compile(r"(/Users/|/home/|/private/|/var/folders/|/tmp/|[A-Za-z]:\\\\)")
_HEX_SHA = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")

_DRIVER = """
import json, os, sys
from pathlib import Path
from hermes_fleetwatch.core.config import Config
from hermes_fleetwatch.mcp_server import tools

cfg = Config(homes=(Path(os.environ["FW_HOME"]),))
print(json.dumps(tools.fleet_info_document(cfg)), flush=True)
for line in sys.stdin:
    if line.strip() == "again":
        print(json.dumps(tools.fleet_info_document(cfg)), flush=True)
    elif line.strip() == "quit":
        break
"""


# --- helpers -------------------------------------------------------------------------


def _cfg(tmp_path: Path) -> Config:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    return Config(homes=(home,))


def _git(repo: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    )
    return completed.stdout.strip()


def _copy_package(destination: Path) -> Path:
    """Copy the importable package so a child can import it from somewhere else entirely."""
    shutil.copytree(
        SRC / "hermes_fleetwatch",
        destination,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    return destination


def _make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    _copy_package(repo / "src" / "hermes_fleetwatch")
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "fm35@example.invalid")
    _git(repo, "config", "user.name", "fm35 test")
    _git(repo, "add", "src")
    _git(repo, "commit", "-q", "-m", "one")
    return repo


def _spawn(
    repo: Path,
    home: Path,
    cwd: Path,
    *,
    extra_env: dict[str, str] | None = None,
    pythonpath: Path | None = None,
) -> subprocess.Popen[str]:
    home.mkdir(parents=True, exist_ok=True)
    env = {
        **os.environ,
        "PYTHONPATH": str(pythonpath if pythonpath is not None else repo / "src"),
        "FW_HOME": str(home),
        "PYTHONNOUSERSITE": "1",
        "PYTHONDONTWRITEBYTECODE": "1",  # bytecode caches must not dirty the test checkout
    }
    if extra_env:
        env.update(extra_env)
    return subprocess.Popen(
        [sys.executable, "-c", _DRIVER],
        cwd=str(cwd),
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _read(process: subprocess.Popen[str]) -> dict[str, Any]:
    assert process.stdout is not None
    line = process.stdout.readline()
    if not line:
        assert process.stderr is not None
        raise AssertionError(f"child produced no document: {process.stderr.read()}")
    return json.loads(line)


def _ask_again(process: subprocess.Popen[str]) -> dict[str, Any]:
    assert process.stdin is not None
    process.stdin.write("again\n")
    process.stdin.flush()
    return _read(process)


def _stop(process: subprocess.Popen[str]) -> None:
    if process.poll() is None:
        assert process.stdin is not None
        try:
            process.stdin.write("quit\n")
            process.stdin.flush()
        except BrokenPipeError:  # already gone; nothing to flush
            pass
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


# --- document shape, budget and leakage ------------------------------------------------


def test_fleet_info_publishes_its_identity_without_leaking_the_host(tmp_path: Path) -> None:
    """Every fact is present, the payload stays under 2 KB, and no host detail escapes."""
    document = tools_mod.fleet_info_document(_cfg(tmp_path))
    assert document["signal"] == "fleetwatch.info"
    assert document["state"] in {"ok", "unknown"}
    value = document["value"]

    published = json.loads((SCHEMA / "fleet_info.json").read_text(encoding="utf-8"))
    assert set(value) == set(published["x-payload-keys"])
    assert value["tool_count"] == len(tools_mod.TOOL_NAMES) == 18
    assert re.fullmatch(r"[0-9a-f]{64}", value["tools_sha256"])
    assert value["tools_schema_version"] == 1
    assert value["started_at_epoch"] <= document["read_at"]
    assert value["started_at_iso"] == time.strftime(
        "%Y-%m-%dT%H:%M:%SZ", time.gmtime(value["started_at_epoch"])
    )

    if value["build_kind"] == "git":
        assert value["commit_sha"] is None or _HEX_SHA.match(value["commit_sha"])
        assert value["dirty"] in {True, False, None}
    else:
        assert value["commit_sha"] is None
        assert value["dirty"] is None

    text = json.dumps(document, ensure_ascii=False)
    assert len(text.encode("utf-8")) < 2048
    assert not _PATH_SHAPES.search(text), text
    for needle in (str(Path.home()), "/Users/", "profiles", "auth.json", ".env"):
        assert needle not in text, needle
    user = os.environ.get("USER")
    if user and len(user) > 2:
        assert user not in text
    # The gateway's version/commit is a different concept and must not be merged in here.
    assert "hermes_version" not in text
    assert "gateway" not in text


def test_unobservable_identity_degrades_to_unknown_without_fabricating(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Neither version nor a recognised build kind: coded ``unknown`` and a path-free reason."""
    fake = replace(
        identity.identity(),
        version=None,
        version_source=None,
        build_kind="unknown",
        commit_sha=None,
        dirty=None,
        reason="no git metadata and not a recognised installation",
    )
    monkeypatch.setattr(identity, "identity", lambda: fake)
    document = tools_mod.fleet_info_document(_cfg(tmp_path))
    assert document["state"] == "unknown"
    assert document["code"] == "E_VERSION_UNAVAILABLE"
    assert document["value"]["fleetwatch_version"] is None
    assert document["value"]["commit_sha"] is None
    assert document["value"]["build_reason"] == fake.reason
    assert not _PATH_SHAPES.search(json.dumps(document))


# --- started_at invariants -------------------------------------------------------------


def test_started_at_is_the_import_instant_not_the_call_time(tmp_path: Path) -> None:
    first = tools_mod.fleet_info_document(_cfg(tmp_path))
    time.sleep(1.2)
    second = tools_mod.fleet_info_document(_cfg(tmp_path))

    assert first["value"]["started_at_epoch"] == identity.identity().started_at_epoch
    assert first["value"]["started_at_epoch"] == second["value"]["started_at_epoch"]
    assert first["value"]["started_at_iso"] == second["value"]["started_at_iso"]
    assert second["read_at"] > first["read_at"]
    for document in (first, second):
        assert document["value"]["started_at_epoch"] <= document["read_at"]


def test_a_restart_produces_a_new_started_at(tmp_path: Path) -> None:
    """A different process must not inherit the old instant (it is the *process* start)."""
    script = (
        "import json, time; from hermes_fleetwatch.core import identity; "
        "print(identity.identity().started_at_epoch)"
    )
    env = {**os.environ, "PYTHONPATH": str(SRC)}
    first = int(
        subprocess.run(
            [sys.executable, "-c", script], env=env, check=True, capture_output=True, text=True
        ).stdout
    )
    time.sleep(1.2)
    second = int(
        subprocess.run(
            [sys.executable, "-c", script], env=env, check=True, capture_output=True, text=True
        ).stdout
    )
    assert second >= first + 1


# --- build kind / commit capture -------------------------------------------------------


def test_non_git_tree_never_reports_a_commit(tmp_path: Path) -> None:
    """A package copy with no ``.git`` anywhere above it: ``commit_sha`` stays null."""
    package_dir = tmp_path / "dist" / "hermes_fleetwatch"
    _copy_package(package_dir)
    kind, commit, dirty, reason = identity.capture_build(package_dir=package_dir)
    assert kind != "git"
    assert commit is None
    assert dirty is None
    assert reason and "/" not in reason


def test_wheel_install_is_classified_from_the_import_location(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package_dir = tmp_path / "site-packages" / "hermes_fleetwatch"
    _copy_package(package_dir)
    monkeypatch.setattr(identity, "_installed_kind", lambda _root: "wheel")
    kind, commit, dirty, reason = identity.capture_build(package_dir=package_dir)
    assert kind == "wheel"
    assert (commit, dirty) == (None, None)
    assert "installed distribution" in reason


def test_wheel_install_never_borrows_a_surrounding_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A venv inside an unrelated git checkout must not donate its HEAD to a wheel install."""
    package_dir = tmp_path / "site-packages" / "hermes_fleetwatch"
    _copy_package(package_dir)
    monkeypatch.setattr(identity, "_installed_kind", lambda _root: "wheel")

    def run(argv: Sequence[str]) -> tuple[int, str]:
        assert "--show-toplevel" not in argv, "a wheel install must not consult git at all"
        raise AssertionError(argv)

    kind, commit, dirty, _reason = identity.capture_build(run, package_dir=package_dir)
    assert (kind, commit, dirty) == ("wheel", None, None)


def test_frozen_bundle_reports_frozen_without_touching_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path / "bundle"), raising=False)
    calls: list[list[str]] = []

    def run(argv: Sequence[str]) -> tuple[int, str]:
        calls.append(argv)
        raise AssertionError("a frozen bundle must not shell out to git")

    kind, commit, dirty, reason = identity.capture_build(run, package_dir=tmp_path)
    assert (kind, commit, dirty) == ("frozen", None, None)
    assert "frozen" in reason
    assert calls == []


def test_git_status_is_allowed_only_in_porcelain_form() -> None:
    """FM-35 widens the git allowlist by exactly one read-only pair."""
    proc.check_argv(["git", "-C", "/tmp", "status", "--porcelain"])
    for refused in (["git", "status"], ["git", "status", "--short"], ["git", "status", "-s"]):
        with pytest.raises(FleetwatchError):
            proc.check_argv(refused)


def test_commit_and_dirty_flag_survive_a_post_startup_checkout(tmp_path: Path) -> None:
    """The running server must keep answering with the commit it was imported from."""
    repo = _make_repo(tmp_path)
    start = _git(repo, "rev-parse", "HEAD")
    process = _spawn(repo, tmp_path / "home", cwd=repo)
    try:
        first = _read(process)
        assert first["value"]["build_kind"] == "git"
        assert first["value"]["commit_sha"] == start
        assert first["value"]["dirty"] is False

        probe = repo / "src" / "hermes_fleetwatch" / "PROBE.txt"
        probe.write_text("second\n", encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "two")
        head = _git(repo, "rev-parse", "HEAD")
        _git(repo, "checkout", "-q", head)
        assert head != start
        probe.write_text("uncommitted\n", encoding="utf-8")  # make the tree dirty as well

        second = _ask_again(process)
    finally:
        _stop(process)

    assert second["value"]["commit_sha"] == start  # not the advanced HEAD
    assert second["value"]["dirty"] is False  # not re-read either
    assert second["value"]["started_at_epoch"] == first["value"]["started_at_epoch"]


def test_dirty_tree_is_flagged_at_import(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    (repo / "src" / "hermes_fleetwatch" / "DIRTY.txt").write_text("x\n", encoding="utf-8")
    process = _spawn(repo, tmp_path / "home", cwd=repo)
    try:
        document = _read(process)
    finally:
        _stop(process)
    assert document["value"]["build_kind"] == "git"
    assert document["value"]["commit_sha"] == _git(repo, "rev-parse", "HEAD")
    assert document["value"]["dirty"] is True


def test_detached_head_reports_the_checked_out_commit(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "--detach", head)
    process = _spawn(repo, tmp_path / "home", cwd=repo)
    try:
        document = _read(process)
    finally:
        _stop(process)
    assert document["value"]["commit_sha"] == head


def test_unborn_repository_reports_git_with_no_commit(tmp_path: Path) -> None:
    """``git init`` without a commit: still a git tree, but there is no SHA to report."""
    repo = tmp_path / "repo"
    _copy_package(repo / "src" / "hermes_fleetwatch")
    _git(repo, "init", "-q", "-b", "main")
    process = _spawn(repo, tmp_path / "home", cwd=repo)
    try:
        document = _read(process)
    finally:
        _stop(process)
    assert document["value"]["build_kind"] == "git"
    assert document["value"]["commit_sha"] is None
    assert "unborn" in document["value"]["build_reason"]


# --- transports, --check -----------------------------------------------------------------


def test_fleet_info_is_advertised_and_answers_identically_over_stdio_and_http(
    tmp_path: Path,
) -> None:
    pytest.importorskip("mcp", reason="transport parity drives the optional mcp extra")
    httpx = pytest.importorskip(
        "httpx", reason="transport parity drives the optional mcp extra (httpx client)"
    )
    from mcp import ClientSession
    from mcp.client import streamable_http as streamable_http_mod
    from mcp.shared.memory import create_connected_server_and_client_session

    from hermes_fleetwatch.mcp_server import server as server_mod

    cfg = _cfg(tmp_path)
    server = server_mod.build_server(cfg, tmp_root=tmp_path / "scratch")

    async def go() -> dict[str, Any]:
        async with create_connected_server_and_client_session(server._mcp_server) as session:
            listed = await session.list_tools()
            result = await session.call_tool("fleet_info", {})
            text = "".join(getattr(item, "text", "") or "" for item in result.content)
            return {
                "names": [tool.name for tool in listed.tools],
                "document": json.loads(text),
            }

    stdio = asyncio.run(go())
    assert stdio["names"][-1] == "fleet_info"
    assert stdio["document"]["signal"] == "fleetwatch.info"

    http_server = server_mod.build_server(cfg, host="127.0.0.1", port=8765)
    app = http_server.streamable_http_app()

    open_stream = streamable_http_mod.streamablehttp_client

    def factory(*_args: Any, **_kwargs: Any) -> Any:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765"
        )

    async def over_http() -> dict[str, Any]:
        async with http_server.session_manager.run():
            async with open_stream("http://127.0.0.1:8765/mcp", httpx_client_factory=factory) as (
                read,
                write,
                _,
            ):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    result = await session.call_tool("fleet_info", {})
                    text = "".join(getattr(item, "text", "") or "" for item in result.content)
                    return json.loads(text)

    http_document = asyncio.run(over_http())
    assert http_document["value"] == stdio["document"]["value"]
    assert http_document["signal"] == stdio["document"]["signal"]


def test_check_mode_lists_the_new_tool(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """``--check`` on a synthetic config: rc 0 and all 18 tools, ``fleet_info`` last."""
    pytest.importorskip("mcp", reason="--check builds the MCP server (optional mcp extra)")

    from hermes_fleetwatch.mcp_server import server as server_mod

    home = build_qa_home(tmp_path / "qa")
    config_path = write_qa_config(tmp_path / "fleetwatch-check.json", qa_mapping(home))
    code = server_mod.main(
        ["--check", "--config", str(config_path), "--transport", "stdio"], environ=os.environ
    )
    assert code == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["transport"] == "stdio"
    assert summary["tools"] == list(tools_mod.TOOL_NAMES)
    assert len(summary["tools"]) == 18
    assert summary["tools"][-1] == "fleet_info"


# --- hostile environments (review round 1) ---------------------------------------------


def test_inherited_git_dir_env_cannot_donate_a_commit(tmp_path: Path) -> None:
    """Review F35-1: ``git`` honours inherited ``GIT_DIR``/``GIT_WORK_TREE`` over ``-C``.

    A server launched from a git hook or build shell must still report the commit of
    the tree its own code was imported from — never the environment's repository.
    """
    repo = _make_repo(tmp_path)
    own = _git(repo, "rev-parse", "HEAD")

    hostile = tmp_path / "hostile"
    hostile.mkdir()
    _git(hostile, "init", "-q", "-b", "main")
    _git(hostile, "config", "user.email", "fm35@example.invalid")
    _git(hostile, "config", "user.name", "fm35 test")
    _git(hostile, "commit", "-q", "--allow-empty", "-m", "hostile")
    hostile_sha = _git(hostile, "rev-parse", "HEAD")
    assert hostile_sha != own

    child = _spawn(
        repo,
        tmp_path / "home-env",
        repo,
        extra_env={"GIT_DIR": str(hostile / ".git"), "GIT_WORK_TREE": str(hostile)},
    )
    try:
        document = _read(child)
    finally:
        _stop(child)

    assert document["value"]["build_kind"] == "git"
    assert document["value"]["commit_sha"] == own
    assert document["value"]["commit_sha"] != hostile_sha


def test_site_packages_copy_without_metadata_never_consults_surrounding_repo(
    tmp_path: Path,
) -> None:
    """Review F35-2: an installed-layout copy is classified from its *location*.

    A hand-copied package under ``site-packages`` (no dist-info) inside an unrelated
    git checkout must report ``unknown``/``wheel`` with a null commit — the enclosing
    repository's HEAD says nothing about the code that was loaded.
    """
    outer = tmp_path / "outer"
    outer.mkdir()
    _git(outer, "init", "-q", "-b", "main")
    _git(outer, "config", "user.email", "fm35@example.invalid")
    _git(outer, "config", "user.name", "fm35 test")
    (outer / "README.md").write_text("outer\n", encoding="utf-8")
    _git(outer, "add", "README.md")
    _git(outer, "commit", "-q", "-m", "outer")
    outer_sha = _git(outer, "rev-parse", "HEAD")

    site = outer / ".venv" / "lib" / "python3.12" / "site-packages"
    site.mkdir(parents=True)
    _copy_package(site / "hermes_fleetwatch")

    child = _spawn(outer, tmp_path / "home-sp", outer, pythonpath=site)
    try:
        document = _read(child)
    finally:
        _stop(child)

    assert document["value"]["build_kind"] in {"unknown", "wheel"}
    assert document["value"]["commit_sha"] is None
    assert document["value"]["commit_sha"] != outer_sha
    # The interpreter's own distribution (editable or wheel of the repo) never covers
    # this tmp_path copy, so the loaded copy's static version must answer (round 2 INFO).
    assert document["value"]["version_source"] == "static"


def test_version_reports_the_loaded_copy_not_a_shadowed_distribution(tmp_path: Path) -> None:
    """Review F35-3: metadata of a *different* install must not override the loaded code."""
    shadow = tmp_path / "shadow"
    package_dir = _copy_package(shadow / "hermes_fleetwatch")
    init = package_dir / "__init__.py"
    text = init.read_text(encoding="utf-8")
    assert '"0.0.1"' in text
    init.write_text(text.replace("0.0.1", "9.9.9"), encoding="utf-8")

    child = _spawn(tmp_path, tmp_path / "home-shadow", tmp_path, pythonpath=shadow)
    try:
        document = _read(child)
    finally:
        _stop(child)

    assert document["value"]["fleetwatch_version"] == "9.9.9"
    assert document["value"]["version_source"] == "static"


# --- direct_url.json variants (review round 2, P1/P2) ----------------------------------


class _FakeDist:
    """Minimal stand-in for importlib.metadata.Distribution for the layout test."""

    def __init__(self, raw: str | None, located: Path) -> None:
        self._raw = raw
        self._located = located

    def read_text(self, name: str) -> str | None:
        assert name == "direct_url.json"
        return self._raw

    def locate_file(self, rel: str) -> str:
        assert rel == "hermes_fleetwatch"
        return str(self._located)


def _site_dir(tmp_path: Path) -> Path:
    return tmp_path / "env" / "lib" / "python3.12" / "site-packages" / "hermes_fleetwatch"


def test_local_wheel_install_direct_url_still_describes_the_loaded_copy(tmp_path: Path) -> None:
    """Review P1: ``archive_info``/plain ``dir_info`` are NOT editables (PEP 610).

    ``pip install dist/x.whl`` or ``pip install .`` write ``direct_url.json`` for the
    provenance record even though the package was *laid out* under site-packages. The
    layout test must vouch for those copies; only ``dir_info.editable`` may switch to
    the ancestor check.
    """
    loaded = _site_dir(tmp_path)
    archive = _FakeDist(
        json.dumps(
            {
                "url": "file:///tmp/host/dist/hermes_fleetwatch-0.0.1-py3-none-any.whl",
                "archive_info": {"hashes": {"sha256": "0" * 64}},
            }
        ),
        loaded,
    )
    assert identity._dist_describes(archive, loaded) is True

    plain_dir = _FakeDist(
        json.dumps({"url": "file:///tmp/host/proj", "dir_info": {}}),
        loaded,
    )
    assert identity._dist_describes(plain_dir, loaded) is True

    vcs = _FakeDist(
        json.dumps(
            {
                "url": "git+https://example.invalid/fw.git@v1",
                "vcs_info": {"commit_id": "0" * 40, "requested": "main"},
            }
        ),
        loaded,
    )
    assert identity._dist_describes(vcs, loaded) is True


def test_editable_direct_url_vouches_only_within_its_root(tmp_path: Path) -> None:
    """``dir_info.editable`` vouches for trees under the recorded root — and nothing else."""
    project = tmp_path / "proj"
    loaded = project / "src" / "hermes_fleetwatch"
    editable = _FakeDist(
        json.dumps({"url": (project).as_uri(), "dir_info": {"editable": True}}),
        tmp_path / "env" / "lib" / "python3.12" / "site-packages" / "hermes_fleetwatch",
    )
    assert identity._dist_describes(editable, loaded) is True

    shadow = _FakeDist(
        json.dumps({"url": (tmp_path / "elsewhere").as_uri(), "dir_info": {"editable": True}}),
        tmp_path / "env" / "lib" / "python3.12" / "site-packages" / "hermes_fleetwatch",
    )
    assert identity._dist_describes(shadow, loaded) is False


def test_editable_file_url_with_percent_escapes_is_decoded(tmp_path: Path) -> None:
    """Review P2: ``file:///…/My%20Project/`` must vouch for ``…/My Project/…``."""
    project = tmp_path / "My Project"
    project.mkdir()
    loaded = project / "src" / "hermes_fleetwatch"
    editable = _FakeDist(
        json.dumps({"url": project.as_uri(), "dir_info": {"editable": True}}),
        loaded,  # locate_file of an editable points at a non-existent venv path normally
    )
    assert identity._dist_describes(editable, loaded) is True


def test_reason_is_clipped_at_a_word_boundary(tmp_path: Path, monkeypatch) -> None:
    """Review P2: the 160-char budget must not cut the free-text reason mid-word."""
    long_reason = "git metadata unavailable because the tree failed inspection " * 5
    fake = replace(
        identity.identity(),
        version="0.0.1",
        version_source="metadata",
        build_kind="unknown",
        commit_sha=None,
        dirty=False,
        reason=long_reason,
    )
    monkeypatch.setattr(identity, "identity", lambda: fake)
    document = tools_mod.fleet_info_document(_cfg(tmp_path))
    clipped = document["value"]["build_reason"]
    assert 0 < len(clipped) <= tools_mod._FLEET_INFO_REASON_CHARS
    assert clipped != long_reason
    assert long_reason[len(clipped)] == " "  # cut landed on whitespace, not inside a word
    # F35R3-1: the envelope reason shares the same budget — it must clip identically, not mid-word.
    envelope_reason = document["reason"]
    assert envelope_reason == clipped
    assert long_reason[len(envelope_reason)] == " "
