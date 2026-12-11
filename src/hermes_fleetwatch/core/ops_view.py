"""Derived operational view for ``fleet_status`` (DESIGN §6.5, M3.1b).

This module is a *projection*: it reads nothing that the collectors have not already
read. The only extra read is the ``sessions`` table's activity columns, which is the
same ``state.db`` the session surface has shipped since M3a and the same
``COALESCE(last_activity_at, started_at)`` expression DESIGN §5.9 indexes.

The verdict machine is deliberately conservative. Every rule consumes a timestamp that
a collector observed; nothing is estimated. When the clock or the evidence is missing
the row says ``unknown`` with a code — never ``stopped``, because "nothing should be
running" is a claim that needs positive proof (DESIGN §6.5.3).

``AGENT_STATES`` is the closed verdict vocabulary. ``AGENT_REASON_CODES`` is the closed
``reason_code`` vocabulary for those rows. The latter is separate from
:data:`hermes_fleetwatch.core.ERROR_STATES` because a row may be ``stalled`` — a state
the envelope contract (DESIGN §3.2) intentionally does not have.
"""

from __future__ import annotations

import sqlite3
import tempfile
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Final

from . import is_platform_skip
from .config import Config
from .proc import pid_alive as default_pid_alive
from .profiles import session_activity
from .sqlite_ro import columns_of, read_db

__all__ = [
    "AGENT_REASON_CODES",
    "AGENT_STATES",
    "build_ops_view",
]

#: Closed verdict vocabulary (DESIGN §6.5.1). ``stalled`` is a row state only; envelopes
#: keep the §3.2 five.
AGENT_STATES: Final[tuple[str, ...]] = ("running", "waiting", "stalled", "stopped", "unknown")

#: Closed ``reason_code`` vocabulary for agent rows. Codes that can also annotate an
#: envelope live in ``core.ERROR_STATES``; the rest are row-only and are listed here so a
#: consumer never sees an ad-hoc string.
AGENT_REASON_CODES: Final[frozenset[str]] = frozenset(
    {
        # Envelope-legal codes reused on rows.
        "E_ACTIVITY_UNAVAILABLE",
        "E_AGENT_EVIDENCE_INSUFFICIENT",
        "E_GATEWAY_PID_AMBIGUOUS",
        "E_GATEWAY_UNKNOWN",
        "E_GOAL_CLOCK_MISSING",
        "E_GOAL_SECTION_UNREADABLE",
        "E_LAST_ACTIVITY_UNAVAILABLE",
        "E_LOOP_CLOCK_MISSING",
        "E_LOOP_SECTION_UNREADABLE",
        "E_TASK_INDEX_UNREADABLE",
        # Row-only verdict codes.
        "E_GOAL_IDLE",
        "E_LOOP_OVERDUE",
        "E_REASON_INSUFFICIENT",
        "E_REASON_STALE",
        "E_REASON_UNKNOWN",
        "E_ARCHIVED_SESSION",
        "E_WAIT_BARRIER_EXPIRED",
        "E_WAIT_GRACE",
        "E_WAIT_ON_PROCESS",
        "E_WAIT_SCHEDULED",
        "E_WAIT_UNBACKED",
        "E_WORK_INACTIVE",
    }
)

#: Mirrors ``core.rules.ACTIVE_GOAL_STATUSES`` / ``LIVE_TASK_STATUSES`` (PR #9 owns
#: ``core/rules.py``; importing it would tie this module to that branch's edits, so the
#: two literals are duplicated here and pinned by tests).
_ACTIVE_GOAL_STATUSES: Final[frozenset[str]] = frozenset({"running", "active"})
_LIVE_TASK_STATUSES: Final[frozenset[str]] = frozenset({"running", "review"})

_READABLE: Final[frozenset[str]] = frozenset({"ok", "empty"})
_DEFAULT_PROFILE: Final = "default"


def _iso(value: float | int | None) -> str | None:
    """RFC3339 UTC on the wire; ``None`` stays ``None`` (never a placeholder)."""
    if value is None:
        return None
    return datetime.fromtimestamp(float(value), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _age(read_at: float, value: float | int | None) -> int | None:
    """Age of an observed timestamp; clamped at 0, never negative."""
    if value is None:
        return None
    return max(0, int(read_at - float(value)))


def _profile_of(value: Any) -> str:
    if not isinstance(value, str) or not value or value == "default":
        return _DEFAULT_PROFILE
    return value


def _state_of(section: Any, key: str) -> str:
    """Envelope state of a ``{key: envelope}`` section, or ``unknown``."""
    if isinstance(section, dict):
        env = section.get(key)
        if isinstance(env, dict) and isinstance(env.get("state"), str):
            return str(env["state"])
        if isinstance(section.get("state"), str) and "value" in section:
            return str(section["state"])
    return "unknown"


def _rows_of(section: Any, key: str) -> list[dict[str, Any]]:
    if not isinstance(section, dict):
        return []
    # ``NodeSnapshot`` stores most sections as an envelope already (``signal``/``value``),
    # while a few are keyed one level up (``{"profiles": envelope}``). Accept both.
    env = section if isinstance(section.get("value"), dict) else section.get(key)
    if not isinstance(env, dict):
        return []
    value = env.get("value")
    if not isinstance(value, dict):
        return []
    rows = value.get("rows")
    if not isinstance(rows, list):
        rows = value.get(key)
    if not isinstance(rows, list):
        rows = next((v for v in value.values() if isinstance(v, list)), None)
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, dict)]


def _pid(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value > 0 else None


def _float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _worst(states: list[str]) -> str:
    for bad in ("unreachable", "unknown", "stale"):
        if bad in states:
            return bad
    return "ok"


# --- gateway --------------------------------------------------------------------------


def _gateway_view(gateway: dict[str, Any], read_at: int) -> dict[str, Any]:
    """Project ``gateway.consensus|topology|state|lifecycle|pid`` into one block.

    ``state`` is only ever ``running`` or ``unknown``: a gateway that answers with fewer
    than two fresh agreeing signals is not "down", it is unknown (DESIGN §6.5.1).
    """
    consensus = gateway.get("gateway.consensus") if isinstance(gateway, dict) else None
    topology = gateway.get("gateway.topology") if isinstance(gateway, dict) else None
    state_env = gateway.get("gateway.state") if isinstance(gateway, dict) else None
    lifecycle = gateway.get("gateway.lifecycle") if isinstance(gateway, dict) else None
    pid_env = gateway.get("gateway.pid") if isinstance(gateway, dict) else None

    c_value = consensus.get("value") if isinstance(consensus, dict) else None
    c_value = c_value if isinstance(c_value, dict) else {}
    t_value = topology.get("value") if isinstance(topology, dict) else None
    t_value = t_value if isinstance(t_value, dict) else {}
    s_value = state_env.get("value") if isinstance(state_env, dict) else None
    s_value = s_value if isinstance(s_value, dict) else {}
    p_value = pid_env.get("value") if isinstance(pid_env, dict) else None
    p_value = p_value if isinstance(p_value, dict) else {}

    running = c_value.get("state") == "running"
    per_gateway = c_value.get("per_gateway")
    live_pids = t_value.get("live_pids")
    live = [pid for pid in live_pids if _pid(pid)] if isinstance(live_pids, list) else []

    pid = _pid(c_value.get("pid"))
    code: str | None = None
    reason = ""
    if running:
        reason = str(consensus.get("reason") or "") if isinstance(consensus, dict) else ""
        if pid is None and len(live) > 1:
            code = "E_GATEWAY_PID_AMBIGUOUS"
            reason = (
                f"{len(live)} live gateway pids; a single pid is not attributable — see per_gateway"
            )
    else:
        code = "E_GATEWAY_UNKNOWN"
        reason = str(consensus.get("reason") or "") if isinstance(consensus, dict) else ""

    # alive: true on consensus; false only when a boot record exists and nothing is live.
    boot = isinstance(lifecycle, dict) and lifecycle.get("state") in _READABLE
    if running:
        alive: bool | None = True
    elif live:
        alive = None
        if code is None:
            code = "E_GATEWAY_UNKNOWN"
    elif boot:
        alive = False
    else:
        alive = None
        code = code or "E_GATEWAY_UNKNOWN"

    if "alive" in p_value:
        pid_liveness: str | None = "alive" if p_value.get("alive") else "dead"
    else:
        pid_liveness = "alive" if pid is not None and pid in live else None

    # version: a fresh state.json is the only source. A stale read may still be echoed,
    # but it is labelled stale; an unreadable one is null, never a guess.
    version: str | None = None
    version_state: str = "unknown"
    version_code: str | None = "E_VERSION_UNAVAILABLE"
    state_state = state_env.get("state") if isinstance(state_env, dict) else None
    if isinstance(s_value, dict) and state_state in _READABLE:
        raw_version = s_value.get("code_version") or s_value.get("code_sha")
        if isinstance(raw_version, str) and raw_version:
            version = raw_version
            version_state = "ok"
            version_code = None
    elif isinstance(s_value, dict) and state_state == "stale":
        raw_version = s_value.get("code_version") or s_value.get("code_sha")
        if isinstance(raw_version, str) and raw_version:
            version = raw_version
            version_state = "stale"
            version_code = "E_VERSION_STALE"

    if pid_liveness == "dead" and running:
        pid_liveness = "dead"

    return {
        "state": "running" if running else "unknown",
        "alive": alive,
        "pid": pid,
        "pid_liveness": pid_liveness,
        "version": version,
        "version_state": version_state,
        "version_code": version_code,
        "per_gateway": per_gateway if isinstance(per_gateway, dict) else {},
        "reason_code": code,
        "reason": reason,
        "read_at": _iso(read_at),
        "age_s": 0,
    }


# --- host -----------------------------------------------------------------------------


def _host_block(node: Any, read_at: int) -> dict[str, Any]:
    identity = node.node.get("value") if isinstance(node.node, dict) else None
    identity = identity if isinstance(identity, dict) else {}
    host = identity.get("hostname")
    host = host if isinstance(host, str) and host else "unknown"
    states = []
    for env in _envelopes(node):
        if not isinstance(env, dict):
            continue
        st = str(env.get("state"))
        #: FM-31f: a platform-skipped probe (``is_platform_skip`` — a whitelisted
        #: signal whose channel the OS simply does not expose, e.g. macOS ``ps``
        #: environments behind dispatch_guard.worker_env) is unknown BY DESIGN, not a
        #: health fact. Counting it made a fully healthy macOS host report
        #: ``host_state: unknown`` forever, conflating probe availability with health
        #: judgement. It stays visible inside its own section and leaves every host-level
        #: aggregate (this vote, the fleet row state, the tool envelope _aggregate).
        if is_platform_skip(env):
            continue
        states.append(st)
    host_state = _worst(states)
    count = len(states)
    if host_state == "unreachable":
        code: str | None = "E_HOST_UNREACHABLE"
        reason = f"{states.count('unreachable')} of {count} signals are unreachable"
    elif host_state in ("unknown", "stale"):
        code = "E_PARTIAL_NODE"
        reason = f"{states.count(host_state)} of {count} signals are {host_state}"
    else:
        code = None
        reason = ""
    return {
        "name": host,
        "host_state": host_state,
        "state": host_state,
        "health": {
            "state": host_state,
            "code": code,
            "reason": reason,
            "last_good_at": None,  # no persisted last-good ledger in M3.1b
            "signal_count": count,
            "read_at": _iso(read_at),
            "age_s": 0,
        },
        "reason_code": code,
        "reason": reason,
        "read_at": _iso(read_at),
        "age_s": 0,
    }


def _envelopes(node: Any) -> list[dict[str, Any]]:
    from .snapshot import iter_envelopes

    return [env for env in iter_envelopes(node) if isinstance(env, dict)]


# --- session activity -----------------------------------------------------------------


def _session_rows(
    home: Path, profile: str, *, since: float, tmp_root: Path | None
) -> list[dict[str, Any]]:
    """Sessions of ``profile`` whose effective activity is within ``since``.

    Missing table/columns are a *skippable* absence (older state.db) and yield ``[]``;
    an unreadable database raises :class:`_SessionsUnreadable` so the caller can mark the
    profile's rows ``unknown`` instead of inventing ``stopped``.
    """
    if profile == _DEFAULT_PROFILE:
        db_path = home / "state.db"
    else:
        db_path = home / "profiles" / profile / "state.db"
    if not db_path.is_file():
        return []
    tmp_ctx: Any = None
    if tmp_root is None:
        tmp_ctx = tempfile.TemporaryDirectory(prefix="fleetwatch-ops-")
        tmp = Path(tmp_ctx.name)
    else:
        tmp = tmp_root
    try:
        # The single documented exception to envelopes-only aggregation: no collector
        # publishes session activity (``NodeSnapshot`` has no ``sessions`` section), and
        # ``core.sessions`` is the full-history collector with pagination and message
        # reads this projection must not pay for. ``read_db`` is SELECT-only under the
        # DESIGN §3.4 read-only ladder (opened ``mode=ro``; this module has no write
        # path), and the ``COALESCE(last_activity_at, started_at)`` activity — plus
        # ``archived`` — is the same expression ``core/sessions.py:1225``/``:1230`` ship.
        with read_db(db_path, tmp_root=tmp) as db:
            if not db.ok or db.conn is None:
                raise _SessionsUnreadable(db.reason or "state.db unreadable")
            cols = columns_of(db.conn, "sessions")
            if not cols:
                return []
            wanted = [
                c
                for c in ("id", "profile_name", "started_at", "last_activity_at", "archived")
                if c in cols
            ]
            if "id" not in wanted:
                return []
            sql = (
                "SELECT "
                + ", ".join(wanted)
                + " FROM sessions WHERE COALESCE(last_activity_at, started_at) >= ?"
            )
            try:
                raw = db.conn.execute(sql, (float(since),)).fetchall()
            except sqlite3.Error as exc:  # pragma: no cover - defensive
                raise _SessionsUnreadable(f"sessions read failed: {exc}") from None
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()

    out: list[dict[str, Any]] = []
    for row in raw:
        record = dict(zip(wanted, row, strict=False))
        sid = record.get("id")
        if not isinstance(sid, str) or not sid:
            continue
        profile_name = record.get("profile_name")
        if profile_name not in (None, "", _DEFAULT_PROFILE) and (
            _profile_of(profile_name) != profile
        ):
            continue
        started = _float(record.get("started_at"))
        activity = _float(record.get("last_activity_at"))
        out.append(
            {
                "id": sid,
                "started_at": started,
                "last_activity_at": activity,
                "effective_activity_at": activity if activity is not None else started,
                "archived": bool(record.get("archived") or 0),
            }
        )
    return out


class _SessionsUnreadable(Exception):
    """``state.db`` could not be read; the profile's rows become unknown, never stopped."""


# --- tasks ----------------------------------------------------------------------------


def _live_tasks(node: Any, profile: str) -> tuple[list[dict[str, Any]], str]:
    """Live board tasks assigned to ``profile`` plus the aggregate task-index state."""
    states: list[str] = []
    tasks: list[dict[str, Any]] = []
    boards = node.boards if isinstance(getattr(node, "boards", None), dict) else {}
    for slug, sections in boards.items():
        if not isinstance(sections, dict):
            continue
        tasks_env = sections.get("tasks")
        states.append(str(tasks_env.get("state")) if isinstance(tasks_env, dict) else "unknown")
        for row in _rows_of(sections, "tasks"):
            if str(row.get("status") or "").lower() not in _LIVE_TASK_STATUSES:
                continue
            if _profile_of(row.get("assignee")) != profile:
                continue
            tasks.append({"board": slug, **row})
    if not states:
        return tasks, "empty"
    if any(state not in _READABLE for state in states):
        return tasks, _worst(states)
    return tasks, "ok"


# --- verdict --------------------------------------------------------------------------


def _backed_wait(goal: dict[str, Any], read_at: int, pid_alive: Callable[[int], bool]) -> bool:
    """Mechanical backing for a parked goal: a future deadline or a live pid."""
    until = _float(goal.get("waiting_until"))
    if until is not None and until > read_at:
        return True
    pid = _pid(goal.get("waiting_on_pid"))
    return pid is not None and pid_alive(pid)


def _within_grace(goal: dict[str, Any], read_at: int, grace_s: int) -> bool:
    since = _float(goal.get("waiting_since"))
    if since is None:
        return False
    return (read_at - since) <= grace_s


def _verdict(
    *,
    profile: str,
    session_id: str | None,
    profile_level: bool,
    activity: str,
    activity_known: bool,
    active_ids: list[str],
    errors: list[str],
    sections: dict[str, str],
    goals: list[dict[str, Any]],
    loops: list[dict[str, Any]],
    tasks: list[dict[str, Any]],
    archived: bool,
    last_activity_ts: float | None,
    cfg: Config,
    read_at: int,
    pid_alive: Callable[[int], bool],
) -> tuple[str, str, str | None, str]:
    """Return ``(state, why, reason_code, reason)``; first match wins (DESIGN §6.5.3)."""
    th = cfg.thresholds

    # R0 — insufficient evidence. A verdict is never guessed from an unreadable section.
    for key, code in (
        ("goals", "E_GOAL_SECTION_UNREADABLE"),
        ("loops", "E_LOOP_SECTION_UNREADABLE"),
        ("tasks", "E_TASK_INDEX_UNREADABLE"),
    ):
        state = sections.get(key, "empty")
        if state not in _READABLE:
            return (
                "unknown",
                "UNK_SECTION",
                code,
                f"{key} section is {state}; no verdict can be derived without it",
            )
    if errors:
        return ("unknown", "UNK_SECTION", "E_AGENT_EVIDENCE_INSUFFICIENT", errors[0])

    active_goals = [g for g in goals if str(g.get("status") or "").lower() in _ACTIVE_GOAL_STATUSES]
    waiting_goals = [g for g in goals if str(g.get("status") or "").lower() == "waiting"]
    running_loops = [
        lp for lp in loops if str(lp.get("status") or "").lower() in _ACTIVE_GOAL_STATUSES
    ]
    overdue_limit = 3 * int(th.loop_ticker_s)

    # R0 (cont.) — a clock the rule needs is missing.
    for goal in active_goals:
        if _float(goal.get("last_turn_at")) is None or goal.get("last_turn_age_s") is None:
            return (
                "unknown",
                "UNK_CLOCK",
                "E_GOAL_CLOCK_MISSING",
                "active goal has no last_turn_at; idle age cannot be computed",
            )
    for loop in running_loops:
        if _float(loop.get("next_due_at")) is None or loop.get("next_due_age_s") is None:
            return (
                "unknown",
                "UNK_CLOCK",
                "E_LOOP_CLOCK_MISSING",
                "running loop has no next_due_at; overdue age cannot be computed",
            )

    # An archived session is the one proof of "nothing should run" that precedes activity.
    if archived:
        return (
            "stopped",
            "STOP_ARCHIVED",
            "E_ARCHIVED_SESSION",
            "session is archived; no work should run",
        )

    # R1 — stalled.
    for goal in active_goals:
        age = goal.get("last_turn_age_s")
        if (
            isinstance(age, int)
            and age > int(th.agent_goal_stall_s)
            and not _backed_wait(goal, read_at, pid_alive)
        ):
            return (
                "stalled",
                "STALL_GOAL_IDLE",
                "E_GOAL_IDLE",
                f"active goal idle {age}s > agent_goal_stall_s {th.agent_goal_stall_s}s "
                "with no future deadline and no live waiting_on_pid",
            )
    for goal in waiting_goals:
        until = _float(goal.get("waiting_until"))
        pid = _pid(goal.get("waiting_on_pid"))
        if until is not None and until > 0:
            if until > read_at:
                return (
                    "waiting",
                    "WAIT_SCHEDULED",
                    "E_WAIT_SCHEDULED",
                    f"goal parked until {_iso(until)}",
                )
            if (read_at - until) > int(th.agent_barrier_grace_s):
                return (
                    "stalled",
                    "STALL_WAIT_BARRIER",
                    "E_WAIT_BARRIER_EXPIRED",
                    f"waiting_until {_iso(until)} passed {int(read_at - until)}s ago "
                    f"(> agent_barrier_grace_s {th.agent_barrier_grace_s}s)",
                )
            # Barrier just passed: the grace window is running, so this is still a
            # mechanically backed wait rather than an unbacked one.
            return (
                "waiting",
                "WAIT_BARRIER_GRACE",
                "E_WAIT_GRACE",
                f"waiting_until {_iso(until)} passed {int(read_at - until)}s ago, inside "
                f"agent_barrier_grace_s {th.agent_barrier_grace_s}s",
            )
        if pid is not None and pid_alive(pid):
            continue
        reason_text = goal.get("waiting_reason")
        if (
            isinstance(reason_text, str)
            and reason_text.strip()
            and _within_grace(goal, read_at, int(th.agent_barrier_grace_s))
        ):
            continue
        return (
            "stalled",
            "STALL_WAIT_UNVERIFIED",
            "E_WAIT_UNBACKED",
            "status=waiting with no future waiting_until, no live waiting_on_pid and "
            "no waiting_reason inside the barrier grace window",
        )
    for loop in running_loops:
        age = loop.get("next_due_age_s")
        if isinstance(age, int) and age >= overdue_limit:
            return (
                "stalled",
                "STALL_LOOP_OVERDUE",
                "E_LOOP_OVERDUE",
                f"loop overdue {age}s >= 3 x loop_ticker_s ({overdue_limit}s)",
            )

    # R2 — waiting needs mechanical backing, never a bare status string.
    for goal in waiting_goals + active_goals:
        until = _float(goal.get("waiting_until"))
        if until is not None and until > read_at:
            return (
                "waiting",
                "WAIT_SCHEDULED",
                "E_WAIT_SCHEDULED",
                f"goal parked until {_iso(until)}",
            )
        pid = _pid(goal.get("waiting_on_pid"))
        if pid is not None and pid_alive(pid):
            return (
                "waiting",
                "WAIT_ON_PROCESS",
                "E_WAIT_ON_PROCESS",
                f"waiting_on_pid {pid} is alive",
            )
        reason_text = goal.get("waiting_reason")
        if (
            isinstance(reason_text, str)
            and reason_text.strip()
            and _within_grace(goal, read_at, int(th.agent_barrier_grace_s))
        ):
            return (
                "waiting",
                "WAIT_USER_INPUT",
                "E_WAIT_GRACE",
                "free-text waiting_reason inside the barrier grace window",
            )

    # R3 — running needs a positive activity signal.
    if (
        activity_known
        and session_id is not None
        and activity == "busy"
        and session_id in active_ids
    ):
        return ("running", "RUN_ACTIVE_SESSION", None, "session id is in active_sessions.json")
    for goal in active_goals:
        age = goal.get("last_turn_age_s")
        if isinstance(age, int) and age <= int(th.agent_goal_stall_s):
            return (
                "running",
                "RUN_GOAL_TURN",
                None,
                f"active goal last turn {age}s ago",
            )
    for loop in running_loops:
        age = loop.get("next_due_age_s")
        if isinstance(age, int) and 0 <= age < overdue_limit:
            return (
                "running",
                "RUN_LOOP_TICK",
                None,
                f"loop next due {age}s ago, inside the 3 x loop_ticker_s window",
            )
    for task in tasks:
        pid = _pid(task.get("worker_pid"))
        heartbeat_age = _age(read_at, _float(task.get("last_heartbeat_at")))
        if (
            pid is not None
            and pid_alive(pid)
            and heartbeat_age is not None
            and heartbeat_age <= int(th.heartbeat_stale_s)
        ):
            return (
                "running",
                "RUN_TASK_WORKER",
                None,
                f"task {task.get('id')} worker pid {pid} alive (heartbeat {heartbeat_age}s ago)",
            )
    last_age = _age(read_at, last_activity_ts)
    if (
        last_age is not None
        and last_age <= int(th.agent_stop_s)
        and (session_id is not None or tasks)
    ):
        return (
            "running",
            "RUN_RECENT_ACTIVITY",
            None,
            f"last activity {last_age}s ago (<= agent_stop_s {th.agent_stop_s}s)",
        )

    # R4 — stopped needs positive proof that nothing should be running.
    if (
        not active_goals
        and not waiting_goals
        and not running_loops
        and not tasks
        and activity_known
        and (session_id is None or session_id not in active_ids)
    ):
        pids = [_pid(g.get("waiting_on_pid")) for g in goals]
        alive_pids = [pid for pid in pids if pid is not None and pid_alive(pid)]
        if last_age is not None and last_age > int(th.agent_stop_s) and not alive_pids:
            return (
                "stopped",
                "STOP_NO_ACTIVE_WORK",
                "E_REASON_STALE",
                f"no active goal/loop/task, not in active_sessions, last activity {last_age}s "
                f"ago (> agent_stop_s {th.agent_stop_s}s), no probed pid alive",
            )

    # R4 (mechanical) — every goal/loop attached to this session is paused/terminal:
    # that is positive evidence nothing should run, so it outranks activity age.
    if (
        not tasks
        and not active_goals
        and not waiting_goals
        and not running_loops
        and (goals or loops)
    ):
        return (
            "stopped",
            "STOP_INACTIVE_WORK",
            "E_WORK_INACTIVE",
            "every goal/loop attached to this session is paused or terminal",
        )

    # R5 — no rule matched. ``UNK_NO_RULE`` is a spec bug on a well-formed corpus and is
    # asserted absent there; at runtime it is still an honest ``unknown``.
    if profile_level:
        return (
            "unknown",
            "UNK_NO_SESSION",
            "E_AGENT_EVIDENCE_INSUFFICIENT",
            "profile-level agent without a session cannot be attributed a verdict",
        )
    return (
        "unknown",
        "UNK_NO_RULE",
        "E_REASON_UNKNOWN",
        "no verdict rule matched the observed evidence",
    )


# --- assembly -------------------------------------------------------------------------


def build_ops_view(
    node: Any,
    cfg: Config,
    *,
    now: int | None = None,
    tmp_root: Path | None = None,
    pid_alive: Callable[[int], bool] = default_pid_alive,
) -> dict[str, Any]:
    """Build the additive ``host``/``gateway``/``profile_activity``/``agents`` blocks."""
    read_at = int(now if now is not None else getattr(node, "read_at", 0))
    home = Path(getattr(node, "home", "."))
    host = _host_block(node, read_at)
    gateway = _gateway_view(getattr(node, "gateway", {}) or {}, read_at)

    profiles_env_state = _state_of(node.profiles, "profiles")
    #: FM-31f (DESIGN §5.9): the session-derived DETAIL rows of this view —
    #: ``profile_activity`` entries and ``agents`` entries — are exposed only for
    #: profiles named in ``sessions.allow_profiles``, the same default-deny allowlist
    #: the session tools enforce. A non-allowlisted profile is counted, never named,
    #: reasoned, nor opened: the previous build enumerated every co-tenant's activity
    #: (and opened every ``state.db`` to compute per-profile agent verdicts) even when
    #: exactly one profile was allowlisted. The gateway-level profile INVENTORY on the
    #: fleet_status row (issue #6) is a distinct published contract and stays ungated.
    allowed = set(cfg.sessions.allow_profiles)
    profile_rows: list[dict[str, Any]] = []
    for row in _rows_of(node.profiles, "profiles"):
        name = _profile_of(row.get("name"))
        if name not in allowed:
            continue
        raw_sessions = row.get("active_sessions")
        sessions: dict[str, Any] = raw_sessions if isinstance(raw_sessions, dict) else {}
        activity = str(row.get("activity") or "unknown")
        profile_rows.append(
            {
                "profile": name,
                "activity": activity,
                "session_count": sessions.get("session_count"),
                "session_ids": sessions.get("session_ids") or [],
                "state": "unknown" if activity == "unknown" else activity,
                "read_at": _iso(read_at),
                "age_s": 0,
                "reason_code": "E_ACTIVITY_UNAVAILABLE" if activity == "unknown" else None,
                "reason": (
                    ""
                    if activity != "unknown"
                    else str(sessions.get("error") or "active_sessions unreadable")
                ),
            }
        )
    if _DEFAULT_PROFILE in allowed:
        default_activity = session_activity(home, _DEFAULT_PROFILE, read_at=read_at)
        profile_rows.insert(
            0,
            {
                "profile": _DEFAULT_PROFILE,
                "activity": default_activity.get("activity"),
                "session_count": default_activity.get("session_count"),
                "session_ids": default_activity.get("session_ids") or [],
                "state": default_activity.get("activity"),
                "read_at": _iso(read_at),
                "age_s": _age(read_at, default_activity.get("mtime")),
                "reason_code": (
                    None
                    if default_activity.get("activity") != "unknown"
                    else "E_ACTIVITY_UNAVAILABLE"
                ),
                "reason": str(default_activity.get("error") or ""),
            },
        )

    goals_state = _state_of(node.goals, "goals")
    loops_state = _state_of(node.loops, "loops")
    goal_rows = _rows_of(node.goals, "goals")
    loop_rows = _rows_of(node.loops, "loops")

    goals_by_profile: dict[str, list[dict[str, Any]]] = {}
    loops_by_profile: dict[str, list[dict[str, Any]]] = {}
    for row in goal_rows:
        goals_by_profile.setdefault(_profile_of(row.get("profile")), []).append(row)
    for row in loop_rows:
        loops_by_profile.setdefault(_profile_of(row.get("profile")), []).append(row)

    names = [row["profile"] for row in profile_rows]
    for name in list(goals_by_profile) + list(loops_by_profile):
        if name not in names:
            names.append(name)

    #: Every profile name this view could have derived rows from, gated or not. The
    #: hidden count must not depend on a gated source having been enumerated: a
    #: co-tenant that only appears in ``node.profiles`` (no goals/loops) still counts.
    all_profile_names: set[str] = set(names)
    all_profile_names.update(
        _profile_of(row.get("name")) for row in _rows_of(node.profiles, "profiles")
    )
    #: ``default`` is the host-level profile: it is not enumerated in ``node.profiles``
    #: yet its state.db and activity chain exist, so it must count when hidden.
    all_profile_names.add(_DEFAULT_PROFILE)
    hidden_profiles = sum(1 for n in all_profile_names if n and n not in allowed)

    since = read_at - int(cfg.thresholds.agent_activity_window_s)
    agents: list[dict[str, Any]] = []
    sessions_state = "ok"
    for name in names:
        if name not in allowed:
            continue
        activity_row = next((row for row in profile_rows if row["profile"] == name), None)
        activity = str(activity_row["state"]) if activity_row else "unknown"
        if activity_row is None:
            activity = "unknown"
        raw_ids = (activity_row or {}).get("session_ids") or []
        active_ids = [sid for sid in raw_ids if isinstance(sid, str)]
        activity_known = activity_row is not None and activity != "unknown"
        errors: list[str] = []
        # A missing ``active_sessions.json`` is not fatal: a session can still be
        # ``running`` on its own state.db activity or an active goal. It only means R3's
        # busy signal and R4's absence proof are unavailable, so a would-be ``stopped``
        # degrades to ``unknown``.

        profile_goal_rows = goals_by_profile.get(name, [])
        if any(isinstance(row.get("parse_error"), str) for row in profile_goal_rows):
            errors.append(f"a goal row of profile {name} has an unparseable payload")
        if any(isinstance(row.get("parse_error"), str) for row in loops_by_profile.get(name, [])):
            errors.append(f"a loop row of profile {name} has an unparseable payload")

        try:
            session_rows = _session_rows(home, name, since=since, tmp_root=tmp_root)
        except _SessionsUnreadable as exc:
            session_rows = []
            sessions_state = "unknown"
            errors.append(f"sessions table unreadable: {exc}")

        tasks, tasks_state = _live_tasks(node, name)
        sections = {"goals": goals_state, "loops": loops_state, "tasks": tasks_state}

        by_id: dict[str, dict[str, Any]] = {row["id"]: row for row in session_rows}
        candidates: list[str] = list(by_id)
        for goal in profile_goal_rows:
            sid = goal.get("session_id")
            if isinstance(sid, str) and sid and sid not in candidates:
                candidates.append(sid)
        for loop in loops_by_profile.get(name, []):
            sid = loop.get("session_id")
            if isinstance(sid, str) and sid and sid not in candidates:
                candidates.append(sid)
        for sid in active_ids:
            if sid not in candidates:
                candidates.append(sid)

        for sid in sorted(candidates):
            session = by_id.get(sid)
            goals = [g for g in profile_goal_rows if g.get("session_id") == sid]
            loops = [lp for lp in loops_by_profile.get(name, []) if lp.get("session_id") == sid]
            last_ts, last_source = _last_activity(session, goals, loops)
            archived = bool(session and session.get("archived"))
            state, why, code, reason = _verdict(
                profile=name,
                session_id=sid,
                profile_level=False,
                activity=activity,
                activity_known=activity_known,
                active_ids=active_ids,
                errors=errors,
                sections=sections,
                goals=goals,
                loops=loops,
                tasks=[],
                archived=archived,
                last_activity_ts=last_ts,
                cfg=cfg,
                read_at=read_at,
                pid_alive=pid_alive,
            )
            agents.append(
                _agent_row(
                    node_name=host["name"],
                    profile=name,
                    session_id=sid,
                    goals=goals,
                    loops=loops,
                    tasks=[],
                    state=state,
                    why=why,
                    code=code,
                    reason=reason,
                    last_ts=last_ts,
                    last_source=last_source,
                    archived=archived,
                    read_at=read_at,
                    pid_alive=pid_alive,
                )
            )

        # A profile-level row exists when live tasks carry evidence that cannot be
        # attributed to a session (kanban rows expose ``assignee``, never a session id),
        # or when live goals/loops carry no session id to hang them on.
        unattributed = [
            g
            for g in profile_goal_rows
            if g.get("session_id") is None
            and str(g.get("status") or "").lower() in (_ACTIVE_GOAL_STATUSES | {"waiting"})
        ] + [
            lp
            for lp in loops_by_profile.get(name, [])
            if lp.get("session_id") is None
            and str(lp.get("status") or "").lower() in _ACTIVE_GOAL_STATUSES
        ]
        if (
            tasks
            or unattributed
            or (not candidates and (profile_goal_rows or loops_by_profile.get(name)))
        ):
            row_goals = [g for g in unattributed if "next_due_at" not in g]
            row_loops = [g for g in unattributed if "next_due_at" in g]
            heartbeat_ts = max((_float(t.get("last_heartbeat_at")) or 0.0) for t in tasks)
            task_last = heartbeat_ts if heartbeat_ts > 0 else None
            if task_last is None:
                task_last, task_source = _last_activity(None, row_goals, row_loops)
            else:
                task_source = "task.last_heartbeat_at"
            state, why, code, reason = _verdict(
                profile=name,
                session_id=None,
                profile_level=True,
                activity=activity,
                activity_known=activity_known,
                active_ids=active_ids,
                errors=errors,
                sections=sections,
                goals=row_goals,
                loops=row_loops,
                tasks=tasks,
                archived=False,
                last_activity_ts=task_last,
                cfg=cfg,
                read_at=read_at,
                pid_alive=pid_alive,
            )
            agents.append(
                _agent_row(
                    node_name=host["name"],
                    profile=name,
                    session_id=None,
                    goals=row_goals,
                    loops=row_loops,
                    tasks=tasks,
                    state=state,
                    why=why,
                    code=code,
                    reason=reason,
                    last_ts=task_last,
                    last_source=task_source,
                    archived=False,
                    read_at=read_at,
                    pid_alive=pid_alive,
                )
            )

    limit = int(cfg.thresholds.agents_limit)
    agents_total = len(agents)
    #: FM-31f: the cap must not be discovery order. A head slice let one dormant
    #: co-tenant's alphabetical history crowd every actionable row off the page.
    #: Rank the actionable states first (running > waiting > stalled > unknown >
    #: stopped), then the freshest activity, then name/session_id for determinism.
    _state_rank = {"running": 0, "waiting": 1, "stalled": 2, "unknown": 3, "stopped": 4}

    def _agent_sort_key(row: dict[str, Any]) -> tuple[int, float, str, str]:
        ts = row.get("last_activity_ts")
        epoch = 0.0
        if isinstance(ts, str) and ts:
            try:
                epoch = (
                    datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ")
                    .replace(tzinfo=timezone.utc)
                    .timestamp()
                )
            except ValueError:
                epoch = 0.0
        return (
            _state_rank.get(str(row.get("state")), 3),
            -epoch,
            str(row.get("profile")),
            str(row.get("session_id")),
        )

    agents.sort(key=_agent_sort_key)
    #: M2/L1 (review): the cap never clips below one row, and the node's verdict is
    #: computed on the FULL scoped set BEFORE the display slice — a stale running
    #: agent cut off page one must not turn the node into "empty" or hide its unknown.
    limit = max(1, limit)
    truncated = agents_total > limit
    verdict_states = {row["state"] for row in agents}
    #: Nothing in common between sessions.allow_profiles and this node's inventory
    #: means NOTHING was examined — "empty" would claim a verified-empty fleet, which
    #: is exactly what docs/fleet-status.md forbids ("an empty list is never a
    #: verified-empty fleet"). Default-deny out of the box lands here.
    examined = bool(allowed & all_profile_names)
    agents = agents[:limit]

    if not agents_total:
        if host["host_state"] == "unreachable" or profiles_env_state not in _READABLE:
            agents_state = "unreachable"
        elif not examined:
            agents_state = "unknown"
        else:
            agents_state = "empty"
    else:
        #: FM-31f: the agents verdict reads the session data itself (row states +
        #: sessions readability), NOT ``host_state``. Host health answers "is this
        #: node degraded" (which after the H1 fix still counts real probe failures,
        #: e.g. the resources per-pid branch as E_PARTIAL_NODE); a degraded *other*
        #: channel says nothing about whether state.db rows were readable. Genuinely
        #: unreachable homes take the branch above.
        if "unknown" in verdict_states or sessions_state != "ok":
            agents_state = "unknown"
        else:
            agents_state = "ok"

    return {
        "host": host,
        "gateway": gateway,
        "profile_activity": profile_rows,
        "profile_activity_hidden": hidden_profiles,
        "profile_activity_note": (
            f"{hidden_profiles} profile(s) hidden by sessions.allow_profiles"
            if hidden_profiles
            else ""
        ),
        "agents": agents,
        "agents_total": agents_total,
        "agents_shown": len(agents),
        "agents_state": agents_state,
        "agents_truncated": truncated,
        "agents_truncated_reason": "E_AGENT_LIMIT_TRUNCATED" if truncated else None,
        "agents_next_action": (
            "fleet_agents returns the full allow-scoped set via cursor pagination"
            if truncated
            else ""
        ),
    }


def _last_activity(
    session: dict[str, Any] | None, goals: list[dict[str, Any]], loops: list[dict[str, Any]]
) -> tuple[float | None, str | None]:
    """DESIGN §6.5.3 chain: sessions -> goal.last_turn_at -> loop.last_tick_at -> null."""
    if session is not None:
        eff = _float(session.get("effective_activity_at"))
        if eff is not None:
            return eff, "sessions.effective_activity_at"
    for goal in goals:
        ts = _float(goal.get("last_turn_at"))
        if ts is not None:
            return ts, "goal.last_turn_at"
    for loop in loops:
        ts = _float(loop.get("last_tick_at"))
        if ts is not None:
            return ts, "loop.last_tick_at"
    return None, None


def _agent_row(
    *,
    node_name: str,
    profile: str,
    session_id: str | None,
    goals: list[dict[str, Any]],
    loops: list[dict[str, Any]],
    tasks: list[dict[str, Any]],
    state: str,
    why: str,
    code: str | None,
    reason: str,
    last_ts: float | None,
    last_source: str | None,
    archived: bool,
    read_at: int,
    pid_alive: Callable[[int], bool],
) -> dict[str, Any]:
    if state not in AGENT_STATES:  # pragma: no cover - internal invariant
        raise ValueError(f"unknown agent state {state!r}")
    if code is not None and code not in AGENT_REASON_CODES:  # pragma: no cover
        raise ValueError(f"unknown agent reason code {code!r}")
    goal = goals[0] if goals else None
    loop = loops[0] if loops else None
    barrier: dict[str, Any] | None = None
    if goal is not None and any(
        goal.get(key) is not None for key in ("waiting_until", "waiting_on_pid", "waiting_reason")
    ):
        pid = _pid(goal.get("waiting_on_pid"))
        until = _float(goal.get("waiting_until"))
        barrier = {
            "kind": "goal.wait",
            "waiting_until": _iso(until),
            "waiting_until_age_s": _age(read_at, until),
            "waiting_on_pid": pid,
            "waiting_on_pid_alive": pid_alive(pid) if pid is not None else None,
            "waiting_since": _iso(_float(goal.get("waiting_since"))),
            "waiting_reason": goal.get("waiting_reason"),
        }
    last_age = _age(read_at, last_ts)
    return {
        "agent_id": f"{node_name}|{profile}|{session_id or '-'}",
        "node": node_name,
        "host": node_name,
        "profile": profile,
        "session_id": session_id,
        "state": state,
        "why": why,
        "reason": reason,
        "reason_code": code,
        "last_activity_ts": _iso(last_ts),
        "last_activity_age_s": last_age,
        "last_activity_source": last_source,
        "last_activity_code": None if last_ts is not None else "E_LAST_ACTIVITY_UNAVAILABLE",
        "active_goal": _goal_ref(goal),
        "active_loop": _loop_ref(loop),
        "active_tasks": [str(task.get("id")) for task in tasks if task.get("id") is not None],
        "barrier": barrier,
        "archived": archived,
        "read_at": _iso(read_at),
        "age_s": 0,
    }


def _goal_ref(goal: dict[str, Any] | None) -> dict[str, Any] | None:
    if goal is None:
        return None
    return {
        "key": goal.get("key"),
        "status": goal.get("status"),
        "last_turn_at": _iso(_float(goal.get("last_turn_at"))),
        "last_turn_age_s": goal.get("last_turn_age_s"),
        "turns_used": goal.get("turns_used"),
        "max_turns": goal.get("max_turns"),
        "last_verdict": goal.get("last_verdict"),
    }


def _loop_ref(loop: dict[str, Any] | None) -> dict[str, Any] | None:
    if loop is None:
        return None
    return {
        "key": loop.get("key"),
        "status": loop.get("status"),
        "next_due_at": _iso(_float(loop.get("next_due_at"))),
        "next_due_age_s": loop.get("next_due_age_s"),
        "last_tick_at": _iso(_float(loop.get("last_tick_at"))),
        "ticks_used": loop.get("ticks_used"),
        "max_ticks": loop.get("max_ticks"),
    }
