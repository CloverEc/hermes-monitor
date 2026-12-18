"""M5c slice 1: synthetic-loopback tests for the Hub query surface.

All hosts, keys, databases and credentials here are synthetic temporary fixtures on
127.0.0.1/in-process transports.  No real host, real credential, Hermes profile or
production state is touched.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from hermes_fleetwatch.core.config import Config
from hermes_fleetwatch.federation.clock import FakeClock
from hermes_fleetwatch.federation.crypto import keypair_from_seed
from hermes_fleetwatch.federation.errors import FederationError
from hermes_fleetwatch.federation.hub import HubCore
from hermes_fleetwatch.federation.limits import STALE_AFTER_S, UNREACHABLE_AFTER_S
from hermes_fleetwatch.federation.node import NodeAllowlist, NodeClient, synthetic_identity
from hermes_fleetwatch.federation.query import (
    HubQueryClient,
    NodeReadApi,
    decode_continuation,
    encode_continuation,
)
from hermes_fleetwatch.federation.schemas import REQUEST_KINDS
from hermes_fleetwatch.federation.transport import InProcessTransport
from tests.test_kanban_ro import SCHEMA as KANBAN_SCHEMA
from tests.test_sessions import BASE, Home

T0 = 1_767_000_000
BASE_TS = 1_796_700_000
NODE_A = "0123456789abcdef0123456789abcdef"
NODE_B = "fedcba9876543210fedcba9876543210"
SECRET = "sk-abcdefghijklmnopqrstuvwxyz123456"
CONSUMER_TOKEN = "synthetic-consumer-token-not-real"
ALL_KINDS = list(REQUEST_KINDS)


def _build_env(tmp_path: Path) -> tuple[Config, Path, NodeReadApi]:
    home = tmp_path / "home"
    holder = Home(home, profile="alpha")
    con = holder.build()
    holder.add_session(con, "s1", started=BASE, last=BASE + 10, title=f"alpha session {SECRET}")
    holder.add_session(con, "s2", started=BASE + 20, last=BASE + 30, title="second", parent="s1")
    holder.add_session(con, "s3", started=BASE + 40, last=BASE + 50, title="third")
    for i in range(6):
        text = f"needle message {i}"
        if i == 1:
            text = f"leaked key {SECRET}"
        holder.add_message(con, "s1", "user" if i % 2 == 0 else "assistant", text, ts=BASE + i)

    boards = home / "kanban" / "boards" / "alpha"
    boards.mkdir(parents=True, exist_ok=True)
    (boards / "board.json").write_text(json.dumps({"slug": "alpha"}), encoding="utf-8")
    kdb = sqlite3.connect(boards / "kanban.db")
    kdb.executescript(KANBAN_SCHEMA)
    kdb.execute(
        "INSERT INTO tasks (id, title, body, assignee, status, created_at) VALUES (?,?,?,?,?,?)",
        (
            "t1",
            f"task one {SECRET}",
            f"body {SECRET} password=hunter2",
            "maint-lead",
            "running",
            BASE_TS + 10,
        ),
    )
    kdb.execute(
        "INSERT INTO tasks (id, title, body, assignee, status, created_at) VALUES (?,?,?,?,?,?)",
        ("t2", "task two", "body two", "review", "done", BASE_TS + 20),
    )
    kdb.execute(
        "INSERT INTO tasks (id, title, body, assignee, status, created_at) VALUES (?,?,?,?,?,?)",
        ("t_empty", "no comments", "nothing", "review", "todo", BASE_TS + 30),
    )
    for i in range(5):
        kdb.execute(
            "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?,?,?,?)",
            ("t1", "maint-lead", f"comment {i} {SECRET}", BASE_TS + i),
        )
    for i in range(4):
        kdb.execute(
            "INSERT INTO task_events (task_id, kind, payload, created_at) VALUES (?,?,?,?)",
            ("t1", "progress", json.dumps({"step": i}), BASE_TS + i),
        )
    kdb.commit()
    kdb.close()

    cfg = Config.from_mapping(
        {
            "homes": [str(home)],
            "boards": {"include": ["alpha"]},
            "sessions": {
                "allow_profiles": ["alpha"],
                "default_limit": 2,
                "max_limit": 100,
                "response_budget_bytes": 65536,
            },
            "kanban": {"enabled": True},
        }
    )
    api = NodeReadApi(cfg, tmp_root=tmp_path / "scratch")
    return cfg, home, api


def _cluster(
    tmp_path: Path,
    *,
    allow_boards: tuple[str, ...] = ("alpha",),
    allow_profiles: tuple[str, ...] = ("alpha",),
    allow_kinds: list[str] | None = None,
    scope: dict[str, Any] | None = None,
) -> dict[str, Any]:
    cfg, home, api = _build_env(tmp_path)
    clock = FakeClock(T0)
    hub = HubCore(
        hub_keypair=keypair_from_seed(bytes([7]) * 32),
        store_path=":memory:",
        clock=clock,
        hub_id="hub-synth-query",
    )
    identity = synthetic_identity(node_key=NODE_A, seed=bytes([1]) * 32)
    allowlist = NodeAllowlist.from_lists(
        boards=allow_boards,
        profiles=allow_profiles,
        kinds=allow_kinds if allow_kinds is not None else ALL_KINDS,
    )
    transport = InProcessTransport(hub)
    node = NodeClient(
        identity=identity,
        transport=transport,
        clock=clock,
        allowlist=allowlist,
        request_handler=api.handle,
        hub_fingerprint=hub.hub_fingerprint,
    )
    invite = hub.create_invite()
    node.enroll(invite)
    node.hello()
    node.heartbeat()
    if scope is None:
        scope = {
            "nodes": [NODE_A],
            "boards": ["alpha"],
            "profiles": ["alpha"],
            "max_detail": "on-demand",
            "kinds": list(ALL_KINDS),
        }
    hub.register_consumer("consumer-1", CONSUMER_TOKEN, scope)
    query = HubQueryClient(
        hub,
        CONSUMER_TOKEN,
        pump=lambda: node.poll(wait_s=0),
        timeout_s=0.5,
    )
    return {
        "cfg": cfg,
        "home": home,
        "api": api,
        "clock": clock,
        "hub": hub,
        "node": node,
        "transport": transport,
        "query": query,
    }


def _core_fields(env: dict[str, Any]) -> tuple[Any, ...]:
    value = env.get("value")
    if isinstance(value, dict):
        value = {
            k: v
            for k, v in value.items()
            if k in {"node_key", "board", "profile", "task_id", "path", "home"}
        }
    return (env.get("state"), env.get("code"), env.get("reason"), value, env.get("source"))


# --- identity, parity, redaction ----------------------------------------------------


@pytest.mark.federation
def test_query_task_detail_identity_and_redaction(tmp_path: Path) -> None:
    ctx = _cluster(tmp_path)
    try:
        env = ctx["query"].query("fleet_task_detail", NODE_A, {"board": "alpha", "task_id": "t1"})
        assert env["state"] == "ok", env
        assert env["node_key"] == NODE_A
        assert env["source"] == f"hub/{NODE_A}"
        assert env["via"] == "hub"
        assert env["value"]["node_key"] == NODE_A
        assert env["value"]["board"] == "alpha"
        assert env["value"]["task_id"] == "t1"
        assert env["value"]["task"]["id"] == "t1"
        text = json.dumps(env)
        assert SECRET not in text
        assert "hunter2" not in text
        assert "REDACTED" in text
        assert str(ctx["home"]) not in text
    finally:
        ctx["hub"].close()


@pytest.mark.federation
def test_query_sessions_and_messages_identity(tmp_path: Path) -> None:
    ctx = _cluster(tmp_path)
    try:
        sessions = ctx["query"].query("fleet_sessions", NODE_A, {"profile": "alpha", "limit": 2})
        assert sessions["state"] == "ok", sessions
        assert sessions["value"]["profile"] == "alpha"
        assert sessions["value"]["node_key"] == NODE_A
        assert SECRET not in json.dumps(sessions)
        rel = ctx["query"].query(
            "fleet_session_relations", NODE_A, {"profile": "alpha", "session": "s1"}
        )
        assert rel["state"] == "ok", rel
        assert rel["node_key"] == NODE_A
        msgs = ctx["query"].query(
            "fleet_session_messages",
            NODE_A,
            {"profile": "alpha", "session": "s1", "limit": 2},
        )
        assert msgs["state"] == "ok", msgs
        assert SECRET not in json.dumps(msgs)
        search = ctx["query"].query(
            "fleet_session_search",
            NODE_A,
            {"profile": "alpha", "query": "needle", "limit": 2},
        )
        assert search["state"] in ("ok", "empty"), search
        assert SECRET not in json.dumps(search)
    finally:
        ctx["hub"].close()


# --- paging / continuation tokens ---------------------------------------------------


@pytest.mark.federation
def test_session_paging_uses_opaque_hub_tokens(tmp_path: Path) -> None:
    ctx = _cluster(tmp_path)
    try:
        first = ctx["query"].query("fleet_sessions", NODE_A, {"profile": "alpha", "limit": 2})
        assert first["state"] == "ok", first
        assert first["has_more"] is True
        token = first["next_cursor"]
        assert isinstance(token, str) and token.startswith("fwq1.")
        assert first["value"]["next_cursor"] == token
        second = ctx["query"].query(
            "fleet_sessions", NODE_A, {"profile": "alpha", "limit": 2, "cursor": token}
        )
        assert second["state"] == "ok", second
        first_ids = {row["id"] for row in first["value"]["sessions"]}
        second_ids = {row["id"] for row in second["value"]["sessions"]}
        assert first_ids.isdisjoint(second_ids)
        assert second["has_more"] is False and second["next_cursor"] is None

        # Tampered token is rejected before any request is enqueued.
        before = len(ctx["hub"].store.pending_list_for_node(NODE_A))
        tampered = token[:-2] + ("00" if not token.endswith("00") else "11")
        bad = ctx["query"].query("fleet_sessions", NODE_A, {"profile": "alpha", "cursor": tampered})
        assert bad["state"] == "unknown" and bad["code"] == "E_SCHEMA_MISMATCH"
        assert len(ctx["hub"].store.pending_list_for_node(NODE_A)) == before

        # Cross-node / cross-params / cross-kind use is rejected.
        with pytest.raises(FederationError):
            decode_continuation(
                CONSUMER_TOKEN,
                token,
                node_key=NODE_B,
                kind="sessions_list",
                params={"profile": "alpha"},
            )
        with pytest.raises(FederationError):
            decode_continuation(
                CONSUMER_TOKEN,
                token,
                node_key=NODE_A,
                kind="sessions_list",
                params={"profile": "beta"},
            )
        with pytest.raises(FederationError):
            decode_continuation(
                CONSUMER_TOKEN,
                token,
                node_key=NODE_A,
                kind="session_messages",
                params={"profile": "alpha"},
            )
        with pytest.raises(FederationError):
            decode_continuation(
                "other-consumer",
                token,
                node_key=NODE_A,
                kind="sessions_list",
                params={"profile": "alpha"},
            )
    finally:
        ctx["hub"].close()


@pytest.mark.federation
def test_task_comments_paging_and_continuation_binding(tmp_path: Path) -> None:
    ctx = _cluster(tmp_path)
    try:
        params = {"board": "alpha", "task_id": "t1", "limit": 2}
        first = ctx["query"].query("fleet_task_comments", NODE_A, params)
        assert first["state"] == "ok", first
        assert first["has_more"] is True
        token = first["next_cursor"]
        assert isinstance(token, str) and token.startswith("fwq1.")
        assert "next_offset" not in first["value"]
        second = ctx["query"].query("fleet_task_comments", NODE_A, {**params, "cursor": token})
        assert second["state"] == "ok", second
        seen = {row["id"] for row in first["value"]["comments"]}
        seen |= {row["id"] for row in second["value"]["comments"]}
        assert len(seen) == 4  # page1 (2) + page2 (2); third page has 1
        assert second["has_more"] is True
        third = ctx["query"].query(
            "fleet_task_comments", NODE_A, {**params, "cursor": second["next_cursor"]}
        )
        assert third["state"] == "ok" and third["has_more"] is False
        assert len({row["id"] for row in third["value"]["comments"]}) == 1
        assert all(
            row["id"] not in {r["id"] for r in first["value"]["comments"]}
            for row in third["value"]["comments"]
        )
        # A cursor minted for one board does not work on another query shape.
        bad = ctx["query"].query(
            "fleet_task_comments",
            NODE_A,
            {"board": "alpha", "task_id": "t2", "limit": 2, "cursor": token},
        )
        assert bad["state"] == "unknown" and bad["code"] == "E_SCHEMA_MISMATCH"
    finally:
        ctx["hub"].close()


@pytest.mark.federation
def test_continuation_round_trip_helpers() -> None:
    token = encode_continuation(
        CONSUMER_TOKEN,
        node_key=NODE_A,
        kind="sessions_list",
        params={"profile": "alpha"},
        node_cursor="node-cursor-1",
    )
    assert (
        decode_continuation(
            CONSUMER_TOKEN,
            token,
            node_key=NODE_A,
            kind="sessions_list",
            params={"profile": "alpha"},
        )
        == "node-cursor-1"
    )
    assert "node-cursor-1" not in token


# --- access restriction and no-oracle -----------------------------------------------


@pytest.mark.federation
def test_consumer_scope_never_widens_node_allowlist(tmp_path: Path) -> None:
    ctx = _cluster(
        tmp_path,
        allow_boards=("alpha",),
        allow_profiles=("alpha",),
        scope={
            "nodes": [NODE_A],
            "boards": ["alpha", "beta"],
            "profiles": ["alpha", "beta"],
            "max_detail": "on-demand",
            "kinds": list(ALL_KINDS),
        },
    )
    try:
        ok = ctx["query"].query("fleet_task_detail", NODE_A, {"board": "alpha", "task_id": "t1"})
        assert ok["state"] == "ok"
        # beta is in the consumer scope but NOT in the node allowlist: denied.
        denied = ctx["query"].query("fleet_task_detail", NODE_A, {"board": "beta", "task_id": "t1"})
        assert denied["state"] == "unknown" and denied["code"] == "E_NOT_FOUND"
        # Default-deny node allowlist (empty) exports nothing even for allowed consumer.
        ctx["node"].allowlist = NodeAllowlist()
        denied2 = ctx["query"].query(
            "fleet_task_detail", NODE_A, {"board": "alpha", "task_id": "t1"}
        )
        assert denied2["state"] == "unknown" and denied2["code"] == "E_NOT_FOUND"
    finally:
        ctx["hub"].close()


@pytest.mark.federation
def test_no_oracle_denied_vs_missing_identical(tmp_path: Path) -> None:
    ctx = _cluster(tmp_path)
    try:
        missing_task = ctx["query"].query(
            "fleet_task_detail", NODE_A, {"board": "alpha", "task_id": "does-not-exist"}
        )
        denied_board = ctx["query"].query(
            "fleet_task_detail", NODE_A, {"board": "beta", "task_id": "does-not-exist"}
        )
        unknown_node = ctx["query"].query(
            "fleet_task_detail",
            "00000000000000000000000000000000",
            {"board": "alpha", "task_id": "does-not-exist"},
        )
        for env in (missing_task, denied_board, unknown_node):
            assert env["state"] == "unknown"
            assert env["code"] == "E_NOT_FOUND"
            assert env["reason"] == "not found"
            assert env["value"] is None
        assert _core_fields(missing_task) == _core_fields(denied_board)
        assert _core_fields(missing_task)[:4] == _core_fields(unknown_node)[:4]
    finally:
        ctx["hub"].close()


# --- revocation, transport loss, states ---------------------------------------------


@pytest.mark.federation
def test_credential_revocation_stops_queries(tmp_path: Path) -> None:
    ctx = _cluster(tmp_path)
    try:
        assert ctx["node"].credential_id is not None
        ctx["hub"].revoke_credential(ctx["node"].credential_id, "synthetic revocation")
        env = ctx["query"].query("fleet_task_detail", NODE_A, {"board": "alpha", "task_id": "t1"})
        assert env["state"] == "unknown"
        assert env["code"] == "E_REVOKED"
        assert env["value"] is None
        assert SECRET not in json.dumps(env)
    finally:
        ctx["hub"].close()


@pytest.mark.federation
def test_connection_loss_reconnect_distinct_states(tmp_path: Path) -> None:
    ctx = _cluster(tmp_path)
    try:
        healthy = ctx["query"].query(
            "fleet_task_detail", NODE_A, {"board": "alpha", "task_id": "t1"}
        )
        assert healthy["state"] == "ok"
        # Node stops polling and hub clock moves past the stale window.
        ctx["clock"].advance(STALE_AFTER_S + 5)
        stale_q = HubQueryClient(ctx["hub"], CONSUMER_TOKEN, pump=None, timeout_s=0.0)
        stale = stale_q.query("fleet_task_detail", NODE_A, {"board": "alpha", "task_id": "t1"})
        assert stale["state"] == "stale"
        assert stale["code"] == "E_STALE_BUDGET"
        assert stale["last_good_at"] is not None
        assert stale["value"]["last_good_at"] is not None
        assert stale["state"] != "empty"
        # Further silence is unreachable, still never empty.
        ctx["clock"].advance(UNREACHABLE_AFTER_S)
        unreachable = stale_q.query(
            "fleet_task_detail", NODE_A, {"board": "alpha", "task_id": "t1"}
        )
        assert unreachable["state"] == "unreachable"
        assert unreachable["code"] == "E_TRANSPORT_TIMEOUT"
        assert unreachable["last_good_at"] is not None
        assert unreachable["value"]["last_good_at"] is not None
        assert unreachable["state"] != "empty"
        # Reconnect: fresh heartbeat returns node to connected and queries work again.
        ctx["node"].heartbeat()
        reconnected = ctx["query"].query(
            "fleet_task_detail", NODE_A, {"board": "alpha", "task_id": "t1"}
        )
        assert reconnected["state"] == "ok", reconnected
    finally:
        ctx["hub"].close()


@pytest.mark.federation
def test_empty_only_from_successful_zero_row_read(tmp_path: Path) -> None:
    ctx = _cluster(tmp_path)
    try:
        empty = ctx["query"].query(
            "fleet_task_comments", NODE_A, {"board": "alpha", "task_id": "t_empty"}
        )
        assert empty["state"] == "empty", empty
        assert empty["code"] is None
        assert empty["value"]["comments"] == []
        assert empty["value"]["node_key"] == NODE_A
        # Same read when the node is silent is unavailable, never empty.
        ctx["clock"].advance(UNREACHABLE_AFTER_S + 5)
        silent_q = HubQueryClient(ctx["hub"], CONSUMER_TOKEN, pump=None, timeout_s=0.0)
        unavailable = silent_q.query(
            "fleet_task_comments", NODE_A, {"board": "alpha", "task_id": "t_empty"}
        )
        assert unavailable["state"] in ("stale", "unreachable")
        assert unavailable["state"] != "empty"
    finally:
        ctx["hub"].close()


# --- node-side handler safety -------------------------------------------------------


@pytest.mark.federation
def test_node_read_api_rejects_malicious_requests(tmp_path: Path) -> None:
    _cfg, _home, api = _build_env(tmp_path)
    bad_kind = api.handle("exec_shell", {"command": "id"}, {})
    assert bad_kind["state"] == "unknown" and bad_kind["code"] == "E_REQUEST_UNKNOWN"
    missing = api.handle("task_detail", {"board": "alpha"}, {})
    assert missing["state"] == "unknown" and missing["code"] == "E_SCHEMA_MISMATCH"
    path_inject = api.handle(
        "task_detail", {"board": "alpha", "task_id": "t1", "path": "/etc/passwd"}, {}
    )
    assert path_inject["state"] == "ok"
    assert "/etc/passwd" not in json.dumps(path_inject)
    # Unknown extra params are ignored for forward compatibility; no file/DB/shell access.
    assert (
        api.handle(
            "session_relations",
            {"profile": "alpha", "session": "s1", "url": "file:///etc/passwd"},
            {},
        )["state"]
        == "ok"
    )
    bad_page = api.handle(
        "task_comments", {"board": "alpha", "task_id": "t1"}, {"cursor": "abc", "limit": 2}
    )
    assert bad_page["state"] == "unknown" and bad_page["code"] == "E_SCHEMA_MISMATCH"
