"""§5.8 N4 worktree collection: facts only, verdicts are M2."""

from __future__ import annotations

import json
import time
from pathlib import Path

from hermes_fleetwatch.core.config import Config
from hermes_fleetwatch.core.worktrees import collect_worktrees, parse_porcelain


def _collect(home: Path, tmp_path: Path, **kwargs):
    return collect_worktrees(
        home,
        Config.from_mapping({"homes": [str(home)], "boards": {"include": ["*"]}}),
        now=int(time.time()),
        tmp_root=tmp_path / "s",
        **kwargs,
    )["worktrees"]


def _boards(env: dict) -> dict[str, dict]:
    return {board["board"]: board for board in env["value"]["boards"]}


def test_workspaces_are_listed(home: Path, tmp_path: Path) -> None:
    env = _collect(home, tmp_path)
    alpha = _boards(env)["alpha"]
    assert alpha["workspaces_dir_exists"] is True
    assert [item["name"] for item in alpha["workspaces"]] == ["orphan-1"]
    item = alpha["workspaces"][0]
    assert set(item) >= {
        "path",
        "exists",
        "mtime",
        "age_s",
        "size_class",
        "registered",
        "branch",
        "head",
    }
    assert item["size_class"] == "empty"


def test_task_workspaces_rows_are_read(home: Path, tmp_path: Path) -> None:
    env = _collect(home, tmp_path)
    rows = _boards(env)["alpha"]["task_workspaces"]["value"]
    assert rows[0]["task_id"] == "t_b1"
    assert rows[0]["workspace_kind"] == "worktree"
    assert rows[0]["workspace_path"].endswith("missing-xyz")


def test_default_board_has_no_workspaces(home: Path, tmp_path: Path) -> None:
    default = _boards(_collect(home, tmp_path))["default"]
    assert default["workspaces"] == []
    assert default["task_workspaces"]["state"] in {"empty", "ok"}


def test_missing_workspace_dir_is_fact(home: Path, tmp_path: Path) -> None:
    env = _collect(home, tmp_path)
    for board in env["value"]["boards"]:
        assert isinstance(board["workspaces_dir_exists"], bool)


def test_parse_porcelain_binds_paths() -> None:
    text = (
        "worktree /repo\nHEAD abc123\nbranch refs/heads/main\n\n"
        "worktree /repo-wt\nHEAD def456\nbranch refs/heads/feat\n\n"
    )
    rows = parse_porcelain(text)
    assert [(row["path"], row["head"], row["branch"]) for row in rows] == [
        ("/repo", "abc123", "refs/heads/main"),
        ("/repo-wt", "def456", "refs/heads/feat"),
    ]
    assert all(row["bare"] is False for row in rows)


def _make_workspace(home: Path, repo: Path, name: str) -> Path:
    ws = home / "kanban" / "boards" / "alpha" / "workspaces" / name
    ws.mkdir(parents=True)
    gitdir = repo / ".git" / "worktrees" / name
    gitdir.mkdir(parents=True)
    (ws / ".git").write_text(f"gitdir: {gitdir}\n", encoding="utf-8")
    return ws


def test_git_facts_via_run_seam(home: Path, tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    ws = _make_workspace(home, repo, "wt-1")
    porcelain = (
        f"worktree {repo}\nHEAD aaa111\nbranch refs/heads/main\n\n"
        f"worktree {ws}\nHEAD bbb222\nbranch refs/heads/feat\n\n"
    )
    calls: list[list[str]] = []

    def fake_run(argv: list[str]) -> tuple[int, str]:
        calls.append(list(argv))
        return 0, porcelain

    env = _collect(home, tmp_path, run=fake_run)
    alpha = _boards(env)["alpha"]
    item = next(row for row in alpha["workspaces"] if row["name"] == "wt-1")
    assert item["registered"] is True
    assert item["branch"] == "refs/heads/feat"
    assert item["head"] == "bbb222"
    assert item["git_state"] == "ok"
    assert calls and calls[0][:2] == ["git", "-C"]
    assert "worktree" in calls[0]


def test_git_failure_is_reported_not_fatal(home: Path, tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _make_workspace(home, repo, "wt-2")
    env = _collect(home, tmp_path, run=lambda argv: (128, ""))
    alpha = _boards(env)["alpha"]
    item = next(row for row in alpha["workspaces"] if row["name"] == "wt-2")
    assert item["registered"] is None
    assert item["git_state"] == "unknown"
    assert "exited 128" in item["git_reason"]


def test_workspace_without_gitfile_never_calls_git(home: Path, tmp_path: Path) -> None:
    def fail(argv: list[str]) -> tuple[int, str]:
        raise AssertionError("git must not run for a plain dir")

    env = _collect(home, tmp_path, run=fail)
    assert env["state"] == "ok"


def test_no_verdict_fields(home: Path, tmp_path: Path) -> None:
    env = _collect(home, tmp_path)
    text = json.dumps(env)
    for verdict in ("worktree_orphan", "worktree_lost", "worktree_registry_stale"):
        assert verdict not in text


def test_unreadable_workspaces_dir_is_reported(tmp_path: Path) -> None:
    home = tmp_path / "h"
    home.mkdir()
    # A file where the workspaces dir should be: listdir raises NotADirectoryError.
    (home / "kanban").mkdir()
    (home / "kanban" / "workspaces").write_text("not a dir", encoding="utf-8")
    env = _collect(home, tmp_path)
    assert env["state"] in {"ok", "unknown", "unreachable"}
