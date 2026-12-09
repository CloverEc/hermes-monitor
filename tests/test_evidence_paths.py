"""Every finding's evidence paths must resolve inside the published snapshot document.

CI guard for DESIGN §5.8 [RV-M2 M2-M6]: the evidence-path grammar is normative, so a
finding that cites an invented root (``thresholds.*``, ``state.*``, ``computed.*``) or a
list index that does not exist is a user-visible bug, not a cosmetic wart.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any

import pytest

import hermes_fleetwatch.core.rules as rules
from hermes_fleetwatch.core.config import ThresholdsCfg
from hermes_fleetwatch.core.evidence import EvidencePathError, join, resolve
from hermes_fleetwatch.core.rules import evaluate_findings

NOW = 1_800_000_000


def env(signal: str, value: Any = None, *, state: str = "ok") -> dict[str, Any]:
    return {
        "signal": signal,
        "state": state,
        "value": value,
        "reason": "" if state == "ok" else "unreachable",
        "code": None,
        "read_at": NOW,
        "source": "test",
        "staleness_s": 0,
        "schema_version": 1,
    }


def task(task_id: str, **extra: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": task_id,
        "status": "ready",
        "assignee": None,
        "block_kind": None,
        "claim_lock": None,
        "claim_expires": None,
        "last_heartbeat_at": None,
        "created_at": NOW - 90_000,
        "workspace_path": f"/ws/{task_id}",
    }
    row.update(extra)
    return row


def rich_document() -> dict[str, Any]:
    tasks = [
        task("t1", claim_expires=NOW - 60),
        task("t2", status="blocked", block_kind=None, created_at=NOW - 200_000),
        task(
            "t3",
            status="running",
            assignee="worker",
            claim_lock="w1",
            claim_expires=NOW + 600,
            last_heartbeat_at=NOW - 99_999,
        ),
        task("t4", status="done", workspace_path="/ws/gone"),
    ]
    boards = {
        "b1": {
            "events": env(
                "kanban.events",
                {
                    "rows": [
                        {"id": 1, "kind": "reclaimed", "task_id": "t1", "created_at": NOW - 60},
                        {"id": 2, "kind": "spawn_failed", "task_id": "t4", "created_at": NOW - 5},
                    ],
                    "total": 2,
                    "limit": 500,
                    "truncated": False,
                },
            ),
            "tasks": env(
                "kanban.tasks",
                {
                    "rows": tasks,
                    "total": len(tasks),
                    "limit": 500,
                    "truncated": False,
                },
            ),
        }
    }
    goals = env(
        "state.goals",
        {
            "rows": [
                {
                    "key": "goal:g1",
                    "session_id": "s1",
                    "profile": "p1",
                    "status": "active",
                    "last_verdict": "continue",
                    "last_turn_age_s": 5000,
                    "waiting_until": None,
                    "waiting_until_age_s": None,
                    "consecutive_parse_failures": 0,
                    "consecutive_transport_failures": 0,
                },
                {
                    "key": "goal:g2",
                    "session_id": "s2",
                    "profile": "p1",
                    "status": "waiting",
                    "last_verdict": "continue",
                    "last_turn_age_s": 1000,
                    "waiting_until": NOW - 2000,
                    "waiting_until_age_s": 2000,
                    "consecutive_parse_failures": 0,
                    "consecutive_transport_failures": 0,
                },
                {
                    "key": "goal:g3",
                    "session_id": "s3",
                    "profile": "p1",
                    "status": "waiting",
                    "last_verdict": "continue",
                    "last_turn_age_s": 10,
                    "waiting_until": NOW - 2000,
                    "waiting_until_age_s": 2000,
                    "consecutive_parse_failures": 2,
                    "consecutive_transport_failures": 0,
                },
            ]
        },
    )
    loops = env(
        "state.loops",
        {
            "rows": [
                {
                    "key": "loop:l1",
                    "session_id": "s1",
                    "profile": "p1",
                    "status": "running",
                    "next_due_age_s": 5000,
                    "max_ticks": 3,
                    "ticks_used": 3,
                }
            ]
        },
    )
    cron = env(
        "cron.status",
        {
            "cron": [
                {
                    "profile": "p1",
                    "exists": True,
                    "jobs": {
                        "exists": True,
                        "count": 1,
                        "error": None,
                        "detail": [
                            {
                                "id": "job-1",
                                "name": "nightly",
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
                        ],
                    },
                    "ticker_heartbeat": {
                        "exists": True,
                        "age_s": 99_999,
                        "content_age_s": 99_999,
                        "writer_pid": 111,
                        "writer_alive": False,
                    },
                    "ticker_last_success": {
                        "exists": True,
                        "age_s": 99_999,
                        "content_age_s": 99_999,
                        "error": None,
                    },
                    "executions": {
                        "exists": True,
                        "counts": {"completed": 4, "failed": 1, "missed": 0},
                        "total": 5,
                        "last_by_job": {
                            "job-1": {
                                "status": "failed",
                                "started_at": NOW - 99_999,
                                "age_s": 99_999,
                            }
                        },
                        "code": None,
                        "reason": None,
                    },
                    "locks": {
                        ".jobs.lock": {"exists": True, "age_s": 1},
                        ".tick.lock": {"exists": False, "age_s": None},
                    },
                }
            ]
        },
    )
    dispatch_guard = {
        "worker_processes": env(
            "dispatch.worker_processes",
            {
                "workers": [
                    {
                        "board": "b1",
                        "pid": 111,
                        "alive": True,
                        "last_heartbeat_at": NOW - 99_999,
                    }
                ]
            },
        ),
        "claim_without_assign": env(
            "dispatch.claim_without_assign",
            {"evidence": [{"board": "b1", "task_id": "t1"}], "count": 1},
        ),
        "auto_decompose": env(
            "dispatch.auto_decompose",
            {
                "count": 1,
                "exempted": 0,
                "effective_count": 1,
                "first_20": [{"task_id": "t1", "title": "x"}],
            },
        ),
        "config_drift": env(
            "dispatch.config_drift",
            {
                "path": "/home/config.yaml",
                "exists": True,
                "file_values": {
                    "auto_decompose": True,
                    "dispatch_in_gateway": True,
                    "dispatch_interval_seconds": 60,
                    "failure_limit": 2,
                },
                "effective_values": {"auto_decompose": True, "dispatch_in_gateway": False},
                "missing_keys": [],
                "effective_error": None,
                "note": "",
            },
        ),
    }
    worktrees = {
        "worktrees": env(
            "worktrees.status",
            {
                "board_count": 1,
                "boards": [
                    {
                        "board": "b1",
                        "workspaces_dir": "/ws",
                        "workspaces_dir_exists": True,
                        "workspaces": [
                            {
                                "path": "/ws/t1",
                                "exists": True,
                                "name": "t1",
                                "age_s": 10,
                            },
                            {
                                "path": "/ws/orphan",
                                "exists": True,
                                "name": "orphan",
                                "age_s": 10,
                            },
                        ],
                        "task_workspaces": env(
                            "worktrees.task_workspaces",
                            {"rows": [{"task_id": "t4", "workspace_path": "/ws/gone"}]},
                        ),
                        "repos": [
                            {
                                "name": "repo",
                                "registry": [
                                    {
                                        "name": "wt-a",
                                        "checkout_exists": False,
                                    }
                                ],
                            }
                        ],
                    }
                ],
            },
        )
    }
    profiles = {
        "profiles": env(
            "profiles.status",
            {
                "profiles": [
                    {
                        "name": "p1",
                        "active_sessions": {
                            "session_ids": [],
                            "age_s": 99_999,
                            "activity": "idle",
                            "error": None,
                        },
                    }
                ],
                "count": 1,
            },
        )
    }
    return {
        "boards": boards,
        "goals": goals,
        "loops": loops,
        "cron": cron,
        "dispatch_guard": dispatch_guard,
        "worktrees": worktrees,
        "profiles": profiles,
    }


def run(document: dict[str, Any], *, previous: dict[str, Any] | None = None) -> list[Any]:
    return evaluate_findings(
        node="n1",
        boards=document["boards"],
        goals=document["goals"],
        loops=document["loops"],
        cron=document["cron"],
        dispatch_guard=document["dispatch_guard"],
        worktrees=document["worktrees"]["worktrees"],
        thresholds=ThresholdsCfg(),
        now=NOW,
        previous_worktrees=previous,
        profiles=document["profiles"],
        poll_interval_s=60,
    )


def _failure(document: dict[str, Any], path: str) -> str | None:
    """Return ``None`` when ``path`` resolves, else the resolver's complaint.

    Deliberately never truth-tests the resolved value: ``0``, ``""`` and ``False`` are
    legitimate leaves (``writer_alive`` really is ``False``), so failure is reported by
    the exception and success by identity against ``None`` (m2d-04).
    """
    try:
        resolve(document, path)
    except EvidencePathError as exc:
        return f"{path}: {exc.detail}"
    return None


def test_every_fixture_finding_evidence_path_resolves() -> None:
    document = rich_document()
    previous = {
        "worktrees": env("worktrees.status", dict(document["worktrees"]["worktrees"]["value"]))
    }
    cases: list[tuple[dict[str, Any], list[Any]]] = [
        (document, run(document)),
        (document, run(document, previous=previous)),
    ]
    findings_total = 0
    checked = 0
    failures: list[str] = []
    for doc, findings in cases:
        assert findings, "fixture produced no findings at all"
        for finding in findings:
            assert finding["evidence"], f"{finding['rule']} carries no evidence at all"
            findings_total += 1
            for entry in finding["evidence"]:
                problem = _failure(doc, entry["path"])
                if problem is not None:
                    failures.append(f"{finding['rule']} -> {problem}")
                checked += 1
    assert failures == [], "unresolvable evidence paths:\n" + "\n".join(failures)
    assert findings_total > 20
    assert checked > 40


UNREADABLE_DOCUMENT = {
    "boards": {
        "b1": {
            "tasks": env("kanban.tasks", None, state="unreachable"),
            "events": env("kanban.events", None, state="unreachable"),
        }
    },
    "goals": env("state.goals", None, state="unreachable"),
    "loops": env("state.loops", None, state="unreachable"),
    "cron": env("cron.status", None, state="unreachable"),
    "dispatch_guard": {
        "worker_processes": env("dispatch.worker_processes", None, state="unreachable"),
        "claim_without_assign": env("dispatch.claim_without_assign", None, state="unreachable"),
        "auto_decompose": env("dispatch.auto_decompose", None, state="unreachable"),
        "config_drift": env("dispatch.config_drift", None, state="unreachable"),
    },
    "worktrees": {"worktrees": env("worktrees.status", None, state="unreachable")},
    "profiles": {
        "profiles": env(
            "profiles.status",
            {"profiles": [{"name": "p1", "active_sessions": {"error": "unreadable"}}]},
            state="unreachable",
        )
    },
}


def test_insufficient_evidence_paths_also_resolve() -> None:
    document = UNREADABLE_DOCUMENT
    findings = run(document)
    assert findings
    for finding in findings:
        for entry in finding["evidence"]:
            assert _failure(document, entry["path"]) is None, (finding["rule"], entry["path"])
    assert {finding["state"] for finding in findings} <= {"insufficient_evidence", "ok"}, (
        "unreadable inputs must never produce a firing finding"
    )


@pytest.mark.parametrize(
    "bad",
    [
        "thresholds.goal_stall_s",
        "state.goals.rows.status",
        "computed.heartbeat_age_s",
        "goals.value.rows[99].status",
        "boards.b1.tasks.rows[0].status",
    ],
)
def test_grammar_rejects_the_old_offenders(bad: str) -> None:
    document = rich_document()
    with pytest.raises(KeyError):
        resolve(document, bad)


def test_quoted_bracket_keys_are_addressable() -> None:
    # state.py keys the cron lock map by file name, so ``.jobs.lock`` is a real key.
    document = {"cron": {"value": {"cron": [{"locks": {".jobs.lock": {"age_s": 42}}}]}}}
    assert resolve(document, 'cron.value.cron[0].locks[".jobs.lock"].age_s') == 42
    assert resolve(document, "cron.value.cron[0].locks['.jobs.lock'].age_s") == 42


def test_quoted_keys_take_escapes_and_literal_brackets() -> None:
    document = {"m": {'a"b': 1, "x[y].z": 2, "p\\q": 3}}
    assert resolve(document, r'm["a\"b"]') == 1
    assert resolve(document, 'm["x[y].z"]') == 2
    assert resolve(document, r'm["p\\q"]') == 3


def test_join_quotes_dotted_keys_and_round_trips() -> None:
    document = {"cron": {"value": {"cron": [{"locks": {".jobs.lock": 1}}]}}}
    path = join("cron.value.cron[0].locks", ".jobs.lock")
    assert path == 'cron.value.cron[0].locks[".jobs.lock"]'
    assert resolve(document, path) == 1
    assert join("a", "b", 0, "c.d") == 'a.b[0]["c.d"]'


@pytest.mark.parametrize("bad", ["m[a.b]", 'm["a.b', 'm["a.b"].'])
def test_quoted_key_grammar_rejects_malformed_tokens(bad: str) -> None:
    with pytest.raises(KeyError):
        resolve({"m": {"a.b": 1}}, bad)


GRAMMAR = re.compile(r"^[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+(?:\[\d+\])*)*$")
ALLOWED_ROOTS = {
    "boards",
    "goals",
    "loops",
    "cron",
    "dispatch_guard",
    "worktrees",
    "profiles",
}


def test_rules_source_only_builds_grammar_paths() -> None:
    """Cheap static guard: no literal evidence path may use an invented root."""

    source = Path(rules.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    seen = 0
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "_finding"
        ):
            continue
        for keyword in node.keywords:
            if keyword.arg != "evidence":
                continue
            for element in getattr(keyword.value, "elts", []):
                if not (isinstance(element, ast.Tuple) and element.elts):
                    continue
                head = element.elts[0]
                if isinstance(head, ast.Constant) and isinstance(head.value, str):
                    parts = [head.value]
                elif isinstance(head, ast.JoinedStr):
                    parts = [
                        value.value if isinstance(value, ast.Constant) else "0"
                        for value in head.values
                    ]
                else:
                    continue
                rendered = "".join(str(part) for part in parts) or "x"
                seen += 1
                assert GRAMMAR.match(rendered), f"bad evidence grammar: {rendered!r}"
                assert rendered.split(".")[0] in ALLOWED_ROOTS, (
                    f"invented evidence root: {rendered!r}"
                )
    assert seen >= 40


# --- m2d-04: a token built from an empty root used to be unparseable ------------------


def test_m2d04_join_refuses_a_root_it_cannot_parse() -> None:
    """``join("", 3)`` emitted ``[3]``, which ``resolve`` rejects as "empty" (m2d-04).

    The failure surfaced at publish time, far from the rule that built the token, and
    a rule whose evidence cannot resolve is a contract breach (§5.8), so the builder
    now refuses the root instead of emitting junk.
    """
    for bad in (3, -1, ".jobs.lock", "", "a[b]", 'a"b'):
        with pytest.raises(EvidencePathError):
            join("", bad)

    # A dotted key chain is still a legitimate root, and rooting first keeps every
    # other call shape unchanged.
    assert join("", "cron") == "cron"
    assert join("", "cron.value") == "cron.value"
    assert (
        join("cron.value.cron[0].locks", ".jobs.lock") == 'cron.value.cron[0].locks[".jobs.lock"]'
    )


@pytest.mark.parametrize(
    "args",
    [
        ("", "cron"),
        ("", "cron.value", 0),
        ("cron.value.cron", 0, "ticker_heartbeat", "content_age_s"),
        ("cron.value.cron[0].locks", ".jobs.lock", "age_s"),
        ("x", "a b", 2, "c.d"),
        ("x", ""),
    ],
)
def test_m2d04_every_join_output_is_parseable(args: tuple[Any, ...]) -> None:
    """Whatever ``join`` returns must at least parse; resolution may still miss."""
    token = join(*args)
    with pytest.raises(EvidencePathError) as exc:
        resolve({}, token)
    # "missing key" proves the grammar accepted the token; "bad segment" or "empty or
    # dangling" would mean join emitted something the resolver cannot even parse.
    assert "missing key" in exc.value.detail, token


def test_m2d04_no_rule_roots_a_join_call_at_a_subscript_or_quoted_key() -> None:
    """Static backstop: literal roots passed to ``join`` must be key chains.

    Catches the same defect class at review time even for a rule whose branch the
    fixtures never execute.  Dynamic first arguments are skipped (best-effort).
    """
    tree = ast.parse(Path(rules.__file__).read_text(encoding="utf-8"))
    checked = 0
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
        if name != "join" or not node.args:
            continue
        first = node.args[0]
        if not (isinstance(first, ast.Constant) and isinstance(first.value, str)):
            continue
        checked += 1
        if first.value:
            assert re.fullmatch(r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*", first.value), first.value
        else:
            second = node.args[1] if len(node.args) > 1 else None
            assert (
                isinstance(second, ast.Constant)
                and isinstance(second.value, str)
                and re.fullmatch(r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*", second.value)
            ), "join('', ...) needs a literal key-chain root"
    assert checked >= 1
