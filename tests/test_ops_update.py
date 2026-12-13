"""M3.3 ops update script: plan order, safety gates, journal, rollback, redaction.

The script runs as a subprocess exactly as an operator would run it. ``uv`` is a PATH shim
(no network, no real sync), ``git`` is a logging shim in front of the real binary, and every
checkout is a throwaway repository created in ``tmp_path``. No test touches this repository's
``ops/`` tree, ``~/.hermes``, or any real service.
"""

from __future__ import annotations

import base64
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "ops" / "update_fleetwatch.py"

PLAN_ORDER = [
    "record_pre_branch",
    "record_pre_sha",
    "check_clean",
    "git_pull_ff_only",
    "uv_sync_locked",
    "mcp_tool_validation",
    "tunnel_service_restart",
    "connectivity_check",
]

#: Synthetic, non-secret key material. It must reach the script RAW (through a command's
#: stderr) and must never appear in the journal or in the script's own output. The header
#: is assembled from parts so no file scanner mistakes this test fixture for key material.
PEM_DASHES = "-" * 5
PEM_HEADER = f"{PEM_DASHES}BEGIN OPENSSH PRIVATE KEY{PEM_DASHES}"
PEM_TRAILER = f"{PEM_DASHES}END OPENSSH PRIVATE KEY{PEM_DASHES}"
PEM_BODY = "b3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQAAAAAAAAABAAAAMwAAAAtzc2gtZWQyNTUxOQ"
PEM_BLOCK = "\n".join([PEM_HEADER, PEM_BODY, PEM_BODY, PEM_TRAILER])
#: A block truncated mid-body: BEGIN header plus partial base64, no END line. Evidence that
#: was cut off must not let key material survive, so this pins the fail-closed rule.
PEM_TRUNCATED = "\n".join([PEM_HEADER, PEM_BODY])
PEM_FRAGMENTS = (PEM_HEADER, PEM_TRAILER, PEM_BODY)

SECRET_MARKERS = ("sk-", "ghp_", "xoxb", "PRIVATE KEY")

FAKE_UV = r"""#!/usr/bin/env python3
import json
import os
import sys

TOOLS = [
    "fleet_snapshot",
    "fleet_findings",
    "fleet_status",
    "fleet_sessions",
    "fleet_session_messages",
    "fleet_session_search",
    "fleet_session_relations",
    "fleet_usage",
    "fleet_agents",
    "fleet_providers",
    "fleet_provider_limits",
    "fleet_boards",
    "fleet_tasks",
    "fleet_task_detail",
    "fleet_task_comments",
    "fleet_task_events",
    "fleet_workers",
    "fleet_info",
]

argv = sys.argv[1:]
log = os.environ.get("FAKE_UV_LOG")
if log:
    with open(log, "a", encoding="utf-8") as handle:
        handle.write(json.dumps({"argv": argv, "cwd": os.getcwd()}) + "\n")

mode = os.environ.get("FAKE_UV_MODE", "ok")

if argv and argv[0] == "sync":
    sys.exit(int(os.environ.get("FAKE_UV_SYNC_EXIT", "0")))

if "--check" in argv:
    if mode == "check_fail":
        print(
            "error: leaked sk-" + "a" * 24 + " ghp_" + "b" * 30 + " xoxb-" + "c" * 20,
            file=sys.stderr,
        )
        # Emitted RAW (never pre-redacted) so the script's scrubber has to mask it.
        dashes = "-" * 5
        body = "b3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQAAAAAAAAABAAAAMwAAAAtzc2gtZWQyNTUxOQ"
        print(dashes + "BEGIN OPENSSH PRIVATE KEY" + dashes, file=sys.stderr)
        print(body, file=sys.stderr)
        print(body, file=sys.stderr)
        print(dashes + "END OPENSSH PRIVATE KEY" + dashes, file=sys.stderr)
        sys.exit(1)
    tools = TOOLS[:-1] if mode == "check_short" else TOOLS
    print(json.dumps({"server": "hermes-fleetwatch", "tools": tools}))
    sys.exit(0)

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    try:
        message = json.loads(line)
    except json.JSONDecodeError:
        continue
    method = message.get("method")
    if method == "initialize":
        print(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": message["id"],
                    "result": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "fake", "version": "1"},
                    },
                }
            ),
            flush=True,
        )
    elif method == "tools/list":
        tools = TOOLS[:-1] if mode == "probe_fail" else TOOLS
        print(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": message["id"],
                    "result": {
                        "tools": [
                            {"name": name, "description": "x", "inputSchema": {"type": "object"}}
                            for name in tools
                        ]
                    },
                }
            ),
            flush=True,
        )
"""


@dataclass
class Workspace:
    root: Path
    remote: Path
    seed: Path
    home: Path
    config: Path
    journal: Path
    uv_log: Path
    git_log: Path
    launchctl_log: Path
    env: dict[str, str]


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], check=check, capture_output=True, text=True
    )


def _head(root: Path) -> str:
    return _git(root, "rev-parse", "HEAD").stdout.strip()


def _write_shim(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


def _journal(path: Path) -> list[dict[str, Any]]:
    return [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]


def _advance_remote(workspace: Workspace) -> str:
    (workspace.seed / "VERSION").write_text("v2\n", encoding="utf-8")
    _git(workspace.seed, "add", ".")
    _git(workspace.seed, "commit", "-m", "second")
    _git(workspace.seed, "push", "origin", "main")
    return _head(workspace.seed)


@pytest.fixture()
def workspace(tmp_path: Path) -> Workspace:
    home = tmp_path / "home"
    home.mkdir()
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(remote), "symbolic-ref", "HEAD", "refs/heads/main"],
        check=True,
        capture_output=True,
    )

    seed = tmp_path / "seed"
    seed.mkdir()
    subprocess.run(["git", "init", "-b", "main", str(seed)], check=True, capture_output=True)
    _git(seed, "config", "user.email", "ops@example.test")
    _git(seed, "config", "user.name", "Ops Test")
    (seed / "README.md").write_text("v1\n", encoding="utf-8")
    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "initial")
    _git(seed, "remote", "add", "origin", str(remote))
    _git(seed, "push", "-u", "origin", "main")

    # The checkout lives under the fake HOME so the journal's repo path must be redacted.
    root = home / "work" / "ops"
    root.parent.mkdir(parents=True)
    subprocess.run(["git", "clone", str(remote), str(root)], check=True, capture_output=True)
    _git(root, "config", "user.email", "ops@example.test")
    _git(root, "config", "user.name", "Ops Test")

    config = tmp_path / "config.json"
    hermes_home = home / "hermes"
    hermes_home.mkdir()
    config.write_text(
        json.dumps({"homes": [str(hermes_home)], "http": {"enabled": False}}),
        encoding="utf-8",
    )

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    uv_log = tmp_path / "uv.jsonl"
    git_log = tmp_path / "git.log"
    launchctl_log = tmp_path / "launchctl.log"
    real_git = shutil.which("git")
    assert real_git is not None

    _write_shim(bin_dir / "uv", FAKE_UV)
    _write_shim(
        bin_dir / "git",
        f'#!/bin/sh\nprintf "%s\\n" "$*" >> "$FAKE_GIT_LOG"\nexec "{real_git}" "$@"\n',
    )
    _write_shim(
        bin_dir / "launchctl",
        '#!/bin/sh\nprintf "%s\\n" "$*" >> "$FAKE_LAUNCHCTL_LOG"\nexit 0\n',
    )

    env = os.environ.copy()
    env.pop("FLEETWATCH_OWNER_APPROVED", None)
    env.update(
        {
            "HOME": str(home),
            "PATH": f"{bin_dir}{os.pathsep}{env.get('PATH', '')}",
            "FAKE_UV_LOG": str(uv_log),
            "FAKE_UV_MODE": "ok",
            "FAKE_GIT_LOG": str(git_log),
            "FAKE_LAUNCHCTL_LOG": str(launchctl_log),
        }
    )
    return Workspace(
        root=root,
        remote=remote,
        seed=seed,
        home=home,
        config=config,
        journal=root / "ops" / "update-log.jsonl",
        uv_log=uv_log,
        git_log=git_log,
        launchctl_log=launchctl_log,
        env=env,
    )


def _run(
    workspace: Workspace,
    *args: str,
    env_extra: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = dict(workspace.env)
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--ops",
            str(workspace.root),
            "--journal",
            str(workspace.journal),
            *args,
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


def _run_mode(
    workspace: Workspace,
    mode: str,
    *extra: str,
    env_extra: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return _run(
        workspace,
        mode,
        *extra,
        "--config",
        str(workspace.config),
        env_extra=env_extra,
    )


def test_expected_tools_match_the_package_contract() -> None:
    spec = importlib.util.spec_from_file_location("ops_update_fleetwatch", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(spec.name, None)

    from hermes_fleetwatch.mcp_server.tools import TOOL_NAMES

    assert tuple(module.EXPECTED_TOOLS) == TOOL_NAMES


def test_plan_prints_the_ordered_steps_and_has_no_side_effects(workspace: Workspace) -> None:
    result = _run(workspace, "--plan", "--json")

    assert result.returncode == 0, result.stderr
    document = json.loads(result.stdout)
    assert [step["name"] for step in document["steps"]] == PLAN_ORDER
    assert document["side_effects"] is False
    assert document["repo"] == "~/work/ops"
    assert not workspace.journal.exists()
    assert not workspace.uv_log.exists()
    # --plan may read HEAD (to show the branch), but must never change the checkout.
    for line in workspace.git_log.read_text(encoding="utf-8").splitlines():
        assert line.split()[2] in {"symbolic-ref", "rev-parse"}


def test_plan_is_the_default_mode(workspace: Workspace) -> None:
    result = _run(workspace)

    assert result.returncode == 0, result.stderr
    positions = [result.stdout.index(name) for name in PLAN_ORDER]
    assert positions == sorted(positions)


def test_dirty_checkout_aborts_before_pull_and_records_the_reason(workspace: Workspace) -> None:
    pre = _head(workspace.root)
    (workspace.root / "README.md").write_text("dirty\n", encoding="utf-8")

    result = _run_mode(workspace, "--run")

    assert result.returncode == 1
    entries = _journal(workspace.journal)
    assert len(entries) == 1
    entry = entries[0]
    assert entry["result"] == "aborted"
    assert entry["pre_sha"] == pre
    assert entry["pre_branch"] == "main"
    assert entry["post_sha"] == pre
    assert [step["name"] for step in entry["steps"]] == [
        "record_pre_branch",
        "record_pre_sha",
        "check_clean",
    ]
    assert entry["steps"][2]["status"] == "aborted"
    assert "dirty" in entry["steps"][2]["reason"].lower()
    assert _head(workspace.root) == pre
    assert not workspace.uv_log.exists()  # no sync, no pull-side work


def test_pull_is_ff_only_and_success_is_journalled_with_the_schema(
    workspace: Workspace,
) -> None:
    pre = _head(workspace.root)
    post = _advance_remote(workspace)

    result = _run_mode(workspace, "--run")

    assert result.returncode == 0, result.stderr + result.stdout
    assert _head(workspace.root) == post

    git_log = workspace.git_log.read_text(encoding="utf-8")
    assert "pull --ff-only" in git_log
    assert "fetch --force" not in git_log
    assert "reset --hard" not in git_log

    entry = _journal(workspace.journal)[0]
    assert entry["result"] == "ok"
    assert entry["pre_sha"] == pre
    assert entry["pre_branch"] == "main"
    assert entry["post_sha"] == post
    assert entry["repo"] == "~/work/ops"
    assert "rollback_sha" not in entry
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", entry["ts_utc"])
    assert [step["name"] for step in entry["steps"]] == PLAN_ORDER
    for step in entry["steps"]:
        assert isinstance(step["duration_ms"], int) and step["duration_ms"] >= 0
    assert entry["steps"][6]["status"] == "skipped"
    assert entry["steps"][7]["status"] == "skipped"

    journal_text = workspace.journal.read_text(encoding="utf-8")
    assert str(workspace.home) not in journal_text

    calls = [json.loads(line)["argv"] for line in workspace.uv_log.read_text().splitlines()]
    assert any(call[0] == "sync" and "--locked" in call and "mcp" in call for call in calls)
    assert any("--check" in call for call in calls)
    assert any("hermes-fleetwatch-mcp" in call and "--check" not in call for call in calls)


def test_a_diverged_branch_fails_the_pull_instead_of_merging(workspace: Workspace) -> None:
    (workspace.root / "LOCAL.md").write_text("local\n", encoding="utf-8")
    _git(workspace.root, "add", ".")
    _git(workspace.root, "commit", "-m", "local only")
    local_head = _head(workspace.root)
    _advance_remote(workspace)

    result = _run_mode(workspace, "--run")

    assert result.returncode == 1
    assert _head(workspace.root) == local_head
    entry = _journal(workspace.journal)[0]
    assert entry["result"] == "failed"
    statuses = {step["name"]: step["status"] for step in entry["steps"]}
    assert statuses["git_pull_ff_only"] == "failed"
    assert "rollback_checkout" not in statuses
    assert "reset --hard" not in workspace.git_log.read_text(encoding="utf-8")


def test_an_untracked_journal_does_not_abort_the_next_update(workspace: Workspace) -> None:
    first = _run_mode(workspace, "--run")
    assert first.returncode == 0, first.stderr + first.stdout
    assert workspace.journal.is_file()

    second = _run_mode(workspace, "--run")

    assert second.returncode == 0, second.stderr + second.stdout
    assert len(_journal(workspace.journal)) == 2


@pytest.mark.parametrize("failure_mode", ["check_fail", "probe_fail"])
def test_failed_mcp_validation_rolls_back_to_the_pre_update_sha(
    workspace: Workspace, failure_mode: str
) -> None:
    pre = _head(workspace.root)
    _advance_remote(workspace)

    result = _run_mode(workspace, "--run", env_extra={"FAKE_UV_MODE": failure_mode})

    assert result.returncode == 1
    assert _head(workspace.root) == pre
    git_log = workspace.git_log.read_text(encoding="utf-8")
    assert f"checkout {pre}" in git_log
    assert f"branch -f main {pre}" in git_log

    entry = _journal(workspace.journal)[0]
    assert entry["result"] == "rolled_back"
    assert entry["rollback_sha"] == pre
    assert entry["post_sha"] == pre
    statuses = {step["name"]: step["status"] for step in entry["steps"]}
    assert statuses["mcp_tool_validation"] == "failed"
    assert statuses["rollback_check_clean"] == "ok"
    assert statuses["rollback_checkout"] == "ok"
    assert statuses["rollback_branch_move"] == "ok"
    assert statuses["rollback_reattach"] == "ok"
    assert statuses["rollback_sync"] == "ok"
    # The branch is attached at pre_sha, so the environment is immediately re-updatable.
    assert (
        _git(workspace.root, "symbolic-ref", "--quiet", "--short", "HEAD").stdout.strip() == "main"
    )
    assert _git(workspace.root, "rev-parse", "main").stdout.strip() == pre


def test_restart_flag_alone_refuses_and_never_touches_launchctl(workspace: Workspace) -> None:
    result = _run_mode(workspace, "--run", "--restart-service")

    assert result.returncode == 0, result.stderr
    entry = _journal(workspace.journal)[0]
    step = next(step for step in entry["steps"] if step["name"] == "tunnel_service_restart")
    assert step["status"] == "refused"
    assert "FLEETWATCH_OWNER_APPROVED" in step["reason"]
    assert "launchctl kickstart" not in (result.stdout + result.stderr)
    assert not workspace.launchctl_log.exists()


def test_both_gates_print_the_exact_command_but_still_do_not_execute_it(
    workspace: Workspace,
) -> None:
    result = _run_mode(
        workspace,
        "--run",
        "--restart-service",
        env_extra={"FLEETWATCH_OWNER_APPROVED": "1"},
    )

    assert result.returncode == 0, result.stderr
    expected = f"launchctl kickstart -k gui/{os.getuid()}/sh.brew.tunnel-client"
    assert expected in result.stdout
    entry = _journal(workspace.journal)[0]
    step = next(step for step in entry["steps"] if step["name"] == "tunnel_service_restart")
    assert step["status"] == "approved"
    assert "printed only" in step["reason"]
    assert not workspace.launchctl_log.exists()


def test_the_journal_never_contains_credentials_from_a_crafted_failure(
    workspace: Workspace,
) -> None:
    result = _run_mode(workspace, "--run", env_extra={"FAKE_UV_MODE": "check_fail"})

    assert result.returncode == 1
    journal_text = workspace.journal.read_text(encoding="utf-8")
    assert str(workspace.home) not in journal_text
    # The raw failure text carried a complete synthetic PEM block; the shared redactor
    # must have replaced the whole block, not just part of it.
    assert "[REDACTED:PEM]" in journal_text
    assert "redacted" in journal_text.lower()
    for text in (journal_text, result.stdout, result.stderr):
        for marker in SECRET_MARKERS:
            assert marker not in text
        for fragment in PEM_FRAGMENTS:
            assert fragment not in text
    # The fixture really is raw key material: it reaches the shim's stderr unmodified.
    assert PEM_BODY in FAKE_UV and PEM_BLOCK.endswith(PEM_TRAILER)


def test_check_after_validates_the_stdio_tool_set(workspace: Workspace) -> None:
    result = _run_mode(workspace, "--check-after")

    assert result.returncode == 0, result.stderr
    assert "ok" in result.stdout
    assert not workspace.journal.exists()


def test_check_after_fails_when_the_probe_advertises_the_wrong_tools(
    workspace: Workspace,
) -> None:
    result = _run(workspace, "--check-after", "--config", str(workspace.config))
    assert result.returncode == 0

    result = _run_mode(workspace, "--check-after", env_extra={"FAKE_UV_MODE": "probe_fail"})

    assert result.returncode == 1
    assert "mismatch" in result.stdout.lower()


def test_rollback_mode_restores_an_explicit_sha(workspace: Workspace) -> None:
    pre = _head(workspace.root)
    _advance_remote(workspace)
    _git(workspace.root, "pull", "--ff-only")
    assert _head(workspace.root) != pre

    result = _run(workspace, "--rollback", "--sha", pre)

    assert result.returncode == 0, result.stderr
    assert _head(workspace.root) == pre
    entry = _journal(workspace.journal)[0]
    assert entry["result"] == "rolled_back"
    assert entry["rollback_sha"] == pre
    assert entry["pre_branch"] == "main"
    assert _git(workspace.root, "symbolic-ref", "-q", "HEAD").returncode == 0
    assert _git(workspace.root, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == "main"


def test_rollback_reattaches_the_branch_so_the_next_update_can_run(
    workspace: Workspace,
) -> None:
    pre = _head(workspace.root)
    _advance_remote(workspace)

    first = _run_mode(workspace, "--run")
    assert first.returncode == 0, first.stderr
    post = _head(workspace.root)
    assert post != pre

    rolled = _run(workspace, "--rollback")

    assert rolled.returncode == 0, rolled.stderr
    assert _head(workspace.root) == pre
    # Attached, not detached: the next --run can fast-forward again.
    assert _git(workspace.root, "symbolic-ref", "-q", "HEAD").returncode == 0
    assert _git(workspace.root, "symbolic-ref", "-q", "--short", "HEAD").stdout.strip() == "main"
    assert _git(workspace.root, "rev-parse", "main").stdout.strip() == pre

    again = _run_mode(workspace, "--run")

    assert again.returncode == 0, again.stderr
    assert _head(workspace.root) == post
    entries = _journal(workspace.journal)
    assert [entry["result"] for entry in entries] == ["ok", "rolled_back", "ok"]
    assert entries[1]["pre_sha"] == post
    assert entries[1]["pre_branch"] == "main"
    assert entries[1]["rollback_sha"] == pre
    assert entries[2]["pre_sha"] == pre
    assert entries[2]["post_sha"] == post


def test_rollback_aborts_on_a_dirty_tree_without_touching_files(workspace: Workspace) -> None:
    _advance_remote(workspace)
    assert _run_mode(workspace, "--run").returncode == 0
    post = _head(workspace.root)

    readme = workspace.root / "README.md"
    readme.write_text("local edit that must survive\n", encoding="utf-8")

    result = _run(workspace, "--rollback")

    assert result.returncode == 1
    assert readme.read_text(encoding="utf-8") == "local edit that must survive\n"
    assert _head(workspace.root) == post
    assert "dirty" in (result.stdout + result.stderr).lower()
    entry = _journal(workspace.journal)[-1]
    assert entry["result"] == "aborted"
    assert entry["steps"][0]["name"] == "rollback_check_clean"
    assert entry["steps"][0]["status"] == "aborted"
    assert [step["name"] for step in entry["steps"]] == ["rollback_check_clean"]
    for line in workspace.git_log.read_text(encoding="utf-8").splitlines():
        assert line.split()[2] != "checkout"


def test_run_refuses_a_detached_head_and_names_the_recovery_path(workspace: Workspace) -> None:
    pre = _head(workspace.root)
    _advance_remote(workspace)
    _git(workspace.root, "checkout", "--detach", pre)
    assert _git(workspace.root, "symbolic-ref", "-q", "HEAD", check=False).returncode != 0

    result = _run_mode(workspace, "--run")

    assert result.returncode == 1
    combined = result.stdout + result.stderr
    assert "detached" in combined.lower()
    assert "--rollback" in combined
    entry = _journal(workspace.journal)[0]
    assert entry["result"] == "failed"
    assert entry["pre_sha"] is None
    assert entry["pre_branch"] is None
    assert entry["steps"][0]["name"] == "record_pre_branch"
    assert entry["steps"][0]["status"] == "failed"
    assert not workspace.uv_log.exists()
    assert _head(workspace.root) == pre


def test_json_stdout_carries_only_the_document_in_every_mode(workspace: Workspace) -> None:
    plan = _run(workspace, "--plan", "--json")
    assert plan.returncode == 0, plan.stderr
    document = json.loads(plan.stdout)
    assert document["side_effects"] is False
    assert document["pre_branch"] == "main"
    assert "plan: " in plan.stderr

    _advance_remote(workspace)
    run = _run_mode(
        workspace,
        "--run",
        "--json",
        "--restart-service",
        env_extra={"FLEETWATCH_OWNER_APPROVED": "1"},
    )
    assert run.returncode == 0, run.stderr
    entry = json.loads(run.stdout)
    assert entry["result"] == "ok"
    assert "launchctl kickstart" in run.stderr
    assert "launchctl" not in run.stdout
    assert "update result: ok" in run.stderr

    check = _run_mode(workspace, "--check-after", "--json")
    assert check.returncode == 0, check.stderr
    assert json.loads(check.stdout)["result"] == "ok"
    assert "MCP tool validation: ok" in check.stderr

    rollback = _run(workspace, "--rollback", "--json")
    assert rollback.returncode == 0, rollback.stderr
    assert json.loads(rollback.stdout)["result"] == "rolled_back"
    assert "update result: rolled_back" in rollback.stderr


def test_rollback_and_run_never_reach_for_destructive_git(workspace: Workspace) -> None:
    _advance_remote(workspace)
    assert _run_mode(workspace, "--run").returncode == 0
    assert _run(workspace, "--rollback").returncode == 0
    assert _run_mode(workspace, "--run").returncode == 0

    argv_lines = [
        line.split()[2:] for line in workspace.git_log.read_text(encoding="utf-8").splitlines()
    ]
    for argv in argv_lines:
        assert argv[0] not in {"reset", "push", "clean", "stash", "rebase", "filter-branch"}
        assert "--force" not in argv
    # The pointer move that makes rollback re-attachable is the only "forced" thing used.
    assert any(argv[:2] == ["branch", "-f"] and argv[2] == "main" for argv in argv_lines)

    source = SCRIPT.read_text(encoding="utf-8")
    assert "--hard" not in source
    assert "git push" not in source


def _load_script_module() -> Any:
    """Import the script as a module so tests can call its internals directly."""
    spec = importlib.util.spec_from_file_location("ops_update_fleetwatch_fallback", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(spec.name, None)
    return module


def test_the_fallback_redactor_is_a_full_mirror_of_the_shared_redactor() -> None:
    """Pin the local fallback against ``core.redact.redact_text`` on every rule.

    The fallback runs only when the package cannot be imported (a copied script), so it must
    mask exactly what the shared redactor masks — not just PEM. Fixtures are assembled at
    runtime so no literal credential shape is committed.
    """
    from hermes_fleetwatch.core.redact import redact_text

    fallback = _load_script_module()._fallback_redact_text

    akia = "AKIA" + "ABCDEFGHIJKLMNOP"
    jwt = ".".join(["eyJ" + "a" * 12, "b" * 12, "c" * 12])
    basic = base64.b64encode(b"admin:pass").decode()  # contains "==" so the guard accepts it
    fixtures = [
        PEM_BLOCK,
        PEM_TRUNCATED,
        "sk-" + "a" * 24,
        "ghp_" + "b" * 30,
        "xoxb-" + "c" * 20,
        akia,
        jwt,
        "Authorization: Bearer " + "tok" + "0123456789",
        "Authorization: Basic " + basic,
        "https://alice:" + "s3cr3t" + "@example.test/repo.git",
        "password=" + "hunter2",
        '{"token": "abc123"}',
    ]
    prose = "plain basic authentication prose"  # the Basic guard must leave this alone

    for fixture in [*fixtures, prose]:
        assert fallback(fixture) == redact_text(fixture), fixture

    # ...and the mirror really redacts the shapes a PEM-only fallback would have leaked.
    for fixture in fixtures:
        assert fallback(fixture) != fixture, fixture
    assert fallback(prose) == prose

    # The truncated block is the only fixture that pins the fail-closed companion rule: a
    # BEGIN with no END masks through the end of the string, so a cut-off block cannot leak
    # its body. Deleting that rule keeps every other fixture green.
    for redactor in (redact_text, fallback):
        masked = redactor(PEM_TRUNCATED)
        assert masked == "[REDACTED:PEM]", masked
        assert PEM_BODY not in masked
        assert PEM_HEADER not in masked
        assert PEM_TRAILER not in PEM_TRUNCATED  # the fixture really has no END line

    combined_fallback = fallback("\n".join(fixtures))
    for secret in (akia, "s3cr3t", "hunter2", "abc123", jwt.split(".")[0]):
        assert secret not in combined_fallback, secret


def test_json_usage_errors_emit_one_document_and_keep_exit_2(workspace: Workspace) -> None:
    cases = {
        "missing --config": ["--run", "--json"],
        "--config not a file": [
            "--run",
            "--json",
            "--config",
            str(workspace.root / "no-such-config.json"),
        ],
        "--ops not a directory": [
            "--run",
            "--json",
            "--config",
            str(workspace.config),
            "--ops",
            str(workspace.config),  # a file, not a directory
        ],
    }
    for label, argv in cases.items():
        result = _run(workspace, *argv)
        assert result.returncode == 2, label
        document = json.loads(result.stdout)  # exactly one JSON document on stdout
        assert document["ok"] is False, label
        assert document["result"] == "usage_error", label
        assert document["error"]["code"] == "E_USAGE", label
        assert document["error"]["message"], label
        assert "error:" in result.stderr, label  # human usage banner still on stderr


def test_non_json_usage_errors_stay_on_stderr_with_empty_stdout(workspace: Workspace) -> None:
    result = _run(workspace, "--run")

    assert result.returncode == 2
    assert result.stdout == ""
    assert "--config" in result.stderr
    assert "E_USAGE" not in result.stderr
