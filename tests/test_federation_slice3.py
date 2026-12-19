"""M5c slice 3: CLI/Hub startup wiring, query audit and synthetic two-node TLS E2E."""

from __future__ import annotations

import json
import sqlite3
import stat
from pathlib import Path
from typing import Any

import pytest

from hermes_fleetwatch import __main__ as entry
from hermes_fleetwatch.core.config import Config
from hermes_fleetwatch.federation.clock import FakeClock
from hermes_fleetwatch.federation.config import ConfigError, FederationConfig
from hermes_fleetwatch.federation.crypto import keypair_from_seed
from hermes_fleetwatch.federation.cursor import (
    CursorKeyring,
    issue_token,
    load_keyring_file,
    save_keyring_file,
    verify_token,
)
from hermes_fleetwatch.federation.errors import FederationError
from hermes_fleetwatch.federation.hub import HubCore
from hermes_fleetwatch.federation.loopback import LoopbackHttpTransport, LoopbackHubServer
from hermes_fleetwatch.federation.node import NodeAllowlist, NodeClient, synthetic_identity
from hermes_fleetwatch.federation.query import HubQueryClient, NodeReadApi
from hermes_fleetwatch.federation.schemas import REQUEST_KINDS
from hermes_fleetwatch.mcp_server import server as server_mod
from tests.test_federation_query import (
    ALL_KINDS,
    BASE_TS,
    CONSUMER_TOKEN,
    NODE_A,
    NODE_B,
    SECRET,
    T0,
    _cluster,
)
from tests.test_federation_v11 import _synthetic_tls
from tests.test_kanban_ro import SCHEMA as KANBAN_SCHEMA
from tests.test_mcp_server import _run
from tests.test_sessions import BASE, Home

CONSUMER_ID = "stdio-maint-lead"


def _write_consumer_auth(path: Path, *, token: str = CONSUMER_TOKEN, mode: int = 0o600) -> Path:
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "hub_url": "https://127.0.0.1:9/v1",
                "hub_fingerprint": "ab" * 32,
                "consumer_id": CONSUMER_ID,
                "token": token,
                "protocol_versions": ["1.0", "1.1"],
            }
        ),
        encoding="utf-8",
    )
    path.chmod(mode)
    return path


def _write_config(
    path: Path,
    *,
    consumer_auth: Path | None = None,
    keyring: Path | None = None,
    enabled: bool = True,
) -> Path:
    federation: dict[str, Any] = {
        "enabled": enabled,
        "hub": {"id": "hub-synth-slice3"},
    }
    if keyring is not None:
        federation["hub"]["cursor_keyring_file"] = str(keyring)
    if consumer_auth is not None:
        federation["consumer"] = {"auth_file": str(consumer_auth)}
    path.write_text(json.dumps({"federation": federation}), encoding="utf-8")
    return path


def _save_keyring(path: Path, keyring: CursorKeyring | None = None) -> CursorKeyring:
    keyring = keyring if keyring is not None else CursorKeyring.generate()
    save_keyring_file(keyring, path)
    return keyring


def _write_board(
    home: Path, slug: str, tasks: list[dict[str, Any]], *, with_db: bool = True
) -> None:
    board_dir = home / "kanban" / "boards" / slug
    board_dir.mkdir(parents=True, exist_ok=True)
    (board_dir / "board.json").write_text(json.dumps({"slug": slug}), encoding="utf-8")
    if not with_db:
        return
    con = sqlite3.connect(board_dir / "kanban.db")
    con.executescript(KANBAN_SCHEMA)
    for task in tasks:
        con.execute(
            "INSERT INTO tasks (id, title, body, assignee, status, created_at) "
            "VALUES (?,?,?,?,?,?)",
            (
                task["id"],
                task["title"],
                task.get("body", ""),
                task.get("assignee"),
                task.get("status", "todo"),
                task.get("created_at", BASE_TS + 10),
            ),
        )
    con.commit()
    con.close()


def _build_like_env(
    root: Path,
    *,
    profile: str,
    boards: list[str],
    tasks: dict[str, list[dict[str, Any]]],
    sessions: list[tuple[str, str]],
) -> tuple[Config, Path, NodeReadApi]:
    home = root / "home"
    holder = Home(home, profile=profile)
    con = holder.build()
    for session_id, title in sessions:
        holder.add_session(con, session_id, started=BASE, last=BASE + 10, title=title)
        holder.add_message(
            con, session_id, "user", f"message for {session_id} {SECRET}", ts=BASE + 1
        )
    for slug in boards:
        if slug == "mac-missing":
            continue  # allowlisted board intentionally has no directory/kanban.db
        if slug == "tp-empty":
            _write_board(home, slug, [], with_db=True)
        else:
            _write_board(home, slug, tasks.get(slug, []), with_db=True)
    cfg = Config.from_mapping(
        {
            "homes": [str(home)],
            "boards": {"include": boards},
            "sessions": {
                "allow_profiles": [profile],
                "default_limit": 2,
                "max_limit": 100,
                "response_budget_bytes": 65536,
            },
            "kanban": {"enabled": True},
        }
    )
    api = NodeReadApi(cfg, tmp_root=root / "scratch")
    return cfg, home, api


@pytest.mark.federation
def test_federation_config_explicit_paths_only(tmp_path: Path) -> None:
    auth = tmp_path / "consumer.json"
    keyring = tmp_path / "cursor-keyring.json"
    cfg = FederationConfig.from_mapping(
        {
            "federation": {
                "enabled": True,
                "hub": {
                    "cursor_keyring_file": str(keyring),
                    "protocol_versions": ["1.0", "1.1"],
                },
                "consumer": {"auth_file": str(auth)},
            }
        }
    )
    assert cfg.consumer_auth_file == str(auth)
    assert cfg.cursor_keyring_file == str(keyring)
    assert cfg.protocol_versions == ("1.0", "1.1")
    for bad in (
        {"consumer": {"auth_file": "relative/consumer.json"}},
        {"consumer": {"auth_file": "~/consumer.json"}},
        {"consumer": {"auth_file": "/tmp/../consumer.json"}},
        {"hub": {"cursor_keyring_file": "relative/keyring.json"}},
        {"hub": {"protocol_versions": ["1.1", "1.0"]}},
    ):
        with pytest.raises(ConfigError):
            FederationConfig.from_mapping({"federation": {"enabled": True, **bad}})
    with pytest.raises(ConfigError):
        FederationConfig.from_mapping(
            {"federation": {"enabled": True, "consumer": {"unknown": True}}}
        )


@pytest.mark.federation
def test_cli_status_loads_explicit_auth_and_keyring(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    auth = _write_consumer_auth(tmp_path / "consumer-auth.json")
    keyring_path = tmp_path / "cursor-keyring.json"
    keyring = _save_keyring(keyring_path)
    config = _write_config(tmp_path / "federation.json", consumer_auth=auth, keyring=keyring_path)
    rc = entry.main(["federation", "status", "--config", str(config), "--json"])
    out = capsys.readouterr()
    assert rc == 0, out.err
    document = json.loads(out.out)
    assert document["consumer_auth_configured"] is True
    assert document["consumer_auth_valid"] is True
    assert document["consumer_auth_consumer_id"] == CONSUMER_ID
    assert document["cursor_keyring_configured"] is True
    assert document["cursor_keyring_valid"] is True
    assert document["cursor_keyring_active_kid"] == keyring.active().kid
    assert CONSUMER_TOKEN not in out.out and CONSUMER_TOKEN not in out.err

    # Insecure consumer-auth mode fails closed at the CLI start path without leaking tokens.
    auth.chmod(0o644)
    rc = entry.main(["federation", "status", "--config", str(config), "--json"])
    out = capsys.readouterr()
    assert rc != 0
    combined = out.out + out.err
    assert "E_AUTH_CONFIG_INVALID" in combined
    assert CONSUMER_TOKEN not in combined
    assert stat.S_IMODE(auth.stat().st_mode) == 0o644  # never auto-repaired

    # A symlinked keyring is rejected with a generic reason.
    auth.chmod(0o600)
    real = tmp_path / "real-keyring.json"
    keyring_path.rename(real)
    keyring_path.symlink_to(real)
    rc = entry.main(["federation", "status", "--config", str(config), "--json"])
    out = capsys.readouterr()
    assert rc == 4
    assert "cursor keyring" in out.err
    assert "regular file" in out.err


@pytest.mark.federation
def test_cli_keyring_rotate_and_revoke_are_usable_synthetically(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    keyring_path = tmp_path / "cursor-keyring.json"
    original = _save_keyring(keyring_path)
    old_kid = original.active().kid
    token = issue_token(
        original,
        consumer_id=CONSUMER_ID,
        node_key=NODE_A,
        kind="boards_list",
        params={},
        limit=1,
        node_cursor="b:mac-ops",
        now=T0,
    )
    config = _write_config(tmp_path / "federation.json", keyring=keyring_path)

    rc = entry.main(["federation", "keyring", "rotate", "--config", str(config), "--json"])
    out = capsys.readouterr()
    assert rc == 0, out.err
    rotated = json.loads(out.out)
    new_kid = rotated["new_kid"]
    assert new_kid != old_kid
    assert rotated["active_kid"] == new_kid
    states = {item["kid"]: item["state"] for item in rotated["keys"]}
    assert states[old_kid] == "verify-only" and states[new_kid] == "active"
    material = keyring_document_keys(original) + keyring_document_keys(
        load_keyring_file(keyring_path)
    )
    assert '"key":' not in out.out
    assert all(item not in out.out for item in material)
    saved = load_keyring_file(keyring_path)
    assert stat.S_IMODE(keyring_path.stat().st_mode) == 0o600
    assert saved.keys[old_kid].state == "verify-only"
    # The old token still verifies during the overlap window under verify-only.
    seen: set[str] = set()

    def consume(jti: str, _expires: int) -> bool:
        if jti in seen:
            return False
        seen.add(jti)
        return True

    node_cursor, _payload = verify_token(
        saved,
        consumer_id=CONSUMER_ID,
        token=token,
        node_key=NODE_A,
        kind="boards_list",
        params={},
        limit=1,
        now=T0 + 1,
        replay_consume=consume,
    )
    assert node_cursor == "b:mac-ops"

    rc = entry.main(
        [
            "federation",
            "keyring",
            "revoke",
            "--config",
            str(config),
            "--kid",
            old_kid,
            "--json",
        ]
    )
    out = capsys.readouterr()
    assert rc == 0, out.err
    revoked = json.loads(out.out)
    assert revoked["revoked_kid"] == old_kid
    assert revoked["active_kid"] == new_kid
    assert old_kid not in {item["kid"] for item in revoked["keys"]}
    assert '"key":' not in out.out
    reloaded_material = keyring_document_keys(load_keyring_file(keyring_path))
    assert all(item not in out.out for item in reloaded_material)
    reloaded = load_keyring_file(keyring_path)
    assert old_kid not in reloaded.keys
    with pytest.raises(FederationError) as excinfo:
        verify_token(
            reloaded,
            consumer_id=CONSUMER_ID,
            token=token,
            node_key=NODE_A,
            kind="boards_list",
            params={},
            limit=1,
            now=T0 + 2,
            replay_consume=consume,
        )
    assert excinfo.value.code == "E_CURSOR_INVALID"

    rc = entry.main(
        [
            "federation",
            "keyring",
            "revoke",
            "--config",
            str(config),
            "--kid",
            "unknown-kid-1",
            "--json",
        ]
    )
    out = capsys.readouterr()
    assert rc == 4
    assert "unknown cursor key id" in out.err


@pytest.mark.federation
def test_hub_from_config_loads_explicit_keyring_and_consumer_auth(tmp_path: Path) -> None:
    auth = _write_consumer_auth(tmp_path / "consumer-auth.json")
    keyring_path = tmp_path / "cursor-keyring.json"
    keyring = _save_keyring(keyring_path)
    config_path = _write_config(
        tmp_path / "federation.json", consumer_auth=auth, keyring=keyring_path
    )
    raw = json.loads(config_path.read_text(encoding="utf-8"))
    cfg = FederationConfig.from_mapping(raw)
    hub = HubCore.from_config(
        cfg,
        hub_keypair=keypair_from_seed(bytes([9]) * 32),
        store_path=tmp_path / "hub.sqlite3",
        clock=FakeClock(T0),
    )
    try:
        assert set(hub.cursor_keyring.keys) == set(keyring.keys)
        assert hub.cursor_keyring.active().kid == keyring.active().kid
    finally:
        hub.close()

    # Missing explicit keyring path never silently generates an ephemeral keyring.
    no_keyring = FederationConfig.from_mapping(
        {"federation": {"enabled": True, "hub": {"state_dir": str(tmp_path / "state")}}}
    )
    with pytest.raises(ConfigError):
        HubCore.from_config(
            no_keyring,
            hub_keypair=keypair_from_seed(bytes([9]) * 32),
            store_path=tmp_path / "never.sqlite3",
        )

    keyring_path.chmod(0o644)
    with pytest.raises(ConfigError) as excinfo:
        HubCore.from_config(
            cfg,
            hub_keypair=keypair_from_seed(bytes([9]) * 32),
            store_path=tmp_path / "never.sqlite3",
        )
    message = str(excinfo.value)
    assert "0600" in message
    # No key material is echoed by the validation error.
    material = keyring_document_keys(keyring)
    assert all(item not in message for item in material)


def keyring_document_keys(keyring: CursorKeyring) -> list[str]:
    import base64

    return [
        base64.urlsafe_b64encode(key.key).rstrip(b"=").decode("ascii")
        for key in keyring.keys.values()
    ]


@pytest.mark.federation
def test_mcp_consumer_config_flag_loads_and_fails_closed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    auth = _write_consumer_auth(tmp_path / "consumer-auth.json")
    rc = server_mod.main(
        [
            "--homes",
            str(home),
            "--consumer-config",
            str(auth),
            "--check",
        ]
    )
    out = capsys.readouterr()
    assert rc == 0, out.err
    summary = json.loads(out.out)
    assert summary["consumer"]["configured"] is True
    assert summary["consumer"]["consumer_id"] == CONSUMER_ID
    assert CONSUMER_TOKEN not in out.out and CONSUMER_TOKEN not in out.err
    assert len(summary["tools"]) == 18

    auth.chmod(0o644)
    rc = server_mod.main(["--homes", str(home), "--consumer-config", str(auth), "--check"])
    out = capsys.readouterr()
    assert rc == 5
    combined = out.out + out.err
    assert "E_AUTH_CONFIG_INVALID" in combined
    assert CONSUMER_TOKEN not in combined
    assert stat.S_IMODE(auth.stat().st_mode) == 0o644


@pytest.mark.federation
def test_hub_query_audit_is_metadata_only(tmp_path: Path) -> None:
    ctx = _cluster(tmp_path)
    try:
        ctx["query"].query("fleet_tasks", NODE_A, {"board": "alpha", "limit": 1})
        ctx["hub"].revoke_consumer("consumer-1")
        revoked = ctx["query"].query("fleet_boards", NODE_A, {})
        assert revoked["code"] == "E_CONSUMER_REVOKED"
        events = [e for e in ctx["hub"].audit_events() if e["event"] == "hub_query"]
        assert len(events) == 2, events
        first = events[0]["detail"]
        assert first["consumer_id"] == "consumer-1"
        assert first["node"] == NODE_A
        assert first["kind"] == "tasks_list"
        assert first["outcome"] == "ok"
        assert first["code"] is None
        assert isinstance(first["bytes"], int) and first["bytes"] > 0
        second = events[1]["detail"]
        assert second["consumer_id"] == "consumer-1"
        assert second["outcome"] == "unknown"
        assert second["code"] == "E_CONSUMER_REVOKED"
        blob = json.dumps(events, sort_keys=True)
        for forbidden in (CONSUMER_TOKEN, SECRET, "hunter2", "password", "/home", "body"):
            assert forbidden not in blob
    finally:
        ctx["hub"].close()


@pytest.mark.federation
def test_two_nodes_mutual_tls_e2e_outage_revocation_disconnect(tmp_path: Path) -> None:
    server_ctx, client_ctx = _synthetic_tls(tmp_path)
    clock = FakeClock(T0)
    hub = HubCore(
        hub_keypair=keypair_from_seed(bytes([7]) * 32),
        store_path=":memory:",
        clock=clock,
        hub_id="hub-synth-slice3",
    )
    server = LoopbackHubServer(hub, ssl_context=server_ctx).start()
    try:
        cfg_a, home_a, api_a = _build_like_env(
            tmp_path / "mac-like",
            profile="mac-prof",
            boards=["mac-ops", "mac-missing"],
            tasks={
                "mac-ops": [
                    {
                        "id": "T-101",
                        "title": f"mac task {SECRET}",
                        "body": f"mac body {SECRET} password=hunter2",
                        "assignee": "mac-prof",
                        "status": "running",
                    },
                    {"id": "T-102", "title": "mac done", "status": "done"},
                ]
            },
            sessions=[("sess-mac-1", "mac session")],
        )
        cfg_b, home_b, api_b = _build_like_env(
            tmp_path / "thinkpad-like",
            profile="tp-prof",
            boards=["tp-ops", "tp-empty"],
            tasks={"tp-ops": [{"id": "T-201", "title": "tp task"}]},
            sessions=[("sess-tp-1", "tp session")],
        )
        transport_a = LoopbackHttpTransport(server.base_url, ssl_context=client_ctx)
        transport_b = LoopbackHttpTransport(server.base_url, ssl_context=client_ctx)
        nodes: dict[str, NodeClient] = {}
        for node_key, seed, transport, api in (
            (NODE_A, 1, transport_a, api_a),
            (NODE_B, 2, transport_b, api_b),
        ):
            node = NodeClient(
                identity=synthetic_identity(node_key=node_key, seed=bytes([seed]) * 32),
                transport=transport,
                clock=clock,
                allowlist=NodeAllowlist.from_lists(
                    boards=("mac-ops", "mac-missing")
                    if node_key == NODE_A
                    else ("tp-ops", "tp-empty"),
                    profiles=("mac-prof",) if node_key == NODE_A else ("tp-prof",),
                    kinds=list(REQUEST_KINDS),
                ),
                request_handler=api.handle,
                hub_fingerprint=hub.hub_fingerprint,
            )
            node.enroll(hub.create_invite())
            node.hello()
            node.heartbeat()
            assert node.protocol_version == "1.1"
            nodes[node_key] = node
        hub.register_consumer(
            CONSUMER_ID,
            CONSUMER_TOKEN,
            {
                "nodes": [NODE_A, NODE_B],
                "boards": ["mac-ops", "mac-missing", "tp-ops", "tp-empty"],
                "profiles": ["mac-prof", "tp-prof"],
                "max_detail": "on-demand",
                "kinds": list(ALL_KINDS),
            },
        )

        down: set[str] = set()

        def pump() -> None:
            for key, node in nodes.items():
                if key in down:
                    continue
                try:
                    node.poll(wait_s=0)
                except Exception:
                    pass

        query = HubQueryClient(hub, CONSUMER_TOKEN, pump=pump, timeout_s=0.4)
        mcp_server = server_mod.build_server(cfg_a, tmp_root=tmp_path / "scratch", hub_query=query)

        # boards/tasks/agents/session_detail from both nodes through the existing MCP surface.
        is_error, boards_a, text = _run(mcp_server, "fleet_boards", {"node_key": NODE_A})
        assert is_error is False and boards_a["state"] == "unreachable", json.dumps(boards_a)
        assert SECRET not in text and str(home_a) not in text
        rows_a = {row["board"]: row for row in boards_a["value"]["boards"]}
        assert rows_a["mac-ops"]["state"] == "ok"
        assert rows_a["mac-ops"]["task_count"] == 2
        assert rows_a["mac-missing"]["state"] == "unreachable"
        assert rows_a["mac-missing"]["task_count"] is None
        assert rows_a["mac-missing"]["counts_by_status"] is None

        is_error, boards_b, text = _run(mcp_server, "fleet_boards", {"node_key": NODE_B})
        assert is_error is False and boards_b["state"] == "ok", boards_b
        assert SECRET not in text and str(home_b) not in text
        rows_b = {row["board"]: row for row in boards_b["value"]["boards"]}
        assert set(rows_b) == {"tp-ops", "tp-empty"}
        assert rows_b["tp-empty"]["state"] == "empty"
        assert {"mac-ops", "mac-missing"}.isdisjoint(rows_b)

        is_error, tasks_a, text = _run(
            mcp_server,
            "fleet_tasks",
            {"board": "mac-ops", "node_key": NODE_A, "limit": 1},
        )
        assert is_error is False and tasks_a["state"] == "ok", tasks_a
        assert tasks_a["has_more"] is True and tasks_a["next_cursor"].startswith("fwq2.")
        assert [t["id"] for t in tasks_a["value"]["tasks"]] == ["T-102"]
        assert SECRET not in text and "hunter2" not in text and "password" not in text
        page2 = _run(
            mcp_server,
            "fleet_tasks",
            {
                "board": "mac-ops",
                "node_key": NODE_A,
                "limit": 1,
                "cursor": tasks_a["next_cursor"],
            },
        )[1]
        assert page2["state"] == "ok", page2
        assert [t["id"] for t in page2["value"]["tasks"]] == ["T-101"]

        tasks_b = _run(mcp_server, "fleet_tasks", {"board": "tp-ops", "node_key": NODE_B})[1]
        assert tasks_b["state"] == "ok", tasks_b
        assert [t["id"] for t in tasks_b["value"]["tasks"]] == ["T-201"]
        empty_b = _run(mcp_server, "fleet_tasks", {"board": "tp-empty", "node_key": NODE_B})[1]
        assert empty_b["state"] == "empty" and empty_b["code"] is None, empty_b
        assert empty_b["value"]["tasks"] == []

        agents_a = _run(mcp_server, "fleet_agents", {"node_key": NODE_A})[1]
        assert agents_a["state"] in ("ok", "empty"), agents_a
        agents_b = _run(mcp_server, "fleet_agents", {"node_key": NODE_B})[1]
        assert agents_b["state"] in ("ok", "empty"), agents_b

        detail_a = _run(
            mcp_server,
            "fleet_session_relations",
            {"profile": "mac-prof", "session": "sess-mac-1", "node_key": NODE_A},
        )[1]
        assert detail_a["state"] == "ok", detail_a
        assert detail_a["value"]["session"]["id"] == "sess-mac-1"
        assert "messages" not in json.dumps(detail_a)
        assert SECRET not in json.dumps(detail_a) and str(home_a) not in json.dumps(detail_a)
        detail_b = _run(
            mcp_server,
            "fleet_session_relations",
            {"profile": "tp-prof", "session": "sess-tp-1", "node_key": NODE_B},
        )[1]
        assert detail_b["state"] == "ok", detail_b
        assert detail_b["value"]["session"]["id"] == "sess-tp-1"
        assert "messages" not in json.dumps(detail_b)
        assert SECRET not in json.dumps(detail_b) and str(home_b) not in json.dumps(detail_b)

        audit_queries = [e for e in hub.audit_events() if e["event"] == "hub_query"]
        assert len(audit_queries) >= 10
        for event in audit_queries:
            detail = event["detail"]
            assert detail["consumer_id"] == CONSUMER_ID
            assert detail["node"] in (NODE_A, NODE_B)
            assert isinstance(detail["kind"], str) and detail["kind"]
            assert isinstance(detail["outcome"], str)
            assert isinstance(detail["bytes"], int) and detail["bytes"] > 0
        audit_blob = json.dumps(hub.audit_events(), sort_keys=True)
        for forbidden in (CONSUMER_TOKEN, SECRET, "hunter2", "password", "message for"):
            assert forbidden not in audit_blob

        # Node down: never cached rows and never empty.
        down.add(NODE_A)
        lost = _run(mcp_server, "fleet_tasks", {"board": "mac-ops", "node_key": NODE_A})[1]
        assert lost["state"] == "unreachable", lost
        assert lost["value"] is None and lost["live"] is False
        assert lost["state"] != "empty"

        # Consumer revocation fails closed before any node work (E_CONSUMER_REVOKED).
        hub.revoke_consumer(CONSUMER_ID)
        revoked = _run(mcp_server, "fleet_boards", {"node_key": NODE_B})[1]
        assert revoked["state"] == "unknown", revoked
        assert revoked["code"] == "E_CONSUMER_REVOKED"
        assert revoked["value"] is None

        # Disconnect: a fresh consumer sees unreachable, never an empty fleet.
        hub.register_consumer(
            "stdio-second",
            "synthetic-second-consumer-token-not-real",
            {
                "nodes": [NODE_A, NODE_B],
                "boards": ["mac-ops", "mac-missing", "tp-ops", "tp-empty"],
                "profiles": ["mac-prof", "tp-prof"],
                "max_detail": "on-demand",
                "kinds": list(ALL_KINDS),
            },
        )
        query2 = HubQueryClient(
            hub, "synthetic-second-consumer-token-not-real", pump=pump, timeout_s=0.2
        )
        mcp2 = server_mod.build_server(cfg_b, tmp_root=tmp_path / "scratch", hub_query=query2)
        server.stop()
        gone = _run(mcp2, "fleet_boards", {"node_key": NODE_B})[1]
        assert gone["state"] == "unreachable", gone
        assert gone["value"] is None and gone["live"] is False
        assert gone["state"] != "empty"
        gone_tasks = _run(mcp2, "fleet_tasks", {"board": "tp-ops", "node_key": NODE_B})[1]
        assert gone_tasks["state"] == "unreachable"
        assert gone_tasks["value"] is None
        audit_all = [e for e in hub.audit_events() if e["event"] == "hub_query"]
        latest = audit_all[-1]["detail"]
        assert latest["node"] == NODE_B
        assert latest["outcome"] == "unreachable"
        assert CONSUMER_TOKEN not in json.dumps(hub.audit_events())
        assert "synthetic-second-consumer-token-not-real" not in json.dumps(hub.audit_events())
    finally:
        server.stop()
        hub.close()
