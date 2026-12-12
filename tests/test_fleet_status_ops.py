"""M3.1b (§6.5) ``fleet_status`` operational layer — real collector pipeline.

Every test below drives :func:`status_document` end to end: a synthetic Hermes home on
disk, the shipped collectors (``state``, ``profiles``, ``sessions``, ``kanban``,
``gateway``), then the row assembly. No collector is stubbed and no fixture is hand-fed
to ``ops_view`` — that module only ever sees what the collectors returned, which is the
property §6.5.1 asks the acceptance criteria to prove.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from hermes_fleetwatch.core import ENVELOPE_STATES
from hermes_fleetwatch.core.config import Config
from hermes_fleetwatch.core.ops_view import AGENT_REASON_CODES, AGENT_STATES, _host_block
from hermes_fleetwatch.mcp_server.tools import status_document
from tests.fixtures import build_hermes_home, write_sessions

NOW = 1_800_000_000

STATES = frozenset({"running", "waiting", "stalled", "stopped", "unknown"})


def _home(tmp_path: Path) -> Path:
    """The shipped synthetic home (runtime, boards, profiles, state.db)."""
    return build_hermes_home(tmp_path / "home", now=NOW)


def _db_path(home: Path, profile: str) -> Path:
    if profile == "default":
        return home / "state.db"
    return home / "profiles" / profile / "state.db"


def _seed_state(
    home: Path,
    profile: str,
    *,
    goals: dict[str, dict[str, Any]] | None = None,
    loops: dict[str, dict[str, Any]] | None = None,
) -> None:
    """Replace (not append to) the profile's goal:/loop: rows in ``state_meta``."""
    db_path = _db_path(home, profile)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS state_meta (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("DELETE FROM state_meta WHERE key LIKE 'goal:%' OR key LIKE 'loop:%'")
        for key, payload in list((goals or {}).items()) + list((loops or {}).items()):
            conn.execute(
                "INSERT INTO state_meta (key, value) VALUES (?, ?)", (key, json.dumps(payload))
            )
        conn.commit()
    finally:
        conn.close()


def _seed_active(home: Path, profile: str, session_ids: list[str]) -> None:
    """Write ``runtime/active_sessions.json`` (the authoritative busy/idle signal)."""
    base = home if profile == "default" else home / "profiles" / profile
    runtime = base / "runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    (runtime / "active_sessions.json").write_text(
        json.dumps({"sessions": [{"session_id": sid} for sid in session_ids]}), encoding="utf-8"
    )


def _row(
    home: Path,
    tmp_path: Path,
    *,
    thresholds: dict[str, Any] | None = None,
    allow: tuple[str, ...] = ("default", "maint", "chief"),
) -> dict[str, Any]:
    #: FM-31f: ``profile_activity``/``agents`` rows are session-derived detail and are
    #: only produced for profiles named in ``sessions.allow_profiles``. The fixtures
    #: seed exactly these three profiles, so the shared helper grants them explicitly;
    #: scope tests override ``allow`` to exercise the deny side.
    mapping: dict[str, Any] = {"homes": [str(home)], "sessions": {"allow_profiles": list(allow)}}
    if thresholds:
        mapping["thresholds"] = thresholds
    doc = status_document(Config.from_mapping(mapping), now=NOW, tmp_root=tmp_path / "tmp")
    nodes = doc["value"]["nodes"]
    assert len(nodes) == 1
    return nodes[0]


def _agent(row: dict[str, Any], profile: str, session_id: str) -> dict[str, Any]:
    matches = [
        a for a in row["agents"] if a["profile"] == profile and a["session_id"] == session_id
    ]
    assert len(matches) == 1, matches
    return matches[0]


def _agents(row: dict[str, Any], profile: str | None = None) -> list[dict[str, Any]]:
    agents = row["agents"]
    if profile is None:
        return agents
    return [agent for agent in agents if agent["profile"] == profile]


# --- state machine -------------------------------------------------------------------


def test_every_state_is_reachable_by_constructed_evidence(tmp_path: Path) -> None:
    """R0–R4 each fire on real evidence, and no row ever reaches the R5 fallback."""
    home = _home(tmp_path)

    # waiting: goal parked on a future deadline (mechanical backing).
    _seed_state(
        home,
        "maint",
        goals={
            "goal:s_wait": {
                "status": "running",
                "turns_used": 2,
                "max_turns": 20,
                "last_turn_at": NOW - 7200,
                "waiting_until": NOW + 600,
            }
        },
    )
    write_sessions(
        home,
        [
            {
                "id": "s_wait",
                "profile_name": "maint",
                "started_at": NOW - 9000,
                "last_activity_at": NOW - 7200,
                "archived": 0,
            }
        ],
        profile="maint",
    )
    _seed_active(home, "maint", [])

    # running: a session whose last activity is inside the window.
    write_sessions(
        home,
        [
            {
                "id": "s_run",
                "profile_name": "default",
                "started_at": NOW - 900,
                "last_activity_at": NOW - 60,
                "archived": 0,
            }
        ],
    )
    _seed_active(home, "default", [])

    # stopped: archived session (positive proof nothing should run).
    write_sessions(
        home,
        [
            {
                "id": "s_arch",
                "profile_name": "chief",
                "started_at": NOW - 9000,
                "last_activity_at": NOW - 5000,
                "archived": 1,
            }
        ],
        profile="chief",
    )
    _seed_active(home, "chief", [])

    row = _row(home, tmp_path)
    by_session = {(a["profile"], a["session_id"]): a for a in row["agents"]}

    assert by_session[("maint", "s_wait")]["state"] == "waiting"
    assert by_session[("maint", "s_wait")]["reason_code"] == "E_WAIT_SCHEDULED"
    assert by_session[("default", "s_run")]["state"] == "running"
    assert by_session[("chief", "s_arch")]["state"] == "stopped"
    assert by_session[("chief", "s_arch")]["reason_code"] == "E_ARCHIVED_SESSION"
    # The contract key `archived` is emitted, and it is true exactly on the row whose
    # verdict it produced — the flag is evidence, not a duplicate of the state.
    assert by_session[("chief", "s_arch")]["archived"] is True
    assert by_session[("maint", "s_wait")]["archived"] is False
    assert by_session[("default", "s_run")]["archived"] is False

    # stalled: same idle goal with the wait stripped (unbacked).
    _seed_state(
        home,
        "maint",
        goals={
            "goal:s_wait": {
                "status": "running",
                "turns_used": 2,
                "max_turns": 20,
                "last_turn_at": NOW - 7200,
            }
        },
    )
    row = _row(home, tmp_path)
    stalled = {(a["profile"], a["session_id"]): a for a in row["agents"]}[("maint", "s_wait")]
    assert stalled["state"] == "stalled"
    assert stalled["reason_code"] == "E_GOAL_IDLE"

    # unknown: an unreadable section is never guessed into `stopped`. The session id
    # stays in active_sessions, so the candidate comes from evidence that is still
    # readable while its goals/loops section is not.
    _seed_active(home, "maint", ["s_wait"])
    db_path = _db_path(home, "maint")
    db_path.write_bytes(b"not a sqlite database")
    row = _row(home, tmp_path)
    unknown = _agents(row, "maint")
    assert unknown, "a session candidate must still surface when its state.db is corrupt"
    assert {a["state"] for a in unknown} == {"unknown"}
    assert all(a["reason_code"] for a in unknown)

    seen = {a["state"] for a in row["agents"]}
    assert seen <= STATES
    assert {"running", "stopped", "unknown"} <= seen, seen
    assert not any(a["why"] == "UNK_NO_RULE" for a in row["agents"])


def test_archived_is_emitted_and_outranks_the_stall_rule(tmp_path: Path) -> None:
    """Archived is checked before R1: identical idle goals, archive decides the verdict.

    The row also carries the flag itself (``archived``), so the evidence behind
    ``E_ARCHIVED_SESSION`` is visible on the wire instead of being inferred from the code.
    """
    home = _home(tmp_path)
    idle_goal = {
        "status": "running",
        "turns_used": 2,
        "max_turns": 20,
        "last_turn_at": NOW - 7200,  # past agent_goal_stall_s (3600), no backing
    }
    # Control: a live session with that goal is stalled by R1.
    _seed_state(home, "maint", goals={"goal:s_idle": idle_goal})
    write_sessions(
        home,
        [
            {
                "id": "s_idle",
                "profile_name": "maint",
                "started_at": NOW - 9000,
                "last_activity_at": NOW - 7200,
                "archived": 0,
            }
        ],
        profile="maint",
    )
    _seed_active(home, "maint", [])
    # The same goal shape on an archived session: the archive short-circuits before R1.
    _seed_state(home, "chief", goals={"goal:s_arch": idle_goal})
    write_sessions(
        home,
        [
            {
                "id": "s_arch",
                "profile_name": "chief",
                "started_at": NOW - 9000,
                "last_activity_at": NOW - 7200,
                "archived": 1,
            }
        ],
        profile="chief",
    )
    _seed_active(home, "chief", [])

    row = _row(home, tmp_path)
    live = _agent(row, "maint", "s_idle")
    archived = _agent(row, "chief", "s_arch")

    assert live["archived"] is False
    assert live["state"] == "stalled"
    assert live["reason_code"] == "E_GOAL_IDLE"
    assert archived["archived"] is True
    assert archived["state"] == "stopped"
    assert archived["reason_code"] == "E_ARCHIVED_SESSION"
    for agent in row["agents"]:
        assert isinstance(agent["archived"], bool), agent


def test_mechanically_backed_wait_is_waiting_but_the_same_idle_is_stalled(
    tmp_path: Path,
) -> None:
    """The §6.5.2 distinction: identical idleness, different backing, different verdict."""
    home = _home(tmp_path)
    write_sessions(
        home,
        [
            {
                "id": "s_idle",
                "profile_name": "maint",
                "started_at": NOW - 9000,
                "last_activity_at": NOW - 7200,
                "archived": 0,
            }
        ],
        profile="maint",
    )
    _seed_active(home, "maint", [])

    _seed_state(
        home,
        "maint",
        goals={
            "goal:s_idle": {
                "status": "waiting",
                "turns_used": 1,
                "max_turns": 10,
                "last_turn_at": NOW - 7200,
                "waiting_since": NOW - 100,
                "waiting_reason": "operator will confirm the rollout window",
            }
        },
    )
    backed = _agent(_row(home, tmp_path), "maint", "s_idle")
    assert backed["state"] == "waiting"
    assert backed["reason_code"] == "E_WAIT_GRACE"

    # Drop only the backing: the goal, the session and the activity stay byte-identical.
    _seed_state(
        home,
        "maint",
        goals={
            "goal:s_idle": {
                "status": "waiting",
                "turns_used": 1,
                "max_turns": 10,
                "last_turn_at": NOW - 7200,
            }
        },
    )
    unbacked = _agent(_row(home, tmp_path), "maint", "s_idle")
    assert unbacked["state"] == "stalled"
    assert unbacked["reason_code"] == "E_WAIT_UNBACKED"


def test_expired_barrier_and_overdue_loop_are_stalled(tmp_path: Path) -> None:
    home = _home(tmp_path)
    _seed_state(
        home,
        "maint",
        goals={
            "goal:s_barrier": {
                "status": "waiting",
                "last_turn_at": NOW - 4000,
                "waiting_until": NOW - 500,
                "waiting_since": NOW - 4000,
            }
        },
    )
    _seed_state(
        home,
        "chief",
        loops={
            "loop:s_loop": {
                "status": "running",
                "next_due_at": NOW - 700,
                "last_tick_at": NOW - 700,
                "max_ticks": 10,
                "ticks_used": 3,
            }
        },
    )
    write_sessions(
        home,
        [
            {
                "id": "s_barrier",
                "profile_name": "maint",
                "started_at": NOW - 9000,
                "last_activity_at": NOW - 4000,
                "archived": 0,
            }
        ],
        profile="maint",
    )
    write_sessions(
        home,
        [
            {
                "id": "s_loop",
                "profile_name": "chief",
                "started_at": NOW - 9000,
                "last_activity_at": NOW - 700,
                "archived": 0,
            }
        ],
        profile="chief",
    )
    _seed_active(home, "maint", [])
    _seed_active(home, "chief", [])

    row = _row(home, tmp_path)
    agents = {(a["profile"], a["session_id"]): a for a in row["agents"]}
    barrier = agents[("maint", "s_barrier")]
    assert barrier["state"] == "stalled"
    assert barrier["reason_code"] == "E_WAIT_BARRIER_EXPIRED"
    loop = agents[("chief", "s_loop")]
    assert loop["state"] == "stalled"
    assert loop["reason_code"] == "E_LOOP_OVERDUE"


def test_stopped_requires_absence_from_active_sessions(tmp_path: Path) -> None:
    """R4: old activity alone is never enough — the session must not be active."""
    home = _home(tmp_path)
    write_sessions(
        home,
        [
            {
                "id": "s_gone",
                "profile_name": "maint",
                "started_at": NOW - 9000,
                "last_activity_at": NOW - 7200,
                "archived": 0,
            }
        ],
        profile="maint",
    )

    _seed_active(home, "maint", [])
    assert _agent(_row(home, tmp_path), "maint", "s_gone")["state"] == "stopped"

    # Same timestamps, but active_sessions says the session is alive: R3 wins.
    _seed_active(home, "maint", ["s_gone"])
    assert _agent(_row(home, tmp_path), "maint", "s_gone")["state"] == "running"


def test_unreachable_home_is_unknown_never_stopped(tmp_path: Path) -> None:
    missing = tmp_path / "does-not-exist"
    row = _row(missing, tmp_path)
    assert row["agents_state"] == "unreachable"
    assert row["host_state"] == "unreachable"
    assert row["host_reason"]["code"] == "E_HOST_UNREACHABLE"
    assert row["agents"] == []
    assert not [a for a in row["agents"] if a["state"] == "stopped"]


def test_unreadable_sessions_db_never_becomes_stopped(tmp_path: Path) -> None:
    home = _home(tmp_path)
    db_path = _db_path(home, "maint")
    db_path.write_bytes(b"garbage")
    row = _row(home, tmp_path)
    for agent in _agents(row, "maint"):
        assert agent["state"] != "stopped"


# --- activity chain ------------------------------------------------------------------


def test_last_activity_chain_prefers_session_then_goal_then_loop(tmp_path: Path) -> None:
    home = _home(tmp_path)
    write_sessions(
        home,
        [
            {
                "id": "s_chain",
                "profile_name": "maint",
                "started_at": NOW - 9000,
                "last_activity_at": NOW - 120,
                "archived": 0,
            }
        ],
        profile="maint",
    )
    _seed_active(home, "maint", [])
    _seed_state(
        home,
        "maint",
        goals={
            "goal:s_chain": {
                "status": "running",
                "last_turn_at": NOW - 900,
                "turns_used": 1,
                "max_turns": 5,
            }
        },
    )
    agent = _agent(_row(home, tmp_path), "maint", "s_chain")
    assert agent["last_activity_source"] == "sessions.effective_activity_at"
    assert agent["last_activity_ts"] == _fmt_iso(NOW - 120)
    assert agent["last_activity_age_s"] == 120
    assert agent["last_activity_code"] is None

    # With no session row, the goal's last turn is next in the chain.
    write_sessions(home, [], profile="maint")
    _seed_active(home, "maint", ["s_chain"])
    agent = _agent(_row(home, tmp_path), "maint", "s_chain")
    assert agent["last_activity_source"] == "goal.last_turn_at"
    assert agent["last_activity_ts"] == _fmt_iso(NOW - 900)

    # With neither, the loop's last tick; with none of the three, null + a code.
    _seed_state(home, "maint", goals={})
    _seed_state(
        home,
        "maint",
        loops={
            "loop:s_chain": {
                "status": "running",
                "next_due_at": NOW + 600,
                "last_tick_at": NOW - 300,
                "max_ticks": 5,
                "ticks_used": 1,
            }
        },
    )
    agent = _agent(_row(home, tmp_path), "maint", "s_chain")
    assert agent["last_activity_source"] == "loop.last_tick_at"
    assert agent["last_activity_ts"] == _fmt_iso(NOW - 300)

    _seed_state(home, "maint", loops={})
    _seed_active(home, "maint", ["s_chain"])
    agent = _agent(_row(home, tmp_path), "maint", "s_chain")
    assert agent["last_activity_ts"] is None
    assert agent["last_activity_code"] == "E_LAST_ACTIVITY_UNAVAILABLE"
    assert agent["last_activity_source"] is None


def _fmt_iso(epoch: int) -> str:
    """RFC3339 UTC, the wire form §6.5 specifies (``Z`` suffix, no microseconds)."""
    import datetime as _dt

    return _dt.datetime.fromtimestamp(epoch, _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def test_age_clamps_at_zero_and_waiting_until_is_compared_as_a_raw_float(
    tmp_path: Path,
) -> None:
    """A future timestamp can never produce a negative age on the wire."""
    home = _home(tmp_path)
    write_sessions(
        home,
        [
            {
                "id": "s_future",
                "profile_name": "maint",
                "started_at": NOW + 600,
                "last_activity_at": NOW + 600,
                "archived": 0,
            }
        ],
        profile="maint",
    )
    _seed_active(home, "maint", [])
    agent = _agent(_row(home, tmp_path), "maint", "s_future")
    assert agent["last_activity_age_s"] == 0

    # waiting_until is compared numerically against the read clock, never as a string:
    # NOW+1 is still the future even though it is only one second away.
    _seed_state(
        home,
        "maint",
        goals={
            "goal:s_future": {
                "status": "waiting",
                "last_turn_at": NOW - 10,
                "waiting_until": NOW + 1,
            }
        },
    )
    agent = _agent(_row(home, tmp_path), "maint", "s_future")
    assert agent["state"] == "waiting"
    assert agent["reason_code"] == "E_WAIT_SCHEDULED"


# --- config contract -----------------------------------------------------------------


def test_threshold_overrides_change_the_verdict(tmp_path: Path) -> None:
    home = _home(tmp_path)
    _seed_state(
        home,
        "maint",
        goals={
            "goal:s_slow": {
                "status": "running",
                "last_turn_at": NOW - 7200,
                "turns_used": 1,
                "max_turns": 10,
            }
        },
    )
    write_sessions(
        home,
        [
            {
                "id": "s_slow",
                "profile_name": "maint",
                "started_at": NOW - 9000,
                "last_activity_at": NOW - 7200,
                "archived": 0,
            }
        ],
        profile="maint",
    )
    _seed_active(home, "maint", [])

    default = _agent(_row(home, tmp_path), "maint", "s_slow")
    assert default["state"] == "stalled"

    raised = _agent(
        _row(home, tmp_path, thresholds={"agent_goal_stall_s": 9000}), "maint", "s_slow"
    )
    assert raised["state"] == "running"
    assert raised["last_activity_age_s"] == 7200

    # agent_stop_s gates the only path to `stopped`, so it must move too.
    _seed_state(home, "maint", goals={})
    _seed_active(home, "maint", [])
    assert _agent(_row(home, tmp_path), "maint", "s_slow")["state"] == "stopped"
    kept = _agent(_row(home, tmp_path, thresholds={"agent_stop_s": 9000}), "maint", "s_slow")
    assert kept["state"] == "running"


def test_reason_codes_are_closed_and_present_on_every_non_running_row(
    tmp_path: Path,
) -> None:
    home = _home(tmp_path)
    _seed_state(
        home,
        "maint",
        goals={
            "goal:s_bad": {
                "status": "running",
                "last_turn_at": NOW - 7200,
                "turns_used": 1,
                "max_turns": 10,
            }
        },
    )
    write_sessions(
        home,
        [
            {
                "id": "s_bad",
                "profile_name": "maint",
                "started_at": NOW - 9000,
                "last_activity_at": NOW - 7200,
                "archived": 0,
            }
        ],
        profile="maint",
    )
    _seed_active(home, "maint", [])
    row = _row(home, tmp_path)
    assert AGENT_STATES == ("running", "waiting", "stalled", "stopped", "unknown")
    for agent in row["agents"]:
        if agent["state"] != "running":
            assert agent["reason_code"] in AGENT_REASON_CODES, agent
            assert agent["reason"]
        else:
            assert agent["reason_code"] is None or agent["reason_code"] in AGENT_REASON_CODES


# --- host / gateway / shape -----------------------------------------------------------


def test_row_carries_host_gateway_and_profile_activity_additively(tmp_path: Path) -> None:
    home = _home(tmp_path)
    row = _row(home, tmp_path)
    # Pre-M3.1b keys survive untouched.
    for key in ("node", "home", "state", "signals", "boards", "profiles", "profiles_state"):
        assert key in row
    # New keys are additive and always present, even when their state is unknown.
    assert isinstance(row["host"], str) and row["host"]
    assert row["host_state"] in ENVELOPE_STATES
    assert set(row["host_reason"]) >= {"code", "reason", "last_good_at"}
    assert row["gateway_verdict"]["state"] in {"running", "unknown"}
    assert isinstance(row["profile_activity"], list)
    assert row["agents_state"] in {"ok", "empty", "unreachable", "unknown"}
    assert isinstance(row["agents"], list)
    assert row["agents_truncated"] is False
    for agent in row["agents"]:
        for key in (
            "node",
            "host",
            "profile",
            "session_id",
            "state",
            "why",
            "reason_code",
            "reason",
            "last_activity_ts",
            "last_activity_age_s",
            "last_activity_source",
            "last_activity_code",
            "active_goal",
            "active_loop",
            "active_tasks",
            "barrier",
            "archived",
        ):
            assert key in agent, (key, agent)
        assert isinstance(agent["archived"], bool)


def test_multi_gateway_ambiguity_nulls_the_pid_with_a_reason_code(tmp_path: Path) -> None:
    home = _home(tmp_path)
    row = _row(home, tmp_path)
    verdict = row["gateway_verdict"]
    assert set(verdict) >= {
        "state",
        "alive",
        "pid",
        "version",
        "version_state",
        "per_gateway",
        "reason_code",
        "reason",
    }
    if verdict["pid"] is None:
        assert verdict["reason_code"] in AGENT_REASON_CODES or verdict["reason_code"] in {
            "E_GATEWAY_UNKNOWN",
            "E_GATEWAY_PID_AMBIGUOUS",
            "E_VERSION_UNAVAILABLE",
        }
        assert verdict["state"] == "unknown"


def test_agents_limit_caps_rows_and_reports_truncation(tmp_path: Path) -> None:
    home = _home(tmp_path)
    _seed_active(home, "default", [])
    rows = [
        {
            "id": f"s_{i}",
            "profile_name": "default",
            "started_at": NOW - 900,
            "last_activity_at": NOW - 60,
            "archived": 0,
        }
        for i in range(5)
    ]
    write_sessions(home, rows)
    capped = _row(home, tmp_path, thresholds={"agents_limit": 2})
    assert len(capped["agents"]) == 2
    assert capped["agents_truncated"] is True


# --- FM-31f: sessions.allow_profiles scopes the detail rows ---------------------------


def _three_state_home(tmp_path: Path) -> Path:
    """One session per actionable state across three profiles (test-only helper)."""
    home = _home(tmp_path)
    # The shipped fixture seeds a default goal/loop; drop them so the row counts below
    # are exactly the three sessions this helper creates.
    _seed_state(home, "default")
    _seed_state(
        home,
        "maint",
        goals={
            "goal:s_wait": {
                "status": "running",
                "turns_used": 2,
                "max_turns": 20,
                "last_turn_at": NOW - 7200,
                "waiting_until": NOW + 600,
            }
        },
    )
    write_sessions(
        home,
        [
            {
                "id": "s_wait",
                "profile_name": "maint",
                "started_at": NOW - 9000,
                "last_activity_at": NOW - 7200,
                "archived": 0,
            }
        ],
        profile="maint",
    )
    write_sessions(
        home,
        [
            {
                "id": "s_run",
                "profile_name": "default",
                "started_at": NOW - 900,
                "last_activity_at": NOW - 60,
                "archived": 0,
            }
        ],
    )
    write_sessions(
        home,
        [
            {
                "id": "s_arch",
                "profile_name": "chief",
                "started_at": NOW - 9000,
                "last_activity_at": NOW - 10,  # freshest of all, yet least actionable
                "archived": 1,
            }
        ],
        profile="chief",
    )
    _seed_active(home, "maint", [])
    _seed_active(home, "default", [])
    _seed_active(home, "chief", [])
    return home


def _ops_fields(row: dict[str, Any]) -> str:
    """Serialize only the session-derived operational fields.

    The gateway-level profile INVENTORY (``row["profiles"]``, issue #6) deliberately
    names every profile on the host and is asserted separately; FM-31f governs the
    detail rows, their counts, reasons and notes.
    """
    keys = (
        "profile_activity",
        "agents",
        "agents_total",
        "agents_shown",
        "agents_state",
        "agents_truncated",
        "agents_truncated_reason",
        "agents_next_action",
        "gateway_verdict",
        "host",
        "host_state",
        "host_reason",
    )
    return json.dumps({k: row[k] for k in keys})


def test_cap_keeps_actionable_states_before_fresh_stopped_rows(tmp_path: Path) -> None:
    """FM-31f: the head slice dropped actionable rows for a fresher archived one.

    ``chief``/``s_arch`` is the freshest session but is ``stopped``; with a cap of 2 the
    surviving rows must be the actionable ones, and the response must state that it is a
    page rather than the whole set.
    """
    home = _three_state_home(tmp_path)
    row = _row(home, tmp_path, thresholds={"agents_limit": 2})
    assert [a["state"] for a in row["agents"]] == ["running", "waiting"]
    assert all(a["profile"] != "chief" for a in row["agents"])
    assert row["agents_total"] == 3
    assert row["agents_shown"] == 2
    assert row["agents_truncated"] is True
    assert row["agents_truncated_reason"] == "E_AGENT_LIMIT_TRUNCATED"
    assert "fleet_agents" in row["agents_next_action"]


def test_no_truncation_fields_when_every_row_fits(tmp_path: Path) -> None:
    home = _three_state_home(tmp_path)
    row = _row(home, tmp_path)
    assert row["agents_total"] == len(row["agents"])
    assert row["agents_shown"] == len(row["agents"])
    assert row["agents_truncated"] is False
    assert row["agents_truncated_reason"] is None
    assert row["agents_next_action"] == ""


def test_deny_side_exposes_no_names_counts_via_reasons(tmp_path: Path) -> None:
    """FM-31f: one allowlisted profile; every other name/count/reason channel stays shut.

    The check is deliberately done on the serialized row: a profile name leaking through
    a reason string, an activity note, or a per-profile count breakdown fails the test as
    surely as a detailed row would.
    """
    home = _three_state_home(tmp_path)
    row = _row(home, tmp_path, allow=("maint",))
    blob = _ops_fields(row)
    assert "chief" not in blob
    assert "default" not in blob
    assert [p["profile"] for p in row["profile_activity"]] == ["maint"]
    assert [a["profile"] for a in row["agents"]] == ["maint"]
    # QA-001: hidden tenants are not counted either — the fields are gone, not zeroed,
    # because even a count is an existence oracle the caller has no right to read.
    assert "profile_activity_hidden" not in row
    assert "profile_activity_note" not in row
    assert row["agents_total"] == 1


def test_denied_profile_state_db_is_never_opened(tmp_path: Path) -> None:
    """Data minimization: a denied profile's database is not read at all.

    Corrupting it must leave the view untouched. Before FM-31f the collector opened
    every profile's ``state.db`` to compute verdicts and surfaced the failure as an
    ``unknown`` agent row for that (unreadable-to-anyone) profile.
    """
    home = _three_state_home(tmp_path)
    _db_path(home, "chief").write_bytes(b"not a sqlite file at all")
    row = _row(home, tmp_path, allow=("maint",))
    blob = _ops_fields(row)
    assert "chief" not in blob
    assert [a["profile"] for a in row["agents"]] == ["maint"]
    assert row["agents_state"] != "stale"


def test_agents_state_and_activity_follow_the_visible_set(tmp_path: Path) -> None:
    """The summary must describe what the caller may see, not what was hidden."""
    home = _three_state_home(tmp_path)
    full = _row(home, tmp_path)
    scoped = _row(home, tmp_path, allow=("default",))
    assert "profile_activity_hidden" not in full
    assert "profile_activity_hidden" not in scoped
    assert [a["session_id"] for a in scoped["agents"]] == ["s_run"]
    assert scoped["agents_state"] == full["agents_state"] == "ok"


# --- FM-31f: host judgement vs probe availability --------------------------------------


def _probe_stub_node(dispatch_state: str, dispatch_code: str):  # noqa: ANN202
    from types import SimpleNamespace

    def env(state: str, signal: str, code: str | None = None, **extra: object) -> dict:
        out: dict = {"signal": signal, "state": state, "schema_version": 1}
        if code:
            out["code"] = code
        out.update(extra)
        return out

    ok = env("ok", "probe")
    return SimpleNamespace(
        node=env("ok", "node.identity", value={"hostname": "h1", "install_id": "i1"}),
        gateway=ok,
        profiles=ok,
        goals=ok,
        loops=ok,
        cron=ok,
        dispatch_guard=env(
            dispatch_state,
            "dispatch_guard.worker_env",
            dispatch_code,
            reason="ps cannot expose another process' environment on 'darwin'",
        ),
        worktrees=ok,
        logs=ok,
        resources=ok,
        boards={},
    )


def test_platform_skipped_probe_does_not_degrade_host_state() -> None:
    """A macOS ``ps`` limitation is unknown BY DESIGN, not an unhealthy host.

    This is the verified live root cause of the fleet showing ``host: unknown`` on
    macOS: ``dispatch_guard.worker_env`` carries ``E_PLATFORM_UNSUPPORTED`` and the
    host aggregation used to let any platform skip win the worst-state vote.
    """
    host = _host_block(_probe_stub_node("unknown", "E_PLATFORM_UNSUPPORTED"), 1700000000)
    assert host["name"] == "h1"
    assert host["host_state"] == "ok"
    assert host["health"]["code"] is None
    assert host["reason"] == ""


def test_real_unknown_probe_still_degrades_host_state() -> None:
    host = _host_block(_probe_stub_node("unknown", "E_ACTIVITY_UNAVAILABLE"), 1700000000)
    assert host["host_state"] == "unknown"
    assert host["health"]["code"] == "E_PARTIAL_NODE"
    assert "1 of 10" in host["reason"]


def test_unreachable_probe_still_wins_over_platform_skips() -> None:
    node = _probe_stub_node("unknown", "E_PLATFORM_UNSUPPORTED")
    (node.gateway,) = (
        {
            "signal": "gateway",
            "state": "unreachable",
            "schema_version": 1,
            "code": "E_HOST_UNREACHABLE",
        },
    )
    host = _host_block(node, 1700000000)
    assert host["host_state"] == "unreachable"
    assert host["health"]["code"] == "E_HOST_UNREACHABLE"


# --- FM-31f review round: one host-health aggregate, honest empty, bounded cap ---------


def _code_env(signal: str, state: str, code: str | None = None) -> dict:
    out: dict = {"signal": signal, "state": state, "schema_version": 1}
    if code:
        out["code"] = code
    return out


def test_resources_loadavg_gap_still_excluded_but_retaged_failure_votes() -> None:
    """H1: the cpu *channel* gap is not-applicable; a failed ps run is a defect.

    ``resources.py`` reports ``E_PLATFORM_UNSUPPORTED`` only where the OS has no
    channel (loadavg); the known-pids-but-no-counters branch reports
    ``E_PARTIAL_NODE`` so it keeps degrading host health — the code-keyed skip must
    never launder a real failure.
    """
    node = _probe_stub_node("ok", None)
    node.resources = _code_env("resources.cpu", "unknown", "E_PLATFORM_UNSUPPORTED")
    assert _host_block(node, 1700000000)["host_state"] == "ok"
    node.resources = _code_env("resources.cpu", "unknown", "E_PARTIAL_NODE")
    degraded = _host_block(node, 1700000000)
    assert degraded["host_state"] == "unknown"
    assert degraded["health"]["code"] == "E_PARTIAL_NODE"


def test_platform_code_on_an_unwhitelisted_signal_still_votes() -> None:
    """Defense in depth: skipping requires BOTH the code and the whitelisted signal."""
    node = _probe_stub_node("ok", None)
    node.logs = _code_env("logs.tail", "unknown", "E_PLATFORM_UNSUPPORTED")
    assert _host_block(node, 1700000000)["host_state"] == "unknown"


def test_envelope_agree_with_host_block_on_platform_skips() -> None:
    """Review M1: host_state, the row state and the tool envelope vote identically."""
    from hermes_fleetwatch.mcp_server.tools import _aggregate

    node = _probe_stub_node("unknown", "E_PLATFORM_UNSUPPORTED")
    state, code, _reason = _aggregate(node)  # type: ignore[arg-type]
    assert (state, code) == ("ok", None)
    assert _host_block(node, 1700000000)["host_state"] == "ok"
    # the section envelope itself still says unknown — the skip is an aggregate rule
    from hermes_fleetwatch.core.snapshot import iter_envelopes

    sections = list(iter_envelopes(node))  # type: ignore[arg-type]
    guard = [item for item in sections if item.get("signal") == "dispatch_guard.worker_env"]
    assert guard[0]["state"] == "unknown"


def test_default_deny_reports_unknown_not_empty(tmp_path: Path) -> None:
    """Review M2: nothing examined must never read as a verified-empty fleet."""
    home = _three_state_home(tmp_path)
    row = _row(home, tmp_path, allow=())
    assert row["agents"] == []
    assert row["agents_state"] == "unknown"
    assert "profile_activity_hidden" not in row
    row = _row(home, tmp_path, allow=("no-such-profile",))
    assert row["agents_state"] == "unknown"


def test_allowlisted_profile_without_sessions_is_verified_empty(tmp_path: Path) -> None:
    """``empty`` is reserved for an examined profile with no rows — not for "skipped"."""
    home = _three_state_home(tmp_path)
    _seed_state(home, "default")  # clears the seeded goal row for default
    write_sessions(home, [])  # empties default's sessions table
    row = _row(home, tmp_path, allow=("default",))
    assert row["agents_state"] == "empty"
    assert row["agents_total"] == 0


def test_inventory_only_denied_profiles_are_absent_not_counted(tmp_path: Path) -> None:
    """QA-001: a denied profile that lives only in the inventory leaves no trace at all.

    The old FM-31f contract counted it (``profile_activity_hidden``); that count is itself
    an oracle — "3 hidden" tells an unauthorized caller that three tenants exist — so the
    field is removed and the whole row must be indistinguishable from a two-profile host.
    """
    home = _three_state_home(tmp_path)
    (home / "profiles" / "ghost").mkdir(parents=True)
    _seed_state(home, "ghost")  # inventory-only: no goal/loop rows name it
    row = _row(home, tmp_path, allow=("maint",))
    assert "ghost" not in _ops_fields(row)
    assert "profile_activity_hidden" not in row
    assert "profile_activity_note" not in row
    # The gold check: the whole published row equals the row of a host where the hidden
    # profile was never created.
    clean = _three_state_home(tmp_path / "clean")
    reference = _row(clean, tmp_path, allow=("maint",))
    assert _ops_fields(row) == _ops_fields(reference)


def test_denied_profiles_are_never_resolved_or_queried(tmp_path: Path, monkeypatch: Any) -> None:
    """Review L3: spy-level proof that no denied name reaches the DB access layer."""
    from hermes_fleetwatch.core import ops_view as ov

    home = _three_state_home(tmp_path)
    calls: list[str] = []
    real = ov._session_rows

    def spy(home_arg: Any, profile: Any, *args: Any, **kwargs: Any) -> Any:
        calls.append(str(profile))
        return real(home_arg, profile, *args, **kwargs)

    monkeypatch.setattr(ov, "_session_rows", spy)
    _row(home, tmp_path, allow=("maint",))
    assert calls == ["maint"]


def test_rank_prefers_freshest_within_state_then_identity(tmp_path: Path) -> None:
    """Review L2: recency wins inside one state; ties fall back to identity order."""
    home = _three_state_home(tmp_path)
    _seed_state(
        home,
        "maint",
        goals={
            "goal:s_old": {
                "status": "running",
                "turns_used": 2,
                "max_turns": 20,
                "last_turn_at": NOW - 9000,
            }
        },
    )
    _seed_state(
        home,
        "default",
        goals={
            "goal:s_new": {
                "status": "running",
                "turns_used": 2,
                "max_turns": 20,
                "last_turn_at": NOW - 8000,
            }
        },
    )
    write_sessions(
        home,
        [
            {
                "id": "s_old",
                "profile_name": "maint",
                "started_at": NOW - 12000,
                "last_activity_at": NOW - 9000,
                "archived": 0,
            }
        ],
        profile="maint",
    )
    write_sessions(
        home,
        [
            {
                "id": "s_new",
                "profile_name": "default",
                "started_at": NOW - 11000,
                "last_activity_at": NOW - 8000,
                "archived": 0,
            }
        ],
    )
    _seed_active(home, "maint", [])
    _seed_active(home, "default", [])
    row = _row(home, tmp_path, thresholds={"agents_limit": 1})
    page = [(a["state"], a["session_id"]) for a in row["agents"]]
    assert page == [("stalled", "s_new")]
    assert row["agents_state"] != "empty"
    # exact-tie determinism: same state, same freshness -> (profile, session_id)
    _seed_state(
        home,
        "maint",
        goals={
            "goal:s_old": {
                "status": "running",
                "turns_used": 2,
                "max_turns": 20,
                "last_turn_at": NOW - 8000,
            }
        },
    )
    write_sessions(
        home,
        [
            {
                "id": "s_old",
                "profile_name": "maint",
                "started_at": NOW - 12000,
                "last_activity_at": NOW - 8000,
                "archived": 0,
            }
        ],
        profile="maint",
    )
    write_sessions(
        home,
        [
            {
                "id": "s_new",
                "profile_name": "default",
                "started_at": NOW - 11000,
                "last_activity_at": NOW - 8000,
                "archived": 0,
            }
        ],
    )
    row = _row(home, tmp_path, thresholds={"agents_limit": 1})
    assert [(a["profile"], a["session_id"]) for a in row["agents"]] == [("default", "s_new")]


def test_agents_limit_below_one_is_rejected() -> None:
    """Review L1: 0 clipped every row; a negative limit inverted the slice."""
    import pytest

    from hermes_fleetwatch.core.config import ConfigError

    for bad in (0, -5):
        with pytest.raises(ConfigError):
            Config.from_mapping({"homes": ["/nonexistent"], "thresholds": {"agents_limit": bad}})
