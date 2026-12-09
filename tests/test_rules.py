"""M2a rule-engine tests: N1–N4 detectors over §3.2 envelopes (DESIGN §5.4/5.7/5.8).

Every detector is a pure function over collected envelopes. These tests build the
smallest envelope sets that exercise each verdict, so a rule can be changed without a
synthetic Hermes home. ``tests/test_findings_cli.py`` covers the end-to-end path.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from hermes_fleetwatch.core.config import ThresholdsCfg
from hermes_fleetwatch.core.rules import (
    Finding,
    detect_n1,
    detect_n2,
    detect_n3,
    detect_n4,
    suppress_duplicate_liveness,
)
from hermes_fleetwatch.core.state import JOBS_LOCK_ACQUIRE_TIMEOUT_S

NOW = 1_800_000_000
TH = ThresholdsCfg()


def envelope(signal: str, value: Any, *, state: str = "ok", reason: str = "") -> dict[str, Any]:
    return {
        "signal": signal,
        "value": value,
        "source": "test",
        "read_at": NOW,
        "staleness_s": 0,
        "schema_version": 1,
        "state": state,
        "reason": reason,
        "code": None if state == "ok" else "E_PARSE",
    }


def task(task_id: str, status: str = "running", **extra: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": task_id,
        "status": status,
        "assignee": None,
        "workspace_kind": "worktree",
        "workspace_path": None,
        "claim_lock": None,
        "claim_expires": None,
        "worker_pid": None,
        "last_heartbeat_at": None,
        "block_kind": None,
    }
    row.update(extra)
    return row


def board(
    rows: list[dict[str, Any]],
    *,
    state: str = "ok",
    total: int | None = None,
    events: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    total = len(rows) if total is None else total
    event_rows = events or []
    return {
        "tasks": envelope(
            "kanban.tasks",
            {"rows": rows, "limit": 500, "total": total, "truncated": False},
            state=state,
        ),
        "events": envelope(
            "kanban.events",
            {"rows": event_rows, "total": len(event_rows), "truncated": False},
            state=state,
        ),
    }


def dispatch(workers: list[dict[str, Any]], *, state: str = "ok") -> dict[str, Any]:
    return {
        "worker_processes": envelope(
            "dispatch_guard.worker_processes",
            {
                "workers": workers,
                "count": len(workers),
                "dead": [worker for worker in workers if not worker["alive"]],
                "known_boards": sorted({str(worker["board"]) for worker in workers}),
                "board_failures": [],
            },
            state=state,
        ),
        "claim_without_assign": envelope(
            "dispatch_guard.claim_without_assign", {"evidence": [], "count": 0}, state=state
        ),
        "auto_decompose": envelope(
            "dispatch_guard.auto_decompose", {"count": 0, "first_20": []}, state=state
        ),
        "config_drift": envelope(
            "dispatch_guard.config_drift",
            {
                "path": "/home/config.yaml",
                "exists": True,
                "file_values": {
                    "auto_decompose": False,
                    "dispatch_in_gateway": False,
                    "dispatch_interval_seconds": 60,
                    "failure_limit": 2,
                },
                "effective_values": {"auto_decompose": False, "dispatch_in_gateway": False},
                "missing_keys": [],
                "effective_error": None,
                "note": "",
            },
            state=state,
        ),
    }


def worker(**extra: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "pid": 4242,
        "board": "default",
        "task_id": "t1",
        "alive": True,
        "claim_lock": "host:4242",
        "status": "running",
        "last_heartbeat_at": NOW - 10,
        "worker_started_at": "1|2",
        "node": None,
    }
    row.update(extra)
    return row


def goals(rows: list[dict[str, Any]], *, state: str = "ok") -> dict[str, Any]:
    return envelope("state.goals", {"rows": rows, "files": [], "count": len(rows)}, state=state)


def goal(**extra: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "key": "goal:s1",
        "session_id": "s1",
        "profile": "maint",
        "status": "running",
        "last_turn_at": NOW - 10,
        "last_turn_age_s": 10,
        "last_verdict": "continue",
        "waiting_until": None,
        "waiting_until_age_s": None,
        "waiting_since": None,
        "waiting_reason": None,
        "turns_used": 1,
        "max_turns": 20,
        "parse_error": None,
    }
    row.update(extra)
    return row


def loops(rows: list[dict[str, Any]], *, state: str = "ok") -> dict[str, Any]:
    return envelope("state.loops", {"rows": rows, "files": [], "count": len(rows)}, state=state)


def loop(**extra: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "key": "loop:s1",
        "session_id": "s1",
        "profile": "maint",
        "status": "running",
        "next_due_at": NOW - 10,
        "next_due_age_s": 10,
        "last_tick_at": NOW - 10,
        "ticks_used": 1,
        "max_ticks": 5,
        "parse_error": None,
    }
    row.update(extra)
    return row


def cron(rows: list[dict[str, Any]]) -> dict[str, Any]:
    return envelope("state.cron", {"cron": rows, "count": len(rows), "profiles_scanned": len(rows)})


def cron_row(**extra: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "profile": "maint",
        "exists": True,
        "jobs": {"exists": True, "count": 0, "detail": [], "error": None},
        "ticker_heartbeat": {
            "exists": True,
            "content_age_s": 10,
            "writer_pid": 4242,
            "writer_alive": True,
        },
        "ticker_last_success": {"exists": True, "content_age_s": 10},
        "executions": {"total": 0, "counts": {}, "last_by_job": {}},
        "locks": {},
    }
    row.update(extra)
    return row


def worktrees(boards: list[dict[str, Any]], *, state: str = "ok") -> dict[str, Any]:
    return envelope("worktrees.status", {"boards": boards, "board_count": len(boards)}, state=state)


def tw_board(**extra: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "board": "default",
        "workspaces_dir": "/ws",
        "workspaces_dir_exists": True,
        "workspaces": [],
        "task_workspaces": envelope("worktrees.task_workspaces", []),
        "repos": [],
    }
    row.update(extra)
    return row


def firing(findings: list[Finding]) -> list[Finding]:
    return [item for item in findings if item.state == "firing"]


def by_rule(findings: list[Finding], rule: str) -> list[Finding]:
    return [item for item in findings if item.rule == rule]


# --- N1: unresponsive workers -------------------------------------------------------


def test_n1_healthy_worker_is_ok() -> None:
    found = detect_n1(
        node="n1",
        boards={"default": board([task("t1", worker_pid=4242)])},
        dispatch_guard=dispatch([worker()]),
        goals=goals([goal()]),
        thresholds=TH,
        now=NOW,
    )
    assert by_rule(found, "worker_stalled")[0].state == "ok"


def test_n1_stale_heartbeat_fires_at_boundary_plus_one() -> None:
    found = detect_n1(
        node="n1",
        boards={"default": board([task("t1")])},
        dispatch_guard=dispatch([worker(last_heartbeat_at=NOW - TH.heartbeat_stale_s - 1)]),
        goals=goals([]),
        thresholds=TH,
        now=NOW,
    )
    stale = by_rule(found, "worker_stalled")[0]
    assert stale.state == "firing"
    assert stale.severity == "error"
    assert stale.subject == "pid:4242"


def test_n1_heartbeat_exactly_at_threshold_is_ok() -> None:
    found = detect_n1(
        node="n1",
        boards={"default": board([task("t1")])},
        dispatch_guard=dispatch([worker(last_heartbeat_at=NOW - TH.heartbeat_stale_s)]),
        goals=goals([]),
        thresholds=TH,
        now=NOW,
    )
    assert by_rule(found, "worker_stalled")[0].state == "ok"


def test_n1_dead_pid_with_stale_heartbeat_fires() -> None:
    found = detect_n1(
        node="n1",
        boards={"default": board([task("t1")])},
        dispatch_guard=dispatch([worker(alive=False, last_heartbeat_at=NOW - 7200)]),
        goals=goals([]),
        thresholds=TH,
        now=NOW,
    )
    assert by_rule(found, "worker_stalled")[0].state == "firing"


def test_n1_missing_heartbeat_is_insufficient_not_ok() -> None:
    found = detect_n1(
        node="n1",
        boards={"default": board([task("t1")])},
        dispatch_guard=dispatch([worker(last_heartbeat_at=None)]),
        goals=goals([]),
        thresholds=TH,
        now=NOW,
    )
    assert by_rule(found, "worker_stalled")[0].state == "insufficient_evidence"


def test_n1_expired_claim_fires_even_when_pid_alive() -> None:
    found = detect_n1(
        node="n1",
        boards={"default": board([task("t1")])},
        dispatch_guard=dispatch([worker()]),
        goals=goals([]),
        thresholds=TH,
        now=NOW,
        task_rows={"default": [task("t1", claim_expires=NOW - 1)]},
    )
    expired = by_rule(found, "claim_expired")
    assert expired[0].state == "firing"
    assert expired[0].severity == "warning"


def test_n1_host_unreachable_suppresses_worker_to_insufficient() -> None:
    found = detect_n1(
        node="n1",
        boards={"default": board([task("t1")], state="unreachable")},
        dispatch_guard=dispatch([worker()]),
        goals=goals([], state="unreachable"),
        thresholds=TH,
        now=NOW,
    )
    stalled = by_rule(found, "worker_stalled")[0]
    assert stalled.state == "insufficient_evidence"
    assert all(item.state != "ok" for item in found)


def profile(name: str, *, ids: list[str] | None = None, age_s: int | None = 5000) -> dict[str, Any]:
    return {
        "name": name,
        "active_sessions": {
            "session_ids": list(ids or []),
            "age_s": age_s,
            "activity": "idle" if not ids else "busy",
            "error": None,
        },
    }


def profiles(rows: list[dict[str, Any]], *, state: str = "ok") -> dict[str, Any]:
    # Unit tests hand rules the bare envelope they consume; the production wrapper
    # ``{"profiles": envelope}`` is unwrapped once in the adapter and guarded by
    # tests/test_snapshot.py::test_m2c01_profile_rules_fire_through_the_production_adapter.
    return envelope("profiles.profiles", {"profiles": rows, "count": len(rows)}, state=state)


def test_n1_continuation_stalled_fires_when_session_inactive() -> None:
    found = detect_n1(
        node="n1",
        boards={"default": board([])},
        dispatch_guard=dispatch([]),
        goals=goals([goal(last_turn_age_s=1000)]),
        thresholds=TH,
        now=NOW,
        profiles=profiles([profile("maint", ids=[])]),
    )
    stalled = by_rule(found, "continuation_stalled")[0]
    assert stalled.state == "firing"
    assert stalled.severity == "error"


def test_n1_continuation_stalled_is_ok_when_session_active() -> None:
    found = detect_n1(
        node="n1",
        boards={"default": board([])},
        dispatch_guard=dispatch([]),
        goals=goals([goal(last_turn_age_s=1000)]),
        thresholds=TH,
        now=NOW,
        profiles=profiles([profile("maint", ids=["s1"])]),
    )
    assert by_rule(found, "continuation_stalled")[0].state == "ok"


def test_n1_continuation_stalled_is_insufficient_without_active_set() -> None:
    found = detect_n1(
        node="n1",
        boards={"default": board([])},
        dispatch_guard=dispatch([]),
        goals=goals([goal(last_turn_age_s=1000)]),
        thresholds=TH,
        now=NOW,
        profiles=profiles([]),
    )
    assert by_rule(found, "continuation_stalled")[0].state == "insufficient_evidence"


# --- N2: goal / loop / barrier / ticker deadlines -----------------------------------


def test_n2_goal_stall_899_is_ok() -> None:
    found = detect_n2(
        node="n1",
        goals=goals([goal(last_turn_age_s=899)]),
        loops=loops([]),
        cron=cron([]),
        thresholds=TH,
        now=NOW,
    )
    assert by_rule(found, "goal_stalled")[0].state == "ok"


def test_n2_goal_stall_901_fires() -> None:
    found = detect_n2(
        node="n1",
        goals=goals([goal(last_turn_age_s=901)]),
        loops=loops([]),
        cron=cron([]),
        thresholds=TH,
        now=NOW,
    )
    stalled = by_rule(found, "goal_stalled")[0]
    assert stalled.state == "firing"
    assert stalled.subject == "goal:s1"


def test_n2_inactive_goal_with_leftover_wait_age_is_not_a_barrier() -> None:
    # Live shape: state.py computes waiting_until_age_s=now when waiting_until is absent
    # on a paused/done goal. A finished goal is not a live wait barrier (DESIGN §5.4).
    goals = envelope(
        "state.goals",
        {
            "rows": [
                goal(
                    key="goal:paused", status="paused", waiting_until=0.0, waiting_until_age_s=NOW
                ),
                goal(key="goal:done", status="done", waiting_until=0.0, waiting_until_age_s=NOW),
            ]
        },
    )
    found = detect_n2(
        node="n1", goals=goals, loops=loops([]), cron=cron([]), thresholds=TH, now=NOW
    )
    assert not [item for item in found if item.state == "firing"]


def test_n2_active_goal_with_leftover_wait_age_is_not_a_barrier() -> None:
    goals = envelope(
        "state.goals",
        {
            "rows": [
                goal(
                    key="goal:active",
                    status="active",
                    last_turn_age_s=10,
                    waiting_until=0.0,
                    waiting_until_age_s=NOW,
                )
            ]
        },
    )
    found = detect_n2(
        node="n1", goals=goals, loops=loops([]), cron=cron([]), thresholds=TH, now=NOW
    )
    assert not [
        item for item in found if item.rule == "wait_barrier_expired" and item.state == "firing"
    ]


def test_n2_goal_without_last_turn_is_insufficient() -> None:
    found = detect_n2(
        node="n1",
        goals=goals([goal(last_turn_age_s=None)]),
        loops=loops([]),
        cron=cron([]),
        thresholds=TH,
        now=NOW,
    )
    assert by_rule(found, "goal_stalled")[0].state == "insufficient_evidence"


def test_n2_goal_envelope_unreachable_is_insufficient() -> None:
    found = detect_n2(
        node="n1",
        goals=goals([], state="unreachable"),
        loops=loops([]),
        cron=cron([]),
        thresholds=TH,
        now=NOW,
    )
    assert found[0].state == "insufficient_evidence"


def test_n2_barrier_expired_after_grace_fires_warning() -> None:
    found = detect_n2(
        node="n1",
        goals=goals([goal(status="waiting", waiting_until=NOW - 121, waiting_until_age_s=121)]),
        loops=loops([]),
        cron=cron([]),
        thresholds=TH,
        now=NOW,
    )
    barrier = by_rule(found, "wait_barrier_expired")[0]
    assert barrier.state == "firing"
    assert barrier.severity == "warning"


def test_n2_barrier_break_is_insufficient_without_waiting_until() -> None:
    found = detect_n2(
        node="n1",
        goals=goals([goal(status="waiting", waiting_until=None, waiting_until_age_s=None)]),
        loops=loops([]),
        cron=cron([]),
        thresholds=TH,
        now=NOW,
    )
    assert by_rule(found, "wait_barrier_expired")[0].state == "insufficient_evidence"


def test_n2_barrier_not_expired_within_grace_is_ok() -> None:
    found = detect_n2(
        node="n1",
        goals=goals([goal(status="waiting", waiting_until=NOW - 60, waiting_until_age_s=60)]),
        loops=loops([]),
        cron=cron([]),
        thresholds=TH,
        now=NOW,
    )
    assert by_rule(found, "wait_barrier_expired")[0].state == "ok"


def test_n2_barrier_beyond_cap_is_error() -> None:
    found = detect_n2(
        node="n1",
        goals=goals([goal(status="waiting", waiting_until=NOW - 1801, waiting_until_age_s=1801)]),
        loops=loops([]),
        cron=cron([]),
        thresholds=TH,
        now=NOW,
    )
    assert by_rule(found, "wait_barrier_expired")[0].severity == "error"


def test_n2_loop_overdue_901_fires() -> None:
    found = detect_n2(
        node="n1",
        goals=goals([]),
        loops=loops([loop(next_due_age_s=901)]),
        cron=cron([]),
        thresholds=TH,
        now=NOW,
    )
    stalled = by_rule(found, "loop_stalled")[0]
    assert stalled.state == "firing"
    assert stalled.subject == "loop:s1"


def test_n2_loop_overdue_599_is_ok() -> None:
    found = detect_n2(
        node="n1",
        goals=goals([]),
        loops=loops([loop(next_due_age_s=599)]),
        cron=cron([]),
        thresholds=TH,
        now=NOW,
    )
    assert by_rule(found, "loop_stalled")[0].state == "ok"


def test_n2_loop_without_due_time_is_insufficient() -> None:
    found = detect_n2(
        node="n1",
        goals=goals([]),
        loops=loops([loop(next_due_age_s=None)]),
        cron=cron([]),
        thresholds=TH,
        now=NOW,
    )
    assert by_rule(found, "loop_stalled")[0].state == "insufficient_evidence"


def test_n2_ticker_silent_201s_fires() -> None:
    found = detect_n2(
        node="n1",
        goals=goals([]),
        loops=loops([]),
        cron=cron([cron_row(ticker_heartbeat={"exists": True, "content_age_s": 201})]),
        thresholds=TH,
        now=NOW,
    )
    ticker = by_rule(found, "ticker_silent")[0]
    assert ticker.state == "firing"
    assert ticker.subject == "profile:maint"


def test_n2_ticker_silent_200s_is_ok() -> None:
    found = detect_n2(
        node="n1",
        goals=goals([]),
        loops=loops([]),
        cron=cron([cron_row(ticker_heartbeat={"exists": True, "content_age_s": 200})]),
        thresholds=TH,
        now=NOW,
    )
    assert by_rule(found, "ticker_silent")[0].state == "ok"


def test_n2_ticker_unreadable_is_insufficient() -> None:
    found = detect_n2(
        node="n1",
        goals=goals([]),
        loops=loops([]),
        cron=cron([cron_row(ticker_heartbeat={"exists": True, "content_age_s": None})]),
        thresholds=TH,
        now=NOW,
    )
    assert by_rule(found, "ticker_silent")[0].state == "insufficient_evidence"


# --- N3: unintended worker starts ---------------------------------------------------


def test_n3_alive_worker_with_no_claimable_task_fires() -> None:
    found = detect_n3(
        node="n1",
        boards={
            "default": board(
                [
                    task("t1", status="running", worker_pid=4242),
                    task("t2", status="done"),
                    task("t3", status="archived"),
                ]
            )
        },
        dispatch_guard=dispatch([worker()]),
        thresholds=TH,
        now=NOW,
    )
    unintended = by_rule(found, "unintended_worker")[0]
    assert unintended.state == "firing"
    assert unintended.severity == "error"
    assert unintended.board == "default"


def test_n3_alive_worker_with_claimable_task_is_ok() -> None:
    found = detect_n3(
        node="n1",
        boards={"default": board([task("t9", status="ready")])},
        dispatch_guard=dispatch([worker()]),
        thresholds=TH,
        now=NOW,
    )
    assert by_rule(found, "unintended_worker")[0].state == "ok"


def test_n3_unreachable_board_is_insufficient() -> None:
    found = detect_n3(
        node="n1",
        boards={"default": board([], state="unreachable")},
        dispatch_guard=dispatch([worker()]),
        thresholds=TH,
        now=NOW,
    )
    assert by_rule(found, "unintended_worker")[0].state == "insufficient_evidence"


def test_n3_unauthorized_claim_fires_error() -> None:
    guard = dispatch([])
    guard["claim_without_assign"] = envelope(
        "dispatch_guard.claim_without_assign",
        {
            "evidence": [{"board": "default", "task_id": "t1", "ts": NOW - 5, "run_id": 1}],
            "count": 1,
        },
    )
    found = detect_n3(
        node="n1",
        boards={"default": board([task("t1")])},
        dispatch_guard=guard,
        thresholds=TH,
        now=NOW,
    )
    claim = by_rule(found, "unauthorized_claim")[0]
    assert claim.state == "firing"
    assert claim.severity == "error"
    assert claim.subject == "task:t1"


def test_n3_auto_decompose_churn_fires_warning() -> None:
    guard = dispatch([])
    guard["auto_decompose"] = envelope(
        "dispatch_guard.auto_decompose", {"count": 2, "first_20": [{"task_id": "c1"}]}
    )
    found = detect_n3(
        node="n1", boards={"default": board([])}, dispatch_guard=guard, thresholds=TH, now=NOW
    )
    churn = by_rule(found, "auto_decompose_churn")[0]
    assert churn.state == "firing"
    assert churn.severity == "warning"


def test_n3_unreadable_dispatch_guard_is_insufficient() -> None:
    found = detect_n3(
        node="n1",
        boards={},
        dispatch_guard={"worker_processes": envelope("x", None, state="unknown")},
        thresholds=TH,
        now=NOW,
    )
    assert all(item.state == "insufficient_evidence" for item in found)


# --- N4: worktree integrity ---------------------------------------------------------


def test_n4_unreferenced_workspace_is_orphan() -> None:
    found = detect_n4(
        node="n1",
        worktrees=worktrees(
            [
                tw_board(
                    workspaces=[
                        {
                            "name": "orphan-1",
                            "path": "/ws/orphan-1",
                            "exists": True,
                            "registered": None,
                            "git_state": "unknown",
                        }
                    ]
                )
            ]
        ),
        task_rows={"default": []},
        thresholds=TH,
        now=NOW,
    )
    orphan = by_rule(found, "worktree_orphan")[0]
    assert orphan.state == "firing"
    assert orphan.severity == "warning"
    assert orphan.subject == "worktree:/ws/orphan-1"


def test_n4_referenced_workspace_is_ok() -> None:
    found = detect_n4(
        node="n1",
        worktrees=worktrees(
            [
                tw_board(
                    workspaces=[{"name": "t1", "path": "/ws/t1", "exists": True}],
                    task_workspaces=envelope(
                        "worktrees.task_workspaces",
                        [{"task_id": "t1", "workspace_path": "/ws/t1"}],
                    ),
                )
            ]
        ),
        task_rows={"default": [task("t1", status="running")]},
        thresholds=TH,
        now=NOW,
    )
    assert by_rule(found, "worktree_orphan")[0].state == "ok"


def test_m2m5_workspace_of_a_task_done_beyond_retention_is_an_orphan() -> None:
    # DESIGN §5.8: done/archived beyond `done_sub_retention_days` (default 30) is an
    # orphan even though the task row still references the path.
    boards = worktrees(
        [
            tw_board(
                workspaces=[{"name": "t1", "path": "/ws/t1", "exists": True}],
                task_workspaces=envelope(
                    "worktrees.task_workspaces",
                    [{"task_id": "t1", "workspace_path": "/ws/t1"}],
                ),
            )
        ]
    )
    rows = {
        "default": [
            task("t1", status="done", workspace_path="/ws/t1", completed_at=NOW - 31 * 86_400)
        ]
    }
    found = detect_n4(node="n1", worktrees=boards, task_rows=rows, thresholds=TH, now=NOW)
    orphan = by_rule(found, "worktree_orphan")[0]
    assert orphan.state == "firing"
    assert "finished more than 30d ago" in orphan.reason

    kept = detect_n4(
        node="n1",
        worktrees=boards,
        task_rows=rows,
        thresholds=replace(TH, orphan_retention_override_days=90),
        now=NOW,
    )
    assert by_rule(kept, "worktree_orphan")[0].state == "ok"


def test_m2m5_workspace_of_a_recent_done_task_is_ok() -> None:
    found = detect_n4(
        node="n1",
        worktrees=worktrees(
            [
                tw_board(
                    workspaces=[{"name": "t1", "path": "/ws/t1", "exists": True}],
                )
            ]
        ),
        task_rows={
            "default": [task("t1", status="done", workspace_path="/ws/t1", completed_at=NOW - 3600)]
        },
        thresholds=TH,
        now=NOW,
        config_retention_days=7,
    )
    assert by_rule(found, "worktree_orphan")[0].state == "ok"


def _retention_home() -> dict[str, Any]:
    return worktrees(
        [
            tw_board(
                workspaces=[{"name": "t1", "path": "/ws/t1", "exists": True}],
            )
        ]
    )


def _retention_rows(age_days: int) -> dict[str, list[dict[str, Any]]]:
    return {
        "default": [
            task("t1", status="done", workspace_path="/ws/t1", completed_at=NOW - age_days * 86_400)
        ]
    }


def test_m2e_retention_reads_home_config_days_and_discriminates_default() -> None:
    # [RV-M2 M2e] home kanban config (not board rows) drives the window: 7d config
    # fires on a 10-day-old dir that the 30d built-in default keeps.
    boards = _retention_home()
    fired = detect_n4(
        node="n1",
        worktrees=boards,
        task_rows=_retention_rows(10),
        thresholds=TH,
        now=NOW,
        config_retention_days=7,
    )
    assert by_rule(fired, "worktree_orphan")[0].state == "firing"
    kept = detect_n4(
        node="n1",
        worktrees=boards,
        task_rows=_retention_rows(10),
        thresholds=TH,
        now=NOW,
    )
    assert by_rule(kept, "worktree_orphan")[0].state == "ok"


def test_m2e_retention_zero_disables_the_judgment() -> None:
    # upstream `_gc_retention_days`: 0 disables the sweep ⇒ no retention firing ever.
    found = detect_n4(
        node="n1",
        worktrees=_retention_home(),
        task_rows=_retention_rows(400),
        thresholds=TH,
        now=NOW,
        config_retention_days=0,
    )
    assert by_rule(found, "worktree_orphan")[0].state == "ok"


def test_m2e_operator_override_wins_over_home_config() -> None:
    found = detect_n4(
        node="n1",
        worktrees=_retention_home(),
        task_rows=_retention_rows(2),
        thresholds=replace(TH, orphan_retention_override_days=1),
        now=NOW,
        config_retention_days=30,
    )
    assert by_rule(found, "worktree_orphan")[0].state == "firing"


def test_m2e_retention_helper_reads_collected_dispatch_guard() -> None:
    from hermes_fleetwatch.core.rules import _kanban_retention_days

    dg = {
        "config_drift": envelope(
            "dispatch_guard.config_drift",
            {
                "file_values": {"done_sub_retention_days": 21},
                "effective_values": {"done_sub_retention_days": 7},
            },
        )
    }
    assert _kanban_retention_days(dg) == 7
    file_only = {
        "config_drift": envelope(
            "dispatch_guard.config_drift", {"file_values": {"done_sub_retention_days": 21}}
        )
    }
    assert _kanban_retention_days(file_only) == 21
    assert _kanban_retention_days({}) is None
    assert _kanban_retention_days(dg | {"config_drift": None}) is None


def test_n4_lost_workspace_for_running_task_fires_error() -> None:
    found = detect_n4(
        node="n1",
        worktrees=worktrees(
            [
                tw_board(
                    task_workspaces=envelope(
                        "worktrees.task_workspaces",
                        [{"task_id": "t1", "workspace_path": "/ws/gone"}],
                    )
                )
            ]
        ),
        task_rows={"default": [task("t1", status="running", workspace_path="/ws/gone")]},
        thresholds=TH,
        now=NOW,
    )
    lost = by_rule(found, "worktree_lost")[0]
    assert lost.state == "firing"
    assert lost.severity == "error"
    assert lost.subject == "task:t1"


def test_n4_lost_workspace_for_done_task_is_not_lost() -> None:
    found = detect_n4(
        node="n1",
        worktrees=worktrees(
            [
                tw_board(
                    task_workspaces=envelope(
                        "worktrees.task_workspaces",
                        [{"task_id": "t1", "workspace_path": "/ws/gone"}],
                    )
                )
            ]
        ),
        task_rows={"default": [task("t1", status="done", workspace_path="/ws/gone")]},
        thresholds=TH,
        now=NOW,
    )
    assert by_rule(found, "worktree_lost")[0].state == "ok"


def test_n4_workspaces_dir_unreadable_is_insufficient() -> None:
    found = detect_n4(
        node="n1",
        worktrees=worktrees(
            [tw_board(workspaces_dir_exists=False, workspaces=[], task_workspaces=None)]
        ),
        task_rows={},
        thresholds=TH,
        now=NOW,
    )
    assert any(item.state == "insufficient_evidence" for item in found)
    assert all(item.state != "ok" for item in found)


def test_n4_unknown_task_workspaces_is_insufficient() -> None:
    found = detect_n4(
        node="n1",
        worktrees=worktrees(
            [
                tw_board(
                    task_workspaces=envelope(
                        "worktrees.task_workspaces", None, state="unknown", reason="table absent"
                    )
                )
            ]
        ),
        task_rows={"default": [task("t1", status="running", workspace_path="/ws/gone")]},
        thresholds=TH,
        now=NOW,
    )
    assert by_rule(found, "worktree_lost")[0].state == "insufficient_evidence"


def test_n4_registry_stale_checkout_fires_warning() -> None:
    found = detect_n4(
        node="n1",
        worktrees=worktrees(
            [
                tw_board(
                    repos=[
                        {
                            "repo": "/repo",
                            "state": "ok",
                            "entries": [],
                            "registry": [
                                {"name": "old", "checkout": "/ws/old", "checkout_exists": False}
                            ],
                        }
                    ]
                )
            ]
        ),
        task_rows={},
        thresholds=TH,
        now=NOW,
    )
    stale = by_rule(found, "worktree_registry_stale")[0]
    assert stale.state == "firing"
    assert stale.severity == "warning"


def test_n4_absent_previous_snapshot_marks_cleanup_insufficient() -> None:
    found = detect_n4(
        node="n1",
        worktrees=worktrees(
            [
                tw_board(
                    workspaces=[{"name": "t1", "path": "/ws/t1", "exists": True}],
                    task_workspaces=envelope(
                        "worktrees.task_workspaces",
                        [{"task_id": "t1", "workspace_path": "/ws/t1"}],
                    ),
                )
            ]
        ),
        task_rows={"default": [task("t1", status="running")]},
        thresholds=TH,
        now=NOW,
    )
    cleanup = by_rule(found, "worktree_abnormal_cleanup")[0]
    assert cleanup.state == "insufficient_evidence"


# --- shared finding contract --------------------------------------------------------


def test_finding_id_is_stable_across_runs_and_time() -> None:
    args = dict(
        node="n1",
        boards={"default": board([])},
        dispatch_guard=dispatch([]),
        goals=goals([goal(last_turn_age_s=1000)]),
        thresholds=TH,
        now=NOW,
    )
    first = detect_n1(**args)
    args["now"] = NOW + 60
    second = detect_n1(**args)
    assert [(f.finding_id, f.rule) for f in first] == [(f.finding_id, f.rule) for f in second]


def test_finding_id_changes_with_subject() -> None:
    a = detect_n2(
        node="n1",
        goals=goals([goal(key="goal:a", session_id="a", last_turn_age_s=1000)]),
        loops=loops([]),
        cron=cron([]),
        thresholds=TH,
        now=NOW,
    )
    b = detect_n2(
        node="n1",
        goals=goals([goal(key="goal:b", session_id="b", last_turn_age_s=1000)]),
        loops=loops([]),
        cron=cron([]),
        thresholds=TH,
        now=NOW,
    )
    assert a[0].finding_id != b[0].finding_id


def test_duplicate_findings_dedupe_to_one_worst_state() -> None:
    found = detect_n3(
        node="n1",
        boards={"default": board([task("t1", status="done")])},
        dispatch_guard=dispatch([worker(pid=1), worker(pid=1)]),
        thresholds=TH,
        now=NOW,
    )
    ids = [item.finding_id for item in found]
    assert len(ids) == len(set(ids))


def test_every_finding_carries_evidence_paths() -> None:
    found = detect_n2(
        node="n1",
        goals=goals([goal(last_turn_age_s=1000)]),
        loops=loops([loop(next_due_age_s=1000)]),
        cron=cron([cron_row(ticker_heartbeat={"exists": True, "content_age_s": 300})]),
        thresholds=TH,
        now=NOW,
    )
    assert found
    for item in found:
        assert item.evidence
        assert all(entry["path"] and "value" in entry for entry in item.evidence)


# --- M2-M1: N2b goal_resume_failed (DESIGN §5.4) -----------------------------------


def test_n2b_goal_resume_failed_fires_after_grace_with_quiet_profile() -> None:
    row = goal(
        status="waiting",
        waiting_until=NOW - 2000,
        waiting_until_age_s=2000,
        last_turn_age_s=1000,
        consecutive_parse_failures=0,
        consecutive_transport_failures=0,
    )
    found = detect_n2(
        node="n1",
        goals=goals([row]),
        loops=loops([]),
        cron=cron([]),
        thresholds=TH,
        now=NOW,
        profiles=profiles([profile("maint", age_s=5000)]),
    )
    assert by_rule(found, "goal_resume_failed")[0].state == "firing"


def test_n2b_goal_resume_failed_fires_on_judge_failure_streak() -> None:
    row = goal(
        status="waiting",
        waiting_until=NOW - 2000,
        waiting_until_age_s=2000,
        last_turn_age_s=10,
        consecutive_parse_failures=2,
        consecutive_transport_failures=0,
    )
    found = detect_n2(
        node="n1",
        goals=goals([row]),
        loops=loops([]),
        cron=cron([]),
        thresholds=TH,
        now=NOW,
        profiles=profiles([profile("maint", age_s=5000)]),
    )
    assert by_rule(found, "goal_resume_failed")[0].state == "firing"


def test_n2b_goal_resume_failed_is_insufficient_without_profile_activity() -> None:
    row = goal(
        status="waiting",
        waiting_until=NOW - 2000,
        waiting_until_age_s=2000,
        last_turn_age_s=1000,
    )
    found = detect_n2(
        node="n1",
        goals=goals([row]),
        loops=loops([]),
        cron=cron([]),
        thresholds=TH,
        now=NOW,
        profiles=profiles([]),
    )
    assert by_rule(found, "goal_resume_failed")[0].state == "insufficient_evidence"


def test_n2b_goal_resume_failed_ok_while_profile_is_active() -> None:
    row = goal(
        status="waiting",
        waiting_until=NOW - 2000,
        waiting_until_age_s=2000,
        last_turn_age_s=1000,
    )
    found = detect_n2(
        node="n1",
        goals=goals([row]),
        loops=loops([]),
        cron=cron([]),
        thresholds=TH,
        now=NOW,
        profiles=profiles([profile("maint", age_s=5)]),
    )
    assert by_rule(found, "goal_resume_failed")[0].state == "ok"


def test_m2m5_aggressive_shrinks_worker_heartbeat_window() -> None:
    stale_worker = dispatch([worker(last_heartbeat_at=NOW - 1000)])
    calm = detect_n1(
        node="n1",
        boards={"default": board([task("t1")])},
        dispatch_guard=stale_worker,
        goals=goals([]),
        thresholds=TH,
        now=NOW,
    )
    aggressive = detect_n1(
        node="n1",
        boards={"default": board([task("t1")])},
        dispatch_guard=stale_worker,
        goals=goals([]),
        thresholds=replace(TH, aggressive=True),
        now=NOW,
    )
    assert by_rule(calm, "worker_stalled")[0].state == "ok"
    assert by_rule(aggressive, "worker_stalled")[0].state == "firing"


def test_m2m5_claim_overdue_uses_claim_stale_s_and_aggressive_override() -> None:
    rows = [
        task(
            "t1",
            claim_lock="host:1",
            last_heartbeat_at=NOW - 1000,
        )
    ]
    calm = detect_n1(
        node="n1",
        boards={"default": board(rows)},
        dispatch_guard=dispatch([]),
        goals=goals([]),
        thresholds=TH,
        now=NOW,
    )
    aggressive = detect_n1(
        node="n1",
        boards={"default": board(rows)},
        dispatch_guard=dispatch([]),
        goals=goals([]),
        thresholds=replace(TH, aggressive=True),
        now=NOW,
    )
    assert by_rule(calm, "claim_overdue")[0].state == "ok"
    assert by_rule(aggressive, "claim_overdue")[0].state == "firing"


def test_m2m5_claim_overdue_fires_past_default_window() -> None:
    found = detect_n1(
        node="n1",
        boards={
            "default": board([task("t1", claim_lock="host:1", last_heartbeat_at=NOW - 20_000)])
        },
        dispatch_guard=dispatch([]),
        goals=goals([]),
        thresholds=TH,
        now=NOW,
    )
    assert by_rule(found, "claim_overdue")[0].state == "firing"


def test_m2m5_loop_exhausted_fires_at_tick_budget() -> None:
    found = detect_n2(
        node="n1",
        goals=goals([]),
        loops=loops([loop(ticks_used=5, max_ticks=5)]),
        cron=cron([]),
        thresholds=TH,
        now=NOW,
    )
    assert by_rule(found, "loop_exhausted")[0].state == "firing"


def test_m2m5_loop_exhausted_ok_below_budget() -> None:
    found = detect_n2(
        node="n1",
        goals=goals([]),
        loops=loops([loop(ticks_used=1, max_ticks=5)]),
        cron=cron([]),
        thresholds=TH,
        now=NOW,
    )
    assert by_rule(found, "loop_exhausted")[0].state == "ok"


def test_m2m5_stuck_in_blocked_skips_awaiting_block_kinds() -> None:
    rows = [
        task("t1", status="blocked", block_kind=None, created_at=NOW - 90_000),
        task("t2", status="blocked", block_kind="needs_input", created_at=NOW - 90_000),
    ]
    found = detect_n2(
        node="n1",
        goals=goals([]),
        loops=loops([]),
        cron=cron([]),
        thresholds=TH,
        now=NOW,
        boards={"default": board(rows)},
    )
    stuck = by_rule(found, "stuck_in_blocked")
    assert [(item.subject, item.state) for item in stuck] == [("task:t1", "firing")]


def test_m2m5_ticker_silent_honours_cron_heartbeat_s() -> None:
    row = cron_row(ticker_heartbeat={"exists": True, "content_age_s": 300})
    default = detect_n2(
        node="n1",
        goals=goals([]),
        loops=loops([]),
        cron=cron([row]),
        thresholds=TH,
        now=NOW,
    )
    relaxed = detect_n2(
        node="n1",
        goals=goals([]),
        loops=loops([]),
        cron=cron([row]),
        thresholds=replace(TH, cron_heartbeat_s=600),
        now=NOW,
    )
    assert by_rule(default, "ticker_silent")[0].state == "firing"
    assert by_rule(relaxed, "ticker_silent")[0].state == "ok"


def test_m2m5_loop_stalled_honours_three_loop_ticks() -> None:
    # DESIGN §5.4: overdue >= 3 ticks. 601 s > 3 x 200 s fires; 599 s is ok.
    def judge(age: int) -> Finding:
        found = detect_n2(
            node="n1",
            goals=goals([]),
            loops=loops([loop(next_due_age_s=age)]),
            cron=cron([]),
            thresholds=TH,
            now=NOW,
        )
        return by_rule(found, "loop_stalled")[0]

    assert judge(601).state == "firing"
    assert judge(599).state == "ok"
    relaxed = detect_n2(
        node="n1",
        goals=goals([]),
        loops=loops([loop(next_due_age_s=500)]),
        cron=cron([]),
        thresholds=replace(TH, loop_ticker_s=100),
        now=NOW,
    )
    assert by_rule(relaxed, "loop_stalled")[0].state == "firing"


def test_m2d02_loop_stalled_fires_at_exactly_three_ticks() -> None:
    """§5.4 says "≥ 3 ticks without progress", so the boundary itself fires (m2d-02).

    A strict ``>`` mutant passes the 601/599 pair above and only dies on the exact
    boundary, which is what this test pins in both directions.
    """

    def judge(age: int, *, ticker: int = 200) -> Finding:
        found = detect_n2(
            node="n1",
            goals=goals([]),
            loops=loops([loop(next_due_age_s=age)]),
            cron=cron([]),
            thresholds=replace(TH, loop_ticker_s=ticker),
            now=NOW,
        )
        return by_rule(found, "loop_stalled")[0]

    at_boundary = judge(600)
    assert at_boundary.state == "firing", "overdue == 3 x ticker must fire"
    assert ">= 3 x loop_ticker_s" in at_boundary.reason
    assert judge(599).state == "ok", "one second under the boundary must not fire"

    # same discriminator at a different tick length, so the constant is derived
    assert judge(90, ticker=30).state == "firing"
    assert judge(89, ticker=30).state == "ok"


# --- M2-M2: cron verdicts (DESIGN §5.5 [RV-M2]) ---


def job_detail(job_id: str = "job-1", **extra: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": job_id,
        "name": job_id,
        "enabled": True,
        "state": "scheduled",
        "schedule": "0 3 * * *",
        "next_run_at": NOW - 90_000,
        "next_run_age_s": 90_000,
        "last_run_at": None,
        "last_run_age_s": None,
        "last_status": "failed",
        "failure_streak": 2,
        "timeout_s": 300,
    }
    row.update(extra)
    return row


def cron_verdicts(row: dict[str, Any], thresholds: ThresholdsCfg = TH) -> list[Finding]:
    return detect_n2(
        node="n1",
        goals=goals([]),
        loops=loops([]),
        cron=cron([row]),
        thresholds=thresholds,
        now=NOW,
    )


def test_m2m7_jobs_lock_timeout_is_the_acquisition_wait_bound() -> None:
    # DESIGN §5.5 [RV-M2 M2-M7]: upstream cron/jobs.py polls flock for at most 30.0 s.
    assert JOBS_LOCK_ACQUIRE_TIMEOUT_S == 30.0


def test_m2m2_scheduler_alive_fires_when_writer_pid_dead() -> None:
    row = cron_row(
        ticker_heartbeat={
            "exists": True,
            "content_age_s": 10,
            "writer_pid": 4242,
            "writer_alive": False,
        }
    )
    found = by_rule(cron_verdicts(row), "scheduler_alive")
    assert [(item.state, item.severity) for item in found] == [("firing", "warning")]
    assert "writer pid is dead" in found[0].reason


def test_m2m2_scheduler_alive_is_insufficient_without_writer_pid() -> None:
    row = cron_row(ticker_heartbeat={"exists": True, "content_age_s": 10, "writer_alive": None})
    found = by_rule(cron_verdicts(row), "scheduler_alive")
    assert found[0].state == "insufficient_evidence"
    assert "E_PLATFORM_UNSUPPORTED" in found[0].reason


def test_m2m2_scheduler_alive_fires_when_heartbeat_older_than_window() -> None:
    row = cron_row(
        ticker_heartbeat={
            "exists": True,
            "content_age_s": 900,
            "writer_pid": 4242,
            "writer_alive": True,
        }
    )
    found = by_rule(cron_verdicts(row), "scheduler_alive")
    assert found[0].state == "firing"


def test_m2m7_stale_jobs_lock_age_is_not_a_firing_signal() -> None:
    """Regression for the live 15/15 false positives: a persistent flock anchor.

    ``.jobs.lock`` mtime never refreshes while healthy (live mtimes were months old
    next to a seconds-old ticker heartbeat), so age alone must never fire.
    """
    row = cron_row(
        locks={".jobs.lock": {"exists": True, "age_s": 90 * 86_400}},
        ticker_heartbeat={
            "exists": True,
            "content_age_s": 5,
            "writer_pid": 4242,
            "writer_alive": True,
        },
    )
    found = by_rule(cron_verdicts(row), "scheduler_alive")
    assert [item.state for item in found] == ["ok"]
    paths = [item["path"] for item in found[0].evidence]
    assert 'cron.value.cron[0].locks[".jobs.lock"]' in paths
    lock_evidence = next(item for item in found[0].evidence if ".locks[" in item["path"])
    assert lock_evidence["value"]["age_s"] == 90 * 86_400


def test_m2m2_scheduler_firing_fires_when_due_job_and_stale_success() -> None:
    row = cron_row(
        jobs={"exists": True, "count": 1, "detail": [job_detail()], "error": None},
        ticker_last_success={"exists": True, "content_age_s": 900},
    )
    found = by_rule(cron_verdicts(row), "scheduler_firing")
    assert found[0].state == "firing"


def test_m2m2_scheduler_firing_is_ok_without_due_jobs() -> None:
    row = cron_row(
        jobs={
            "exists": True,
            "count": 1,
            "detail": [job_detail(next_run_age_s=None)],
            "error": None,
        },
        ticker_last_success={"exists": True, "content_age_s": 99_999},
    )
    found = by_rule(cron_verdicts(row), "scheduler_firing")
    assert found[0].state == "ok"


def test_m2m2_job_outcomes_marks_missed_only_past_reclaim_window() -> None:
    # timeout 300 => reclaim window max(3*300, 7200) = 7200 s.
    missed = cron_row(
        jobs={
            "exists": True,
            "count": 1,
            "detail": [job_detail(next_run_age_s=8000)],
            "error": None,
        },
        executions={"total": 0, "counts": {}, "last_by_job": {}},
    )
    in_flight = cron_row(
        jobs={
            "exists": True,
            "count": 1,
            "detail": [job_detail(next_run_age_s=8000)],
            "error": None,
        },
        executions={
            "total": 1,
            "counts": {"running": 1},
            "last_by_job": {"job-1": {"status": "running", "age_s": 60}},
        },
    )
    assert by_rule(cron_verdicts(missed), "job_outcomes")[0].state == "firing"
    assert by_rule(cron_verdicts(in_flight), "job_outcomes")[0].state == "ok"


def test_m2m2_job_outcomes_reclaim_window_honours_the_script_timeout() -> None:
    # DESIGN §5.5: window = max(3 x job timeout, script timeout, 7200). A 3 h script
    # bound (10800 s) must protect a run that is 9000 s overdue even though both
    # 3 x 600 s and the 7200 s floor are already exceeded.
    row = cron_row(
        jobs={
            "exists": True,
            "count": 1,
            "detail": [job_detail(next_run_age_s=9000, timeout_s=600)],
            "error": None,
        },
        executions={"total": 0, "counts": {}, "last_by_job": {}},
    )
    assert by_rule(cron_verdicts(row), "job_outcomes")[0].state == "firing"
    script_bound = replace(TH, cron_script_timeout_s=10_800)
    assert by_rule(cron_verdicts(row, script_bound), "job_outcomes")[0].state == "ok"


def test_m2m2_job_outcomes_does_not_call_a_fresh_run_missed() -> None:
    row = cron_row(
        jobs={
            "exists": True,
            "count": 1,
            "detail": [job_detail(next_run_age_s=8000)],
            "error": None,
        },
        executions={
            "total": 1,
            "counts": {"completed": 1},
            "last_by_job": {"job-1": {"status": "completed", "age_s": 100}},
        },
    )
    assert by_rule(cron_verdicts(row), "job_outcomes")[0].state == "ok"


# --- M2-M3: dispatch config drift and event anomalies (DESIGN §5.7) ---


def drift(value: dict[str, Any], *, state: str = "ok") -> dict[str, Any]:
    guard = dispatch([])
    guard["config_drift"] = envelope("dispatch_guard.config_drift", value, state=state)
    return guard


def test_m2m3_config_drift_fires_when_auto_decompose_enabled() -> None:
    guard = drift(
        {
            "path": "/home/config.yaml",
            "exists": True,
            "file_values": {"auto_decompose": True, "dispatch_in_gateway": False},
            "effective_values": {"auto_decompose": True, "dispatch_in_gateway": False},
            "missing_keys": [],
        }
    )
    found = by_rule(
        detect_n3(node="n1", boards={}, dispatch_guard=guard, thresholds=TH, now=NOW),
        "config_drift",
    )
    assert found[0].state == "firing"
    assert "auto_decompose" in found[0].reason


def test_m2m3_config_drift_fires_when_effective_overrides_file() -> None:
    guard = drift(
        {
            "path": "/home/config.yaml",
            "exists": True,
            "file_values": {"auto_decompose": False, "dispatch_interval_seconds": 60},
            "effective_values": {"auto_decompose": False, "dispatch_interval_seconds": 5},
            "missing_keys": [],
        }
    )
    found = by_rule(
        detect_n3(node="n1", boards={}, dispatch_guard=guard, thresholds=TH, now=NOW),
        "config_drift",
    )
    assert found[0].state == "firing"
    assert "dispatch_interval_seconds" in found[0].reason


def test_m2m3_config_drift_is_ok_when_safe_and_consistent() -> None:
    found = by_rule(
        detect_n3(node="n1", boards={}, dispatch_guard=dispatch([]), thresholds=TH, now=NOW),
        "config_drift",
    )
    assert found[0].state == "ok"


def test_m2m3_config_drift_is_insufficient_when_drivers_are_unset() -> None:
    guard = drift(
        {
            "path": "/home/config.yaml",
            "exists": True,
            "file_values": {"failure_limit": 5},
            "effective_values": {},
            "missing_keys": ["auto_decompose", "dispatch_in_gateway"],
        }
    )
    found = by_rule(
        detect_n3(node="n1", boards={}, dispatch_guard=guard, thresholds=TH, now=NOW),
        "config_drift",
    )
    assert found[0].state == "insufficient_evidence"
    assert "cannot be verified" in found[0].reason


def test_m2m3_config_drift_is_insufficient_when_unreadable() -> None:
    guard = dispatch([], state="unreachable")
    found = by_rule(
        detect_n3(node="n1", boards={}, dispatch_guard=guard, thresholds=TH, now=NOW),
        "config_drift",
    )
    assert found[0].state == "insufficient_evidence"


def events(*kinds: str, base: int | None = None) -> list[dict[str, Any]]:
    start = NOW - 600 if base is None else base
    return [
        {"id": index + 1, "kind": kind, "task_id": "t1", "created_at": start + index * 10}
        for index, kind in enumerate(kinds)
    ]


def test_m2m3_reclaim_storm_ok_at_exact_threshold() -> None:
    # DESIGN §5.7 fires on *more than* 5/10min: exactly 5 is still ok.
    rows = events(*["reclaimed"] * 5)
    found = detect_n3(
        node="n1",
        boards={"b1": board([], events=rows)},
        dispatch_guard=dispatch([]),
        thresholds=TH,
        now=NOW,
    )
    assert by_rule(found, "reclaim_storm")[0].state == "ok"


def test_m2m3_reclaim_storm_fires_above_threshold() -> None:
    rows = events(*["reclaimed"] * 6)
    found = detect_n3(
        node="n1",
        boards={"b1": board([], events=rows)},
        dispatch_guard=dispatch([]),
        thresholds=TH,
        now=NOW,
    )
    storm = by_rule(found, "reclaim_storm")[0]
    assert storm.state == "firing"
    assert "6 reclaimed/stale events" in storm.reason
    assert "more than 5" in storm.reason


def test_m2m3_reclaim_storm_ignores_events_outside_window() -> None:
    rows = events(*["reclaimed"] * 5, base=NOW - 86_400)
    found = detect_n3(
        node="n1",
        boards={"b1": board([], events=rows)},
        dispatch_guard=dispatch([]),
        thresholds=TH,
        now=NOW,
    )
    assert by_rule(found, "reclaim_storm")[0].state == "ok"


def test_m2m3_spawn_failed_streak_fires_at_failure_limit() -> None:
    rows = events("spawn_failed", "spawn_failed")
    found = detect_n3(
        node="n1",
        boards={"b1": board([], events=rows)},
        dispatch_guard=dispatch([]),
        thresholds=TH,
        now=NOW,
    )
    spawn = by_rule(found, "spawn_failed")[0]
    assert spawn.state == "firing"
    assert "failure_limit 2" in spawn.reason


def test_m2m3_spawn_failed_streak_resets_after_a_later_event() -> None:
    rows = events("spawn_failed", "spawn_failed", "spawned")
    found = detect_n3(
        node="n1",
        boards={"b1": board([], events=rows)},
        dispatch_guard=dispatch([]),
        thresholds=TH,
        now=NOW,
    )
    assert by_rule(found, "spawn_failed")[0].state == "ok"


def test_m2m3_spawn_failed_streak_uses_the_real_guard_vocabulary() -> None:
    # Upstream never appends a ``spawn_failed`` event: spawn failures surface as
    # ``respawn_guarded`` (guard refused) / ``gave_up`` (terminal). They must count.
    found = detect_n3(
        node="n1",
        boards={"b1": board([], events=events("respawn_guarded", "gave_up"))},
        dispatch_guard=dispatch([]),
        thresholds=TH,
        now=NOW,
    )
    spawn = by_rule(found, "spawn_failed")[0]
    assert spawn.state == "firing"
    assert "respawn_guarded" in spawn.reason


def test_m2m3_spawn_failed_streak_ignores_failures_outside_the_window() -> None:
    rows = events("respawn_guarded", "respawn_guarded", base=NOW - 86_400)
    found = detect_n3(
        node="n1",
        boards={"b1": board([], events=rows)},
        dispatch_guard=dispatch([]),
        thresholds=TH,
        now=NOW,
    )
    assert by_rule(found, "spawn_failed")[0].state == "ok"


def test_m2m3_reclaim_storm_is_insufficient_when_events_unreadable() -> None:
    broken = board([], state="unreachable")
    found = detect_n3(
        node="n1", boards={"b1": broken}, dispatch_guard=dispatch([]), thresholds=TH, now=NOW
    )
    assert by_rule(found, "reclaim_storm")[0].state == "insufficient_evidence"


# --- M2-M4: last-good comparator (DESIGN §5.8 [RV-M2]) --------------------------------


def prev(workspaces: list[dict[str, Any]], *, board: str = "default") -> dict[str, Any]:
    return {
        "worktrees": worktrees(
            [
                tw_board(
                    board=board,
                    workspaces=workspaces,
                    task_workspaces=envelope(
                        "worktrees.task_workspaces",
                        [
                            {
                                "task_id": str(row["path"]).rsplit("/", 1)[-1],
                                "workspace_path": row["path"],
                            }
                            for row in workspaces
                        ],
                    ),
                )
            ]
        )
    }


def test_m2m4_cleanup_fires_when_a_live_tasks_dir_vanished() -> None:
    found = detect_n4(
        node="n1",
        worktrees=worktrees([tw_board(workspaces=[])]),
        task_rows={"default": [task("t1", status="running")]},
        thresholds=TH,
        now=NOW,
        previous=prev([{"name": "t1", "path": "/ws/t1", "exists": True}]),
    )
    cleanup = by_rule(found, "worktree_abnormal_cleanup")
    assert [item.state for item in cleanup] == ["firing"]
    assert cleanup[0].severity == "error"


def test_m2m4_cleanup_is_ok_when_the_owner_is_terminal() -> None:
    found = detect_n4(
        node="n1",
        worktrees=worktrees([tw_board(workspaces=[])]),
        task_rows={"default": [task("t1", status="done")]},
        thresholds=TH,
        now=NOW,
        previous=prev([{"name": "t1", "path": "/ws/t1", "exists": True}]),
    )
    cleanup = by_rule(found, "worktree_abnormal_cleanup")
    assert [item.state for item in cleanup] == ["ok"]


def test_m2m4_cleanup_is_insufficient_when_the_owner_is_unknown() -> None:
    found = detect_n4(
        node="n1",
        worktrees=worktrees([tw_board(workspaces=[])]),
        task_rows={"default": []},
        thresholds=TH,
        now=NOW,
        previous=prev([{"name": "t9", "path": "/ws/t9", "exists": True}]),
    )
    cleanup = by_rule(found, "worktree_abnormal_cleanup")
    assert [item.state for item in cleanup] == ["insufficient_evidence"]


def test_m2m4_cleanup_is_ok_when_nothing_vanished() -> None:
    found = detect_n4(
        node="n1",
        worktrees=worktrees(
            [tw_board(workspaces=[{"name": "t1", "path": "/ws/t1", "exists": True}])]
        ),
        task_rows={"default": [task("t1", status="running")]},
        thresholds=TH,
        now=NOW,
        previous=prev([{"name": "t1", "path": "/ws/t1", "exists": True}]),
    )
    cleanup = by_rule(found, "worktree_abnormal_cleanup")
    assert [item.state for item in cleanup] == ["ok"]


def test_m2m7_auto_decompose_churn_is_ok_when_every_child_is_exempt() -> None:
    dispatch = {
        "auto_decompose": envelope(
            "dispatch.auto_decompose",
            {
                "count": 2,
                "exempted": 2,
                "effective_count": 0,
                "first_20": [
                    {
                        "task_id": "c1",
                        "board": "default",
                        "parent_titles": ["#auto-decompose:allowed"],
                    }
                ],
                "board_failures": [],
            },
        )
    }
    found = detect_n3(
        node="n1",
        boards={"default": board([task("t1")])},
        dispatch_guard=dispatch,
        thresholds=TH,
        now=NOW,
    )
    churn = by_rule(found, "auto_decompose_churn")
    assert [item.state for item in churn] == ["ok"]
    paths = [item["path"] for item in churn[0].evidence]
    assert "dispatch_guard.auto_decompose.value.exempted" in paths


# --- m2d-03: the two per-profile liveness verdicts -----------------------------------


def _both_liveness_firing() -> list[dict[str, Any]]:
    """One cron row that fails both liveness rules: stale heartbeat + dead writer."""
    row = cron_row(
        ticker_heartbeat={
            "exists": True,
            "content_age_s": 900,
            "writer_pid": 4242,
            "writer_alive": False,
        }
    )
    return [finding.to_dict() for finding in cron_verdicts(row)]


def test_m2d03_liveness_pair_names_its_counterpart() -> None:
    items = _both_liveness_firing()
    ticker = next(item for item in items if item["rule"] == "ticker_silent")
    alive = next(item for item in items if item["rule"] == "scheduler_alive")
    assert ticker["state"] == alive["state"] == "firing"
    assert ticker["related_finding"] == [alive["finding_id"]]
    assert alive["related_finding"] == [ticker["finding_id"]]


def test_m2d03_related_finding_stays_empty_without_a_pair() -> None:
    # A fresh heartbeat with a live writer fires neither rule; the pair must not be
    # invented, and an unpaired verdict must not gain a dangling reference.
    healthy = cron_row(
        ticker_heartbeat={
            "exists": True,
            "content_age_s": 5,
            "writer_pid": 4242,
            "writer_alive": True,
        }
    )
    items = [finding.to_dict() for finding in cron_verdicts(healthy)]
    assert {item["rule"] for item in items} >= {"ticker_silent", "scheduler_alive"}
    assert all(item["related_finding"] == [] for item in items)


def test_m2d03_related_finding_never_crosses_profiles() -> None:
    # Two rows: prof_a fails both, prof_b is healthy. Linking must key on the profile,
    # so prof_a's pair cannot borrow prof_b's finding_id.
    bad = cron_row(
        ticker_heartbeat={
            "exists": True,
            "content_age_s": 900,
            "writer_pid": 4242,
            "writer_alive": False,
        }
    )
    good = cron_row(
        ticker_heartbeat={
            "exists": True,
            "content_age_s": 5,
            "writer_pid": 4343,
            "writer_alive": True,
        }
    )
    bad["profile"] = "prof_a"
    good["profile"] = "prof_b"
    items = [
        finding.to_dict()
        for finding in detect_n2(
            node="n1",
            goals=goals([]),
            loops=loops([]),
            cron=cron([bad, good]),
            thresholds=TH,
            now=NOW,
        )
    ]
    bad_ids = {item["finding_id"] for item in items if item["profile"] == "prof_a"}
    for item in items:
        assert set(item["related_finding"]) <= bad_ids


def test_m2d03_suppression_drops_only_the_narrow_firing_row() -> None:
    items = _both_liveness_firing()
    kept, suppressed = suppress_duplicate_liveness(items)
    assert [item["rule"] for item in suppressed] == ["ticker_silent"]
    assert "ticker_silent" not in {item["rule"] for item in kept}
    # The surviving verdict keeps its back-reference, so the collapse is reversible.
    alive = next(item for item in kept if item["rule"] == "scheduler_alive")
    assert alive["related_finding"] == [suppressed[0]["finding_id"]]


def test_m2d03_suppression_keeps_the_pair_when_either_side_is_not_firing() -> None:
    healthy = cron_row(
        ticker_heartbeat={
            "exists": True,
            "content_age_s": 5,
            "writer_pid": 4242,
            "writer_alive": False,
        }
    )
    items = [finding.to_dict() for finding in cron_verdicts(healthy)]
    kept, suppressed = suppress_duplicate_liveness(items)
    assert suppressed == []
    assert {item["rule"] for item in kept} >= {"ticker_silent", "scheduler_alive"}


def test_m2d03_default_rendering_is_unchanged() -> None:
    """Without the opt-in the document keeps every row and no suppression key."""
    from hermes_fleetwatch.core.snapshot import NodeSnapshot

    items = _both_liveness_firing()
    node = NodeSnapshot(
        node="n1",
        home="/tmp/h",
        read_at=NOW,
        boards={},
        gateway={},
        profiles={},
        config_echo={},
        findings=items,
    )
    plain = node.to_dict()
    assert "findings_suppressed" not in plain
    assert {item["rule"] for item in plain["findings"]} >= {"ticker_silent", "scheduler_alive"}

    filtered = node.to_dict(no_suppressed=True)
    assert [item["rule"] for item in filtered["findings_suppressed"]] == ["ticker_silent"]
    assert "ticker_silent" not in {item["rule"] for item in filtered["findings"]}
    # Same key set as every other document apart from the one suppression key.
    assert set(filtered) - set(plain) == {"findings_suppressed"}
