"""§5.7 N3 signal collection through injectable seams (no rule verdicts)."""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace

from hermes_fleetwatch.core import dispatch_guard
from hermes_fleetwatch.core.config import Config
from hermes_fleetwatch.core.dispatch_guard import (
    _auto_envelope,
    collect_dispatch_config,
    collect_dispatch_guard,
    parse_kanban_block,
    parse_ps_env,
)
from tests.fixtures import BASE_TS


def _collect(home: Path, tmp_path: Path, **kwargs):
    # The fixture rows are pinned around ``BASE_TS``; "now" defaults to the wall clock,
    # which is right for liveness checks but drifts out of the 24h auto-decompose window
    # within a day of the fixture epoch. Those callers pass an explicit ``now``.
    now = kwargs.pop("now", None)
    return collect_dispatch_guard(
        home,
        Config.from_mapping({"homes": [str(home)], "boards": {"include": ["*"]}}),
        now=int(time.time()) if now is None else int(now),
        tmp_root=tmp_path / "s",
        **kwargs,
    )


PS_OUTPUT = (
    "  4242 01:02:03 /usr/bin/python -m worker HERMES_KANBAN_BOARD=alpha PATH=/x\n"
    "  4343 00:01 /bin/zsh -c HERMES_KANBAN_BOARD=unknownboard\n"
    "  4444 00:00 /usr/bin/tail -f log\n"
)


def test_claim_without_assign_evidence(home: Path, tmp_path: Path) -> None:
    guard = _collect(home, tmp_path)
    value = guard["claim_without_assign"]["value"]
    assert value["count"] == len(value["evidence"]) == 2
    assert {row["board"] for row in value["evidence"]} == {"default", "alpha"}
    for row in value["evidence"]:
        assert row["node"] is None
        assert isinstance(row["run_id"], int)
        assert row["ts"] > 0


def test_claim_evidence_shape(home: Path, tmp_path: Path) -> None:
    guard = _collect(home, tmp_path)
    assert set(guard["claim_without_assign"]["value"]["evidence"][0]) == {
        "node",
        "board",
        "task_id",
        "ts",
        "run_id",
        "status",
    }


def test_auto_decompose_count_and_ids(home: Path, tmp_path: Path) -> None:
    guard = _collect(home, tmp_path, now=BASE_TS + 60)
    value = guard["auto_decompose"]["value"]
    assert value["count"] == 1
    assert value["first_20"][0]["task_id"] == "t_a2"
    assert "parent_refs" in value["first_20"][0]


def test_auto_decompose_since_window(home: Path, tmp_path: Path) -> None:
    guard = _collect(home, tmp_path, since_s=1)
    assert guard["auto_decompose"]["value"]["count"] == 0


def test_worker_processes_are_board_claims(home: Path, tmp_path: Path) -> None:
    """RV-M1 R-B3-4: board claims are the authority, and liveness is probed per pid."""
    guard = _collect(home, tmp_path, pid_alive=lambda pid: pid == 111)
    env = guard["worker_processes"]
    assert env["state"] == "ok"
    rows = {row["task_id"]: row for row in env["value"]["workers"]}
    assert set(rows) == {"t_a1"}
    alpha = rows["t_a1"]
    assert alpha["pid"] == 111
    assert alpha["board"] == "default"
    assert alpha["alive"] is True
    assert isinstance(alpha["last_heartbeat_at"], int)
    assert env["value"]["dead"] == []
    assert env["value"]["known_boards"] == ["alpha", "default"]


def test_worker_claims_without_pid_have_unknown_liveness(home: Path, tmp_path: Path) -> None:
    """A claim_lock with no worker_pid is evidence, but liveness stays unknown (None)."""
    guard = _collect(home, tmp_path, pid_alive=lambda pid: False)
    for row in guard["worker_processes"]["value"]["workers"]:
        assert row["alive"] is (False if row["pid"] else None)


def test_worker_env_on_darwin_is_platform_unsupported(
    monkeypatch, home: Path, tmp_path: Path
) -> None:
    """A dead env channel must never look like a healthy zero-worker host."""
    import hermes_fleetwatch.core.dispatch_guard as guard_mod

    monkeypatch.setattr(guard_mod.sys, "platform", "darwin")
    guard = _collect(home, tmp_path, run=lambda argv: (0, PS_OUTPUT))
    env = guard["worker_env"]
    assert env["state"] == "unknown"
    assert env["code"] == "E_PLATFORM_UNSUPPORTED"
    assert env["state"] != "empty"
    assert "board-claim probes are authoritative" in env["reason"]


def test_worker_env_linux_scan_failure_is_reported(monkeypatch, home: Path, tmp_path: Path) -> None:
    import hermes_fleetwatch.core.dispatch_guard as guard_mod

    monkeypatch.setattr(guard_mod.sys, "platform", "linux")
    guard = _collect(home, tmp_path, run=lambda argv: (1, ""))
    env = guard["worker_env"]
    assert env["state"] == "unknown"
    assert env["code"] == "E_PARSE"
    assert "ps exited 1" in env["reason"]


PS_CLAIM_OUTPUT = "  111 02:00:00 /usr/bin/python -m worker HERMES_KANBAN_BOARD=alpha\n"


def test_worker_env_enriches_claims_by_pid(monkeypatch, home: Path, tmp_path: Path) -> None:
    import hermes_fleetwatch.core.dispatch_guard as guard_mod

    monkeypatch.setattr(guard_mod.sys, "platform", "linux")
    guard = _collect(home, tmp_path, run=lambda argv: (0, PS_CLAIM_OUTPUT))
    env = guard["worker_env"]
    assert env["state"] == "ok"
    assert env["value"]["enriched"] == 1
    alpha = [row for row in guard["worker_processes"]["value"]["workers"] if row["pid"] == 111][0]
    assert alpha["command_name"] == "python"
    assert alpha["age_s"] == 7200
    assert "HERMES_KANBAN_BOARD" not in str(alpha)


def test_worker_env_ps_seam_beats_platform(monkeypatch) -> None:
    import hermes_fleetwatch.core.dispatch_guard as guard_mod

    monkeypatch.setattr(guard_mod.sys, "platform", "linux")
    processes, error, source = guard_mod._scan_process_table(lambda argv: (0, PS_OUTPUT))
    assert error is None
    assert source == "ps -axeww"
    assert [row["board"] for row in processes] == ["alpha", "unknownboard"]


def test_parse_ps_env_redacts_command(home: Path, tmp_path: Path) -> None:
    rows = parse_ps_env(PS_OUTPUT)
    assert [row["pid"] for row in rows] == [4242, 4343]
    assert rows[0]["command_name"] == "python"
    assert "PATH=" not in str(rows)


SENTINEL_PS = (
    "  111 02:00:00 /usr/bin/python -m worker HERMES_KANBAN_BOARD=alpha "
    "OPENAI_API_KEY=sk-live-TESTONLY-abcdef XOXB=xoxb-123456789 PASSWORD=hunter2\n"
    "  222 03:00:00 /bin/sh -c 'echo sk-other-TESTONLY' XOXB=xoxb-987654321\n"
)


def test_env_scan_never_leaks_secrets(monkeypatch, home: Path, tmp_path: Path) -> None:
    """RV-M1 R-B3-4: the env channel reports a board + command name, never a dump."""
    import hermes_fleetwatch.core.dispatch_guard as guard_mod

    monkeypatch.setattr(guard_mod.sys, "platform", "linux")
    guard = _collect(home, tmp_path, run=lambda argv: (0, SENTINEL_PS))
    blob = json.dumps(guard)
    for sentinel in (
        "sk-live-TESTONLY-abcdef",
        "xoxb-123456789",
        "hunter2",
        "OPENAI_API_KEY",
        "PASSWORD=",
        "sk-other-TESTONLY",
        "xoxb-987654321",
    ):
        assert sentinel not in blob
    processes = guard["worker_env"]["value"]["processes"]
    # Only processes that bind a board are reported at all; argv is never copied.
    assert [row["board"] for row in processes] == ["alpha"]
    assert [row["command_name"] for row in processes] == ["python"]


def test_config_drift_reads_only_kanban_block(home: Path, tmp_path: Path) -> None:
    guard = _collect(home, tmp_path)
    value = guard["config_drift"]["value"]
    assert value["exists"] is True
    assert value["file_values"] == {
        "auto_decompose": True,
        "dispatch_in_gateway": False,
        "dispatch_interval_seconds": 60,
        "failure_limit": 2,
    }
    assert "this_section" not in str(value)


def test_parse_kanban_block_collects_retention_key(tmp_path: Path) -> None:
    # [RV-M2 M2e] the retention key rides along in collection but is never drift-judged.
    config = tmp_path / "config.yaml"
    config.write_text(
        "kanban:\n  auto_decompose: true\n  done_sub_retention_days: 14\n",
        encoding="utf-8",
    )
    values, error, absent = parse_kanban_block(config)
    assert error is None
    assert absent is False
    assert values == {"auto_decompose": True, "done_sub_retention_days": 14}


def test_parse_kanban_block_refuses_other_sections(tmp_path: Path) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(
        "kanban:\n  auto_decompose: true\ngateway:\n  auto_decompose: false\n",
        encoding="utf-8",
    )
    values, error, absent = parse_kanban_block(config)
    assert error is None and absent is False
    assert values == {"auto_decompose": True}


def test_parse_kanban_block_absent(tmp_path: Path) -> None:
    config = tmp_path / "config.yaml"
    config.write_text("gateway:\n  auto_decompose: true\n", encoding="utf-8")
    assert parse_kanban_block(config) == ({}, None, True)


def test_config_absent_is_empty(tmp_path: Path) -> None:
    env = collect_dispatch_config(tmp_path / "config.yaml", read_at=int(time.time()))
    assert env["state"] == "empty"
    assert env["value"]["exists"] is False
    assert env["value"]["missing_keys"] == [
        "auto_decompose",
        "dispatch_in_gateway",
        "dispatch_interval_seconds",
        "failure_limit",
    ]


def test_config_unreadable_is_unreachable(tmp_path: Path) -> None:
    import os

    config = tmp_path / "config.yaml"
    config.write_text("kanban:\n  auto_decompose: true\n", encoding="utf-8")
    config.chmod(0o000)
    if os.access(config, os.R_OK):  # root bypasses mode bits
        return
    env = collect_dispatch_config(config, read_at=int(time.time()))
    assert env["state"] == "unreachable"
    assert env["code"] == "E_AUTH_DENIED"
    assert "unreadable" in env["reason"]


def test_effective_values_come_from_injected_getter(home: Path, tmp_path: Path) -> None:
    guard = _collect(home, tmp_path, get_config=lambda: {"kanban": {"auto_decompose": False}})
    value = guard["config_drift"]["value"]
    assert value["effective_values"] == {"auto_decompose": False}
    assert value["effective_error"] is None


def test_getter_failure_is_captured(home: Path, tmp_path: Path) -> None:
    def boom() -> dict:
        raise RuntimeError("plugin api unavailable")

    guard = _collect(home, tmp_path, get_config=boom)
    assert "plugin api unavailable" in guard["config_drift"]["value"]["effective_error"]


def test_auto_decompose_rows_carry_parent_titles(home: Path, tmp_path: Path) -> None:
    value = _collect(home, tmp_path, now=BASE_TS + 60)["auto_decompose"]["value"]
    assert "parent_titles" in value["first_20"][0]
    assert value["exempted"] == 0
    assert value["effective_count"] == value["count"] == 1


def test_auto_decompose_owner_marker_exempts_children() -> None:
    rows = [
        {"task_id": "c1", "board": "alpha", "parent_titles": ["Split #auto-decompose:allowed"]},
        {"task_id": "c2", "board": "alpha", "parent_titles": ["Ordinary parent"]},
        {"task_id": "c3", "board": "alpha", "parent_titles": []},
    ]
    value = _auto_envelope(rows, [], 1000)["value"]
    assert value["count"] == 3
    assert value["exempted"] == 1
    assert value["effective_count"] == 2


def test_truncated_events_make_claims_insufficient(home: Path, tmp_path: Path, monkeypatch) -> None:
    """A partial task_events history must not report ok/empty claims (DESIGN §3.2)."""

    def fake_read_board(board, **_kwargs):
        return SimpleNamespace(
            tasks={
                "state": "ok",
                "value": {"rows": [], "total": 0, "limit": 20_000, "truncated": False},
            },
            events={
                "state": "ok",
                "value": {"rows": [], "total": 40_000, "limit": 20_000, "truncated": True},
            },
        )

    monkeypatch.setattr(dispatch_guard, "read_board", fake_read_board)
    guard = _collect(home, tmp_path)
    env = guard["claim_without_assign"]
    assert env["state"] == "stale"
    assert env["code"] == "E_STALE_BUDGET"
    assert "truncated" in env["reason"]
    assert env["value"]["truncated"] is True
