"""Last-good worktree store and its snapshot wiring (DESIGN §5.8 [RV-M2 M2-M4])."""

from __future__ import annotations

from pathlib import Path

from hermes_fleetwatch.core import envelope
from hermes_fleetwatch.core.config import Config
from hermes_fleetwatch.core.lastgood import LAST_GOOD, LastGoodStore, capture_worktrees
from hermes_fleetwatch.core.snapshot import collect_local


def worktrees(rows: list[dict[str, object]], *, state: str = "ok") -> dict[str, object]:
    extra = {} if state in ("ok", "empty") else {"code": "E_NOT_FOUND"}
    return envelope(
        "worktrees.status", {"boards": rows, "board_count": len(rows)}, state=state, **extra
    )


def board(workspaces: list[dict[str, object]]) -> dict[str, object]:
    return {
        "board": "alpha",
        "workspaces_dir": "/ws",
        "workspaces_dir_exists": True,
        "workspaces": workspaces,
        "task_workspaces": envelope("worktrees.task_workspaces", {}, state="ok"),
        "repos": [],
    }


def test_unreadable_capture_is_not_stored() -> None:
    store = LastGoodStore()
    assert store.remember("h", worktrees([board([])], state="unreachable")) is False
    assert store.get("h") is None


def test_unreadable_poll_keeps_the_previous_capture() -> None:
    store = LastGoodStore()
    good = worktrees([board([{"name": "t1", "path": "/ws/t1", "exists": True}])])
    assert store.remember("h", good) is True
    assert store.remember("h", worktrees([board([])], state="unknown")) is False
    assert store.get("h") == {"worktrees": good}


def test_capture_requires_a_boards_list() -> None:
    assert capture_worktrees(envelope("worktrees.status", {"boards": "nope"}, state="ok")) is None
    assert capture_worktrees({"state": "ok", "value": {"boards": []}}) is not None


def test_store_is_bounded() -> None:
    store = LastGoodStore(max_entries=2)
    for index in range(3):
        store.remember(f"h{index}", worktrees([board([])]))
    assert len(store) == 2
    assert store.get("h0") is None


def _cfg(home: Path) -> Config:
    return Config.from_mapping({"homes": [str(home)], "boards": {"include": ["alpha"]}})


def _field(item: object, key: str) -> object:
    if isinstance(item, dict):
        return item.get(key)
    return getattr(item, key, None)


def _cleanup(snapshot: object) -> list[object]:
    findings = getattr(snapshot, "findings", [])
    return [item for item in findings if _field(item, "rule") == "worktree_abnormal_cleanup"]


def _cleanup_states(snapshot: object) -> list[str]:
    return [str(_field(item, "state") or "") for item in _cleanup(snapshot)]


def test_first_poll_without_history_is_insufficient(home: Path, tmp_path: Path) -> None:
    snapshot = collect_local(
        _cfg(home), tmp_root=tmp_path / "scratch", now=1_800_000_000, last_good=LastGoodStore()
    )
    states = _cleanup_states(snapshot)
    assert states and set(states) == {"insufficient_evidence"}


def test_second_poll_detects_a_dir_deleted_under_a_live_task(home: Path, tmp_path: Path) -> None:
    """The adapter holds the previous capture in-process and compares on the next poll."""

    store = LastGoodStore()
    workspace = home / "kanban" / "boards" / "alpha" / "workspaces" / "missing-xyz"
    workspace.mkdir(parents=True, exist_ok=True)

    # Poll 1 has no history: insufficient_evidence, never a vacuous ok (DESIGN §5.8).
    first = collect_local(
        _cfg(home), tmp_root=tmp_path / "scratch", now=1_800_000_000, last_good=store
    )
    assert len(store) == 1
    assert _cleanup_states(first) == ["insufficient_evidence"]

    # Poll 2 compares against poll 1 and sees a stable tree: ok.
    second = collect_local(
        _cfg(home), tmp_root=tmp_path / "scratch", now=1_800_000_030, last_good=store
    )
    assert _cleanup_states(second) == ["ok"]

    # Poll 3: the dir vanished while its owning task is still live: firing.
    workspace.rmdir()
    third = collect_local(
        _cfg(home), tmp_root=tmp_path / "scratch", now=1_800_000_060, last_good=store
    )
    cleanup = _cleanup(third)
    assert [str(_field(item, "state")) for item in cleanup] == ["firing"]
    assert "not terminal" in str(_field(cleanup[0], "reason"))


def test_module_singleton_exists() -> None:
    assert isinstance(LAST_GOOD, LastGoodStore)
