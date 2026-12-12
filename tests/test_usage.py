"""M3.4 (DESIGN §6.6): fleet_usage and fleet_agents over synthetic profile DBs.

Every test builds its own HERMES_HOME under ``tmp_path``; no real ``~/.hermes`` database is
ever opened. The DDL mirrors the observed upstream schema (18 ``session_model_usage``
columns, 21 ``sessions`` columns) so a schema drift shows up as a test failure, not as a
silently empty payload.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from hermes_fleetwatch.core.config import RedactionCfg, SessionsCfg
from hermes_fleetwatch.core.usage import (
    AGENT_MAX_LIMIT,
    DELEGATION_ROW_LIMIT,
    NA_CODES,
    UsageApi,
)

USAGE_DDL = """
CREATE TABLE session_model_usage (
    session_id TEXT NOT NULL,
    model TEXT NOT NULL,
    billing_provider TEXT NOT NULL DEFAULT '',
    billing_base_url TEXT NOT NULL DEFAULT '',
    billing_mode TEXT NOT NULL DEFAULT '',
    task TEXT NOT NULL DEFAULT '',
    api_call_count INTEGER NOT NULL DEFAULT 0,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens INTEGER NOT NULL DEFAULT 0,
    reasoning_tokens INTEGER NOT NULL DEFAULT 0,
    estimated_cost_usd REAL NOT NULL DEFAULT 0,
    actual_cost_usd REAL,
    cost_status TEXT NULL,
    cost_source TEXT NULL,
    first_seen REAL NULL,
    last_seen REAL NULL,
    PRIMARY KEY (session_id, model, billing_provider, billing_base_url, billing_mode, task)
);
"""

SESSIONS_DDL = """
CREATE TABLE sessions (
    id TEXT PRIMARY KEY,
    parent_session_id TEXT,
    profile_name TEXT,
    started_at REAL,
    ended_at REAL,
    end_reason TEXT,
    archived INTEGER,
    last_activity_at REAL,
    model TEXT,
    source TEXT,
    billing_provider TEXT,
    billing_mode TEXT,
    message_count INTEGER,
    tool_call_count INTEGER,
    api_call_count INTEGER,
    input_tokens INTEGER,
    output_tokens INTEGER,
    cache_read_tokens INTEGER,
    cache_write_tokens INTEGER,
    reasoning_tokens INTEGER,
    pricing_version TEXT
);
"""

# Mirrors the live 20-column ``async_delegations`` table (probed mode=ro): the worker's
# role/model live only inside ``task_json``, and there is no child session id column.
DELEGATIONS_DDL = """
CREATE TABLE async_delegations (
    delegation_id TEXT PRIMARY KEY,
    origin_session TEXT,
    origin_ui_session_id TEXT,
    parent_session_id TEXT,
    state TEXT,
    dispatched_at REAL,
    completed_at REAL,
    updated_at REAL,
    event_json TEXT,
    result_json TEXT,
    delivery_state TEXT,
    delivery_attempts INTEGER,
    delivered_at REAL,
    owner_pid INTEGER,
    owner_started_at REAL,
    task_json TEXT,
    owner_execution_id TEXT,
    delivery_claim TEXT,
    delivery_claimed_at REAL,
    origin_session_id TEXT
);
"""

NOW = 1_767_000_000.0  # 2025-12-27T20:00:00Z, arbitrary but fixed


def _usage(
    session_id: str,
    *,
    model: str = "model-a",
    provider: str = "provider-a",
    mode: str = "pay_per_token",
    task: str = "",
    calls: int = 1,
    input_tokens: int = 100,
    output_tokens: int = 10,
    cache_read: int = 0,
    cache_write: int = 0,
    reasoning: int = 0,
    estimated: float = 0.5,
    actual: float | None = None,
    status: str | None = "estimated",
    source: str | None = "pricing_table",
    first_seen: float | None = NOW - 3600,
    last_seen: float | None = NOW - 1800,
) -> tuple[Any, ...]:
    return (
        session_id,
        model,
        provider,
        "",
        mode,
        task,
        calls,
        input_tokens,
        output_tokens,
        cache_read,
        cache_write,
        reasoning,
        estimated,
        actual,
        status,
        source,
        first_seen,
        last_seen,
    )


def _session(
    sid: str,
    *,
    started: float = NOW - 7200,
    ended: float | None = NOW - 3600,
    end_reason: str | None = "user_exit",
    archived: int = 0,
    activity: float | None = NOW - 3600,
    model: str = "model-a",
    provider: str | None = "provider-a",
    mode: str = "pay_per_token",
    source: str = "cli",
    parent: str | None = None,
    profile_name: str | None = None,
    messages: int = 4,
    tools: int = 2,
    calls: int = 1,
) -> tuple[Any, ...]:
    return (
        sid,
        parent,
        profile_name,
        started,
        ended,
        end_reason,
        archived,
        activity,
        model,
        source,
        provider,
        mode,
        messages,
        tools,
        calls,
        100,
        10,
        0,
        0,
        0,
        "v1",
    )


def _write_db(path: Path, *, usage: list[tuple[Any, ...]], sessions: list[tuple[Any, ...]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        conn.executescript(USAGE_DDL + SESSIONS_DDL + DELEGATIONS_DDL)
        conn.executemany(
            "INSERT INTO session_model_usage VALUES (" + ",".join("?" * 18) + ")", usage
        )
        conn.executemany("INSERT INTO sessions VALUES (" + ",".join("?" * 21) + ")", sessions)
        conn.commit()
    finally:
        conn.close()


def _insert_delegations(
    db: Path, *, parent: str = "a1", count: int = 1, role: str = "worker"
) -> None:
    conn = sqlite3.connect(db)
    try:
        conn.executemany(
            "INSERT INTO async_delegations (delegation_id, parent_session_id, state,"
            " dispatched_at, delivered_at, delivery_state, task_json)"
            " VALUES (?,?,?,?,?,?,?)",
            [
                (
                    f"d{i}",
                    parent,
                    "done",
                    NOW - 100,
                    NOW - 50,
                    "delivered",
                    json.dumps({"role": role, "model": "model-a"}),
                )
                for i in range(count)
            ],
        )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture()
def home(tmp_path: Path) -> Path:
    root = tmp_path / "hermes"
    _write_db(
        root / "state.db",
        usage=[_usage("s1"), _usage("s1", model="model-b", calls=2, input_tokens=50)],
        sessions=[_session("s1")],
    )
    _write_db(
        root / "profiles" / "alpha" / "state.db",
        usage=[
            _usage("a1", calls=3, input_tokens=300, cache_read=40, reasoning=7),
            _usage(
                "a2",
                provider="provider-b",
                mode="subscription_included",
                calls=5,
                input_tokens=500,
                estimated=1.25,
                status="included",
                source="subscription",
            ),
        ],
        sessions=[
            _session("a1", profile_name="alpha"),
            _session(
                "a2", profile_name="alpha", provider="provider-b", mode="subscription_included"
            ),
            _session("a3", profile_name="alpha", ended=None, end_reason=None),
            _session("a4", profile_name="alpha", archived=1, end_reason=None),
            _session("a5", profile_name="alpha", end_reason="startup_orphan_reap"),
        ],
    )
    # Present but NOT in the allowlist: must contribute nothing.
    _write_db(
        root / "profiles" / "beta" / "state.db",
        usage=[_usage("b1", provider="secret-provider", calls=99, input_tokens=999_999)],
        sessions=[_session("b1", profile_name="beta", provider="secret-provider")],
    )
    return root


def _api(home: Path, allow: tuple[str, ...] = ("alpha",)) -> UsageApi:
    return UsageApi(home, SessionsCfg(allow_profiles=allow))


def _usage_payload(env: dict[str, Any]) -> dict[str, Any]:
    assert env["state"] in {"ok", "empty"}, env
    return env["value"]


# --- S1: integrity -------------------------------------------------------------------


def test_totals_sum_only_allowlisted_profiles(home: Path) -> None:
    env = _api(home).usage(period="30d", read_at=NOW)
    value = _usage_payload(env)
    totals = value["totals"]
    assert totals["api_calls"] == 8  # 3 + 5, nothing from ``default`` or ``beta``
    assert totals["tokens_in"] == 800
    assert totals["tokens_out"] == 20
    assert totals["tokens_cache_read"] == 40
    assert totals["tokens_reasoning"] == 7
    assert value["filters"]["profiles"] == ["alpha"]


def test_default_deny_when_allowlist_is_empty(home: Path) -> None:
    env = _api(home, allow=()).usage(period="30d", read_at=NOW)
    assert env["state"] == "unreachable"
    # QA-001: profile scope denies as E_NOT_FOUND so a hidden profile and an absent one
    # share one rejection envelope.
    assert env["code"] == "E_NOT_FOUND"
    assert env["value"] is None


def test_out_of_scope_profile_is_indistinguishable_from_absent(home: Path) -> None:
    # ``beta`` exists on disk; ``ghost`` never does. Both are outside the allowlist, so
    # both must come back with one identical rejection — the response cannot be used to
    # decide which of the two directories is real.
    denied = _api(home).usage(profile="beta", read_at=NOW)
    absent = _api(home).usage(profile="ghost", read_at=NOW)
    assert denied == absent
    assert denied["state"] == "unreachable"
    assert denied["code"] == "E_NOT_FOUND"
    assert "sessions.allow_profiles" in denied["reason"]
    assert str(home) not in json.dumps(denied)


def test_unknown_profile_name_is_rejected(home: Path) -> None:
    env = _api(home).usage(profile="../etc", read_at=NOW)
    assert env["code"] in {"E_NOT_FOUND", "E_BAD_ARGUMENT"}
    assert env["value"] is None


def test_usage_table_missing_is_a_schema_error_not_zero(home: Path) -> None:
    db = home / "profiles" / "alpha" / "state.db"
    conn = sqlite3.connect(db)
    try:
        conn.execute("DROP TABLE session_model_usage")
        conn.commit()
    finally:
        conn.close()
    env = _api(home).usage(period="30d", read_at=NOW)
    # §6.6.8: no usable usage table is an unknown measurement, never a zero.
    assert env["state"] == "unknown"
    assert env["code"] == "E_SCHEMA_MISMATCH"
    assert env["value"] is None


def test_schema_drift_names_the_missing_column(home: Path) -> None:
    db = home / "profiles" / "alpha" / "state.db"
    conn = sqlite3.connect(db)
    try:
        conn.execute("ALTER TABLE session_model_usage DROP COLUMN reasoning_tokens")
        conn.commit()
    finally:
        conn.close()
    env = _api(home).usage(period="30d", read_at=NOW)
    assert env["state"] == "unknown"
    assert env["code"] == "E_SCHEMA_MISMATCH"
    assert "session_model_usage" in env["reason"]


# --- S2: dimensions and windows ------------------------------------------------------


def test_group_by_provider(home: Path) -> None:
    value = _usage_payload(_api(home).usage(period="30d", group_by="provider", read_at=NOW))
    keys = [group["key"] for group in value["groups"]]
    assert keys == ["provider-a", "provider-b"]
    by_key = {group["key"]: group for group in value["groups"]}
    assert by_key["provider-a"]["api_calls"] == 3
    assert by_key["provider-b"]["api_calls"] == 5
    assert "secret-provider" not in keys


def test_group_by_profile_and_day_and_host(home: Path) -> None:
    api = _api(home)
    by_profile = _usage_payload(api.usage(period="30d", group_by="profile", read_at=NOW))
    assert [g["key"] for g in by_profile["groups"]] == ["alpha"]
    day = _usage_payload(api.usage(period="30d", group_by="day", read_at=NOW))
    assert all(g["key"] for g in day["groups"])
    host = _usage_payload(api.usage(period="30d", group_by="host", read_at=NOW))
    assert len(host["groups"]) == 1 and host["groups"][0]["api_calls"] == 8


def test_foreign_host_filter_matches_nothing(home: Path) -> None:
    value = _usage_payload(_api(home).usage(period="30d", host="not-this-host", read_at=NOW))
    # There is no per-row host column: a non-local host simply matches no rows, which
    # is a measured zero over the filtered window, not an unknown.
    assert value["groups"] == []
    assert value["totals"]["api_calls"] == 0


def test_window_excludes_old_rows(home: Path) -> None:
    db = home / "profiles" / "alpha" / "state.db"
    conn = sqlite3.connect(db)
    try:
        conn.executemany(
            "INSERT INTO session_model_usage VALUES (" + ",".join("?" * 18) + ")",
            [_usage("a-old", calls=11, first_seen=NOW - 40 * 86400, last_seen=NOW - 39 * 86400)],
        )
        conn.commit()
    finally:
        conn.close()
    value = _usage_payload(_api(home).usage(period="30d", read_at=NOW))
    assert value["totals"]["api_calls"] == 8
    assert value["period"]["since"] and value["period"]["until"]
    assert value["coverage"]["rows_without_timestamps"] == 0


def test_missing_timestamps_are_counted_not_bucketed(home: Path) -> None:
    db = home / "profiles" / "alpha" / "state.db"
    conn = sqlite3.connect(db)
    try:
        conn.executemany(
            "INSERT INTO session_model_usage VALUES (" + ",".join("?" * 18) + ")",
            [_usage("a-untimed", calls=4, first_seen=None, last_seen=None)],
        )
        conn.commit()
    finally:
        conn.close()
    value = _usage_payload(_api(home).usage(period="30d", read_at=NOW))
    assert value["coverage"]["rows_without_timestamps"] == 1
    assert value["totals"]["api_calls"] == 8


# --- S3: cost separation, coverage, disclosure ---------------------------------------


def test_api_cost_and_allotment_stay_separate(home: Path) -> None:
    api = _api(home)
    value = _usage_payload(api.usage(period="30d", group_by="billing_mode", read_at=NOW))
    by_key = {g["key"]: g for g in value["groups"]}
    api_row = by_key["pay_per_token"]
    sub_row = by_key["subscription_included"]
    assert api_row["api_cost"]["estimated_usd"] == pytest.approx(0.5)
    assert api_row["allotment"]["included_calls"] == 0
    # Included calls are reported, never priced: the listed estimate is disclosed in
    # warnings[] and cost_inconsistent_rows rather than folded into api_cost (C2/C3).
    assert sub_row["api_cost"]["estimated_usd"] is None
    assert sub_row["cost_inconsistent_rows"] == 1
    assert sub_row["warnings"]
    assert api_row["warnings"] == []
    assert sub_row["allotment"]["included_calls"] == 5
    assert sub_row["allotment"]["included_tokens_io"] == 510
    # §6.6.6 keeps money out of allotment (C1); invoice_usd sits beside the cost block.
    assert "invoice_usd" not in sub_row["allotment"]
    assert sub_row["invoice_usd"] is None
    assert sub_row["why"]["invoice_usd"] == "NA_COST_INCLUDED_NO_INVOICE"


def test_actual_cost_is_null_when_never_recorded(home: Path) -> None:
    totals = _usage_payload(_api(home).usage(period="30d", read_at=NOW))["totals"]
    assert totals["api_cost"]["estimated_usd"] is not None
    assert totals["api_cost"]["actual_usd"] is None
    assert totals["why"]["actual_usd"] == "NA_COST_UNPRICED"


def test_cost_status_mixed_is_labelled(home: Path) -> None:
    totals = _usage_payload(_api(home).usage(period="30d", read_at=NOW))["totals"]
    assert totals["cost_status"] == "mixed"
    assert totals["cost_statuses"] == ["estimated", "included"]
    assert totals["cost_basis"] == "mixed"
    assert totals["billing_modes"] == ["pay_per_token", "subscription_included"]


def test_coverage_discloses_ratio_and_window(home: Path) -> None:
    value = _usage_payload(_api(home).usage(period="30d", read_at=NOW))
    coverage = value["coverage"]
    assert coverage["sessions_in_window"] == 5
    assert coverage["sessions_with_usage"] == 2
    assert coverage["ratio"] == pytest.approx(0.4)
    assert coverage["unattributed_api_calls"] == 0
    assert value["period"]["label"] == "30d"
    assert value["period"]["since"] and value["period"]["until"]
    assert value["period"]["half_open"] is True


def test_reconciliation_compares_sessions_and_usage(home: Path) -> None:
    value = _usage_payload(_api(home).usage(period="30d", read_at=NOW))
    recon = value["reconciliation"]
    assert recon["usage_api_calls"] == 8
    assert recon["sessions_api_calls"] == 5  # api_call_count=1 on each in-window session
    assert recon["delta"] == recon["usage_api_calls"] - recon["sessions_api_calls"]


def test_errors_block_is_explicit_about_absence(home: Path) -> None:
    errors = _usage_payload(_api(home).usage(period="30d", read_at=NOW))["errors"]
    assert errors["errors"] is None
    assert errors["why"] == "NA_ERRORS_NOT_RECORDED"


def test_reason_codes_are_all_documented_na_codes(home: Path) -> None:
    api = _api(home)
    for env in (
        api.usage(period="30d", read_at=NOW),
        api.usage(period="30d", group_by="billing_mode", read_at=NOW),
        api.agents(read_at=NOW),
    ):
        value = env["value"]
        codes = set(value.get("totals", {}).get("why", {}).values())
        for group in value.get("groups", []):
            codes |= set(group["why"].values())
        for agent in value.get("agents", []):
            codes |= set(agent["why"].values())
            if agent.get("usage"):
                codes |= set(agent["usage"].get("why", {}).values())
        unknown = {code for code in codes if code and code.startswith("NA_")} - set(NA_CODES)
        assert not unknown, unknown


def test_redaction_applies_to_provider_strings(tmp_path: Path) -> None:
    root = tmp_path / "hermes"
    _write_db(
        root / "profiles" / "alpha" / "state.db",
        usage=[_usage("a1", provider="sk-abcdefghijklmnopqrstuvwx")],
        sessions=[_session("a1", provider="sk-abcdefghijklmnopqrstuvwx")],
    )
    api = UsageApi(
        root,
        SessionsCfg(allow_profiles=("alpha",)),
        redaction=RedactionCfg(),
    )
    env = api.usage(period="30d", group_by="provider", read_at=NOW)
    payload = json.dumps(env)
    assert "sk-abcdefghijklmnopqrstuvwx" not in payload
    assert "REDACTED" in payload


def test_agents_filter_echo_redacts_provider_argument(tmp_path: Path) -> None:
    """F1: the ``fleet_agents`` filter echo passes caller input through the redactor."""
    secret = "sk-" + "a1b2c3d4e5f6g7h8i9j0k1l2"
    root = tmp_path / "hermes"
    _write_db(
        root / "profiles" / "alpha" / "state.db",
        usage=[_usage("a1", provider=secret)],
        sessions=[_session("a1", provider=secret)],
    )
    api = UsageApi(
        root,
        SessionsCfg(allow_profiles=("alpha",)),
        redaction=RedactionCfg(),
    )
    env = api.agents(provider=secret, read_at=NOW)
    payload = json.dumps(env)
    assert secret not in payload
    assert "REDACTED" in payload
    # The echoed filter value itself must be redacted, not just the agent rows.
    echoed = env["value"]["filters"]["provider"]
    assert echoed != secret
    assert "REDACTED" in echoed


# --- S6: agents ---------------------------------------------------------------------


def test_agents_lifecycle_from_durable_columns(home: Path) -> None:
    env = _api(home).agents(read_at=NOW)
    assert env["state"] in {"ok", "empty"}
    rows = {row["session_id"]: row for row in env["value"]["agents"]}
    assert rows["a1"]["lifecycle"] == "ended"
    assert rows["a3"]["lifecycle"] == "unknown"
    assert rows["a3"]["why"]["lifecycle"] == "NA_END_REASON_UNRECORDED"
    assert rows["a4"]["lifecycle"] == "archived"
    assert rows["a5"]["lifecycle"] == "reaped"
    assert rows["a1"]["live_state"] is None
    assert rows["a1"]["why"]["live_state"] == "NA_NOT_EVALUATED"


def test_agents_state_filter(home: Path) -> None:
    env = _api(home).agents(state=["unknown"], read_at=NOW)
    assert [row["session_id"] for row in env["value"]["agents"]] == ["a3"]


def test_agents_include_usage_joins_counters(home: Path) -> None:
    env = _api(home).agents(include_usage=True, read_at=NOW)
    rows = {row["session_id"]: row for row in env["value"]["agents"]}
    usage = rows["a1"]["usage"]
    # §6.6.3 use-raw-column-vocabulary: the per-agent usage block exposes the ledger
    # counters verbatim (input_tokens/output_tokens), not the tokens_* roll-up names.
    assert usage["input_tokens"] == 300
    assert usage["output_tokens"] == 10
    assert usage["usage_rows"] == 1
    assert usage["estimated_cost_usd"] == pytest.approx(0.5)


def test_agents_without_usage_are_null_with_reason(home: Path) -> None:
    env = _api(home).agents(include_usage=True, read_at=NOW)
    rows = {row["session_id"]: row for row in env["value"]["agents"]}
    assert rows["a3"]["usage"] is None
    assert rows["a3"]["why"]["usage"] == "NA_USAGE_NOT_COLLECTED"


def test_agents_delegations_unlinked_when_no_child_session(home: Path) -> None:
    db = home / "profiles" / "alpha" / "state.db"
    conn = sqlite3.connect(db)
    try:
        conn.execute(
            "INSERT INTO async_delegations (delegation_id, parent_session_id, state,"
            " dispatched_at, delivered_at, delivery_state, task_json)"
            " VALUES (?,?,?,?,?,?,?)",
            (
                "d1",
                "a1",
                "done",
                NOW - 100,
                NOW - 50,
                "delivered",
                json.dumps({"role": "worker", "model": "model-a"}),
            ),
        )
        conn.commit()
    finally:
        conn.close()
    api = _api(home)
    env = api.agents(include_usage=True, read_at=NOW)
    rows = {row["session_id"]: row for row in env["value"]["agents"] if row["session_id"]}
    delegations = rows["a1"]["delegations"]
    assert delegations is not None
    assert delegations["count"] == 1
    assert delegations["delivered"] == 1
    assert delegations["pending"] == 0
    assert delegations["by_state"] == {"done": 1}
    assert delegations["roles"] == [{"role": "worker", "model": "model-a"}]
    assert delegations["why"] == "NA_ROLE_UNLINKED"
    # No rows is a measured zero for a session whose profile has the table.
    assert rows["a3"]["delegations"]["count"] == 0
    assert "delegations" not in rows["a3"]["why"]

    # §6.6.3: delegation-only workers surface as synthetic agent rows only when asked.
    assert not [row for row in env["value"]["agents"] if row["source"] == "delegation"]
    synthetic_env = api.agents(include_delegation_rows=True, read_at=NOW)
    synthetic = [row for row in synthetic_env["value"]["agents"] if row["source"] == "delegation"]
    assert len(synthetic) == 1
    worker = synthetic[0]
    assert worker["agent_id"].endswith("delegation:d1")
    assert worker["session_id"] is None
    assert worker["lifecycle"] == "ended"
    assert worker["why"]["session_id"] == "NA_DELEGATION_SESSION_UNLINKED"
    assert worker["role"] == "worker"
    assert worker["model"] == "model-a"
    assert synthetic_env["value"]["pagination"]["synthetic_rows"] == 1


def test_agents_synthetic_rows_cap_and_reason_vocabulary(home: Path) -> None:
    _insert_delegations(home / "profiles" / "alpha" / "state.db", count=51)
    env = _api(home).agents(include_delegation_rows=True, read_at=NOW)
    synthetic = [row for row in env["value"]["agents"] if row["source"] == "delegation"]
    assert len(synthetic) == DELEGATION_ROW_LIMIT == 50
    assert env["value"]["pagination"]["synthetic_rows"] == 50
    # F2: the synthetic row's reason token belongs to the closed NA vocabulary.
    assert "NA_DELEGATION_SESSION_UNLINKED" in NA_CODES
    for row in synthetic:
        assert row["session_id"] is None
        assert row["why"]["session_id"] == "NA_DELEGATION_SESSION_UNLINKED"
        unknown = {code for code in row["why"].values() if code.startswith("NA_")} - set(NA_CODES)
        assert not unknown, unknown


def test_agents_synthetic_rows_are_counted_in_pagination(home: Path) -> None:
    _insert_delegations(home / "profiles" / "alpha" / "state.db", parent="a5", count=2)
    page = _api(home).agents(limit=2, include_delegation_rows=True, read_at=NOW)
    value = page["value"]
    page_ids = {row["session_id"] for row in value["agents"] if row["source"] != "delegation"}
    synthetic = [row for row in value["agents"] if row["source"] == "delegation"]
    assert synthetic  # a5 is on the first (descending) page
    assert value["pagination"]["count"] == len(value["agents"])
    assert value["pagination"]["synthetic_rows"] == len(synthetic)
    # Synthetic rows are derived from the delivered session page only.
    assert {row["parent_session_id"] for row in synthetic} <= page_ids
    assert value["pagination"]["has_more"] is True
    assert value["pagination"]["next_cursor"]


def test_agents_synthetic_rows_fit_the_byte_budget(tmp_path: Path) -> None:
    root = tmp_path / "hermes"
    _write_db(
        root / "profiles" / "alpha" / "state.db",
        usage=[_usage("a1")],
        sessions=[_session("a1", profile_name="alpha")],
    )
    _insert_delegations(root / "profiles" / "alpha" / "state.db", count=60, role="r" * 1500)
    api = UsageApi(
        root,
        SessionsCfg(allow_profiles=("alpha",), response_budget_bytes=4096),
    )
    env = api.agents(include_delegation_rows=True, read_at=NOW)
    value = env["value"]
    size = len(json.dumps(value, sort_keys=True, separators=(",", ":")))
    assert size <= 4096
    pagination = value["pagination"]
    assert pagination["truncated"] is True
    assert pagination["synthetic_rows_omitted"] > 0
    assert pagination["synthetic_rows"] + pagination["synthetic_rows_omitted"] == 50
    assert pagination["count"] == len(value["agents"])
    assert env["code"] == "E_AGENT_LIMIT_TRUNCATED"


def test_agent_end_reason_is_bounded_and_flagged(home: Path) -> None:
    db = home / "profiles" / "alpha" / "state.db"
    conn = sqlite3.connect(db)
    try:
        conn.execute("UPDATE sessions SET end_reason = ? WHERE id = 'a1'", ("x" * 300,))
        conn.commit()
    finally:
        conn.close()
    rows = {row["session_id"]: row for row in _api(home).agents(read_at=NOW)["value"]["agents"]}
    assert len(rows["a1"]["end_reason"]) == 256
    assert rows["a1"]["end_reason_truncated"] is True
    assert rows["a2"]["end_reason_truncated"] is False


def test_agents_include_usage_false_omits_blocks(home: Path) -> None:
    env = _api(home).agents(include_usage=False, read_at=NOW)
    for row in env["value"]["agents"]:
        assert "usage" not in row and "delegations" not in row


def test_agents_pagination_is_stable(home: Path) -> None:
    api = _api(home)
    seen: list[str] = []
    cursor: str | None = None
    for _ in range(4):  # five agents at two per page is three pages
        page = api.agents(limit=2, cursor=cursor, read_at=NOW)
        seen += [row["session_id"] for row in page["value"]["agents"]]
        cursor = page["value"]["pagination"]["next_cursor"]
        if cursor is None:
            break
    assert cursor is None
    assert len(seen) == len(set(seen))
    assert len(seen) == 5


def test_agents_limit_is_clamped(home: Path) -> None:
    env = _api(home).agents(limit=AGENT_MAX_LIMIT + 50, read_at=NOW)
    assert env["value"]["pagination"]["clamped"] is True
    assert env["value"]["pagination"]["limit"] == AGENT_MAX_LIMIT


def test_usage_cursor_pages_do_not_repeat_groups(home: Path) -> None:
    api = _api(home)
    first = api.usage(period="30d", group_by="provider", limit=1, read_at=NOW)
    cursor = first["value"]["pagination"]["next_cursor"]
    assert cursor
    second = api.usage(period="30d", group_by="provider", limit=1, cursor=cursor, read_at=NOW)
    assert first["value"]["groups"][0]["key"] != second["value"]["groups"][0]["key"]


def test_bad_period_is_a_coded_request_error(home: Path) -> None:
    env = _api(home).usage(period="fortnight", read_at=NOW)
    assert env["state"] == "unknown"
    assert env["code"] == "E_PARSE"
    assert env["value"] is None


def test_fleet_usage_is_read_only(home: Path) -> None:
    db = home / "profiles" / "alpha" / "state.db"
    wal = db.parent / "state.db-wal"
    before = db.read_bytes()
    wal_before = wal.read_bytes() if wal.exists() else None
    _api(home).usage(period="30d", read_at=NOW)
    assert db.read_bytes() == before
    # The reader must not create a WAL sidecar; if one was already there (an upstream
    # writer left it), its bytes must be untouched.
    if wal_before is None:
        assert not wal.exists()
    else:
        assert wal.read_bytes() == wal_before


def test_no_query_ever_names_a_sensitive_column() -> None:
    import hermes_fleetwatch.core.usage as usage

    text = Path(usage.__file__).read_text(encoding="utf-8").lower()
    for forbidden in ("contents", "auth_token", "api_key", "password", "secret_value"):
        assert f"select {forbidden}" not in text
