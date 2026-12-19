"""M5c slice 2: synthetic v1.1 negotiation, new kinds, fwq2 cursors, revocation."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from hermes_fleetwatch.federation.clock import FakeClock
from hermes_fleetwatch.federation.consumer_auth import load_consumer_auth
from hermes_fleetwatch.federation.crypto import keypair_from_seed
from hermes_fleetwatch.federation.errors import FederationError
from hermes_fleetwatch.federation.hub import HubCore
from hermes_fleetwatch.federation.loopback import LoopbackHttpTransport, LoopbackHubServer
from hermes_fleetwatch.federation.node import NodeAllowlist, NodeClient, synthetic_identity
from hermes_fleetwatch.federation.query import HubQueryClient
from hermes_fleetwatch.federation.schemas import REQUEST_KINDS, V11_REQUEST_KINDS
from hermes_fleetwatch.federation.transport import InProcessTransport
from hermes_fleetwatch.mcp_server import server as server_mod
from tests.test_federation_query import (
    ALL_KINDS,
    CONSUMER_TOKEN,
    NODE_A,
    NODE_B,
    SECRET,
    T0,
    _build_env,
    _cluster,
)
from tests.test_mcp_server import _run


@pytest.mark.federation
def test_v11_negotiates_and_serves_all_new_kinds(tmp_path: Path) -> None:
    ctx = _cluster(tmp_path)
    try:
        assert ctx["node"].protocol_version == "1.1"
        q = ctx["query"]
        boards = q.query("fleet_boards", NODE_A, {})
        assert boards["state"] == "ok", boards
        assert boards["value"]["boards"], boards
        tasks = q.query("fleet_tasks", NODE_A, {"board": "alpha"})
        assert tasks["state"] == "ok", tasks
        assert tasks["value"]["tasks"], tasks
        summary = q.query("fleet_boards", NODE_A, {})
        assert summary["live"] is True
        task = q.query("fleet_task_summary", NODE_A, {"board": "alpha", "task_id": "t1"})
        assert task["state"] == "ok", task
        agents = q.query("fleet_agents", NODE_A, {})
        assert agents["state"] in ("ok", "unknown", "empty"), agents
        agent = q.query("fleet_agent_summary", NODE_A, {"profile": "alpha", "session_id": "s1"})
        assert agent["state"] in ("ok", "unknown"), agent
        workers = q.query("fleet_workers", NODE_A, {"board": "alpha"})
        assert workers["state"] in ("ok", "empty", "unknown"), workers
        detail = q.query("fleet_session_detail", NODE_A, {"profile": "alpha", "session_id": "s1"})
        assert detail["state"] in ("ok", "unknown"), detail
        for env in (boards, tasks, task, agents, agent, workers, detail):
            text = json.dumps(env)
            assert SECRET not in text
            assert str(ctx["home"]) not in text
    finally:
        ctx["hub"].close()


@pytest.mark.federation
def test_v11_paging_fwq2_tamper_replay(tmp_path: Path) -> None:
    ctx = _cluster(tmp_path)
    try:
        q = ctx["query"]
        first = q.query("fleet_tasks", NODE_A, {"board": "alpha", "limit": 1})
        assert first["state"] == "ok", first
        tok = first["next_cursor"]
        assert isinstance(tok, str) and tok.startswith("fwq2.")
        second = q.query("fleet_tasks", NODE_A, {"board": "alpha", "limit": 1, "cursor": tok})
        assert second["state"] == "ok", second
        # replay of the consumed token is rejected
        replay = q.query("fleet_tasks", NODE_A, {"board": "alpha", "limit": 1, "cursor": tok})
        assert replay["state"] == "unknown"
        assert replay["code"] == "E_CURSOR_INVALID"
        # tampered token rejected
        bad = tok[:-2] + ("AA" if not tok.endswith("AA") else "BB")
        tampered = q.query("fleet_tasks", NODE_A, {"board": "alpha", "limit": 1, "cursor": bad})
        assert tampered["state"] == "unknown"
        assert tampered["code"] == "E_CURSOR_INVALID"
    finally:
        ctx["hub"].close()


@pytest.mark.federation
def test_v11_revoked_consumer_fail_closed(tmp_path: Path) -> None:
    ctx = _cluster(tmp_path)
    try:
        ctx["hub"].revoke_consumer("consumer-1")
        env = ctx["query"].query("fleet_boards", NODE_A, {})
        assert env["state"] == "unknown", env
        assert env["code"] == "E_CONSUMER_REVOKED", env
        assert env["value"] is None, env
    finally:
        ctx["hub"].close()


@pytest.mark.federation
def test_v11_version_mismatch_fail_closed(tmp_path: Path) -> None:
    _cfg, _home, api = _build_env(tmp_path)
    clock = FakeClock(T0)
    hub = HubCore(
        hub_keypair=keypair_from_seed(bytes([7]) * 32),
        store_path=":memory:",
        clock=clock,
        hub_id="hub-synth-v11",
        protocol_versions=("1.1", "1.1"),
    )
    try:
        identity = synthetic_identity(node_key=NODE_A, seed=bytes([1]) * 32)
        node = NodeClient(
            identity=identity,
            transport=InProcessTransport(hub),
            clock=clock,
            allowlist=NodeAllowlist.from_lists(
                boards=("alpha",), profiles=("alpha",), kinds=list(REQUEST_KINDS)
            ),
            request_handler=api.handle,
            hub_fingerprint=hub.hub_fingerprint,
            protocol_versions=("1.0", "1.0"),
        )
        invite = hub.create_invite()
        with pytest.raises(FederationError) as excinfo:
            node.enroll(invite)
        assert excinfo.value.code == "E_PROTOCOL_VERSION_MISMATCH"
        assert excinfo.value.status == 400
        assert excinfo.value.retryable is False
        assert node._phase == "incompatible" or getattr(node, "state", None) == "incompatible"
    finally:
        hub.close()


@pytest.mark.federation
def test_consumer_auth_file_rejects_wrong_perms(tmp_path: Path) -> None:
    path = tmp_path / "consumer-auth.json"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "hub_url": "https://127.0.0.1:9/v1",
                "hub_fingerprint": "ab" * 32,
                "consumer_id": "consumer-1",
                "token": CONSUMER_TOKEN,
                "protocol_versions": ["1.0", "1.1"],
            }
        ),
        encoding="utf-8",
    )
    path.chmod(0o644)
    with pytest.raises(FederationError) as excinfo:
        load_consumer_auth(path)
    assert excinfo.value.code == "E_AUTH_CONFIG_INVALID"
    assert CONSUMER_TOKEN not in str(excinfo.value)
    path.chmod(0o600)
    loaded = load_consumer_auth(path)
    assert loaded.consumer_id == "consumer-1"
    assert loaded.protocol_versions == ("1.0", "1.1")
    assert CONSUMER_TOKEN not in repr(loaded)


@pytest.mark.federation
def test_v11_kinds_are_registered() -> None:
    assert set(V11_REQUEST_KINDS) <= set(REQUEST_KINDS)
    assert len(ALL_KINDS) == len(REQUEST_KINDS)


@pytest.mark.federation
def test_fwq2_rotation_scope_and_chain_deadline() -> None:
    from hermes_fleetwatch.federation.cursor import (
        CURSOR_MAX_CHAIN_S,
        CURSOR_TTL_S,
        CursorKeyring,
        issue_token,
        verify_token,
    )

    keyring = CursorKeyring.generate()
    now = 1_796_700_000
    old_tok = issue_token(
        keyring,
        consumer_id="c1",
        node_key=NODE_A,
        kind="tasks_list",
        params={"board": "alpha"},
        limit=10,
        board="alpha",
        node_cursor="o:10",
        now=now,
    )
    rotated = keyring.rotate()
    new_tok = issue_token(
        keyring,
        consumer_id="c1",
        node_key=NODE_A,
        kind="tasks_list",
        params={"board": "alpha"},
        limit=10,
        board="alpha",
        node_cursor="o:20",
        now=now + 1,
    )
    assert new_tok != old_tok
    seen: set[str] = set()

    def consume(jti: str, expires_at: int) -> bool:
        if jti in seen:
            return False
        seen.add(jti)
        return True

    # New token uses the rotated key and succeeds (at most one use).
    cur, payload = verify_token(
        keyring,
        consumer_id="c1",
        token=new_tok,
        node_key=NODE_A,
        kind="tasks_list",
        params={"board": "alpha"},
        limit=10,
        board="alpha",
        now=now + 2,
        replay_consume=consume,
    )
    assert cur == "o:20" and payload["cad"] == now + 1 + CURSOR_MAX_CHAIN_S
    with pytest.raises(FederationError):
        verify_token(
            keyring,
            consumer_id="c1",
            token=new_tok,
            node_key=NODE_A,
            kind="tasks_list",
            params={"board": "alpha"},
            limit=10,
            board="alpha",
            now=now + 2,
            replay_consume=consume,
        )
    # Overlap window: the old key stays verify-only until retired.
    old_cur, _ = verify_token(
        keyring,
        consumer_id="c1",
        token=old_tok,
        node_key=NODE_A,
        kind="tasks_list",
        params={"board": "alpha"},
        limit=10,
        board="alpha",
        now=now + 3,
        replay_consume=consume,
    )
    assert old_cur == "o:10"
    # Scope binding: wrong board, limit, consumer, node or kind all fail identically.
    for kwargs in (
        {"board": "beta"},
        {"limit": 11},
        {"consumer_id": "c2"},
        {"node_key": NODE_B},
        {"kind": "boards_list", "params": {}},
    ):
        args: dict[str, Any] = {
            "consumer_id": "c1",
            "token": new_tok,
            "node_key": NODE_A,
            "kind": "tasks_list",
            "params": {"board": "alpha"},
            "limit": 10,
            "board": "alpha",
            "now": now + 2,
            "replay_consume": consume,
        }
        args.update(kwargs)
        with pytest.raises(FederationError) as excinfo:
            verify_token(keyring, **args)
        assert excinfo.value.code == "E_CURSOR_INVALID"
    # Expiry and chain deadline.
    keyring.retire(rotated.kid)
    with pytest.raises(FederationError):
        verify_token(
            keyring,
            consumer_id="c1",
            token=old_tok,
            node_key=NODE_A,
            kind="tasks_list",
            params={"board": "alpha"},
            limit=10,
            board="alpha",
            now=now + 3,
            replay_consume=consume,
        )
    fresh = issue_token(
        keyring,
        consumer_id="c1",
        node_key=NODE_A,
        kind="tasks_list",
        params={"board": "alpha"},
        limit=10,
        board="alpha",
        node_cursor="o:30",
        now=now + 100,
    )
    with pytest.raises(FederationError):
        verify_token(
            keyring,
            consumer_id="c1",
            token=fresh,
            node_key=NODE_A,
            kind="tasks_list",
            params={"board": "alpha"},
            limit=10,
            board="alpha",
            now=now + 101 + min(CURSOR_TTL_S, CURSOR_MAX_CHAIN_S),
            replay_consume=consume,
        )


@pytest.mark.federation
def test_v11_allowlist_no_oracle(tmp_path: Path) -> None:
    ctx = _cluster(tmp_path, allow_boards=("alpha",))
    try:
        q = ctx["query"]
        denied = q.query("fleet_tasks", NODE_A, {"board": "beta"})
        missing = q.query("fleet_tasks", NODE_A, {"board": "gamma"})
        assert denied["state"] == "unknown" and denied["code"] == "E_NOT_FOUND"
        assert denied["value"] is None
        assert (denied["state"], denied["code"], denied["reason"], denied["value"]) == (
            missing["state"],
            missing["code"],
            missing["reason"],
            missing["value"],
        )
    finally:
        ctx["hub"].close()


@pytest.mark.federation
def test_v11_stopped_requires_targeted_durable_evidence(tmp_path: Path) -> None:
    import sqlite3

    ctx = _cluster(tmp_path)
    try:
        db = ctx["home"] / "kanban" / "boards" / "alpha" / "kanban.db"
        con = sqlite3.connect(db)
        con.execute("ALTER TABLE task_runs ADD COLUMN started_at INTEGER")
        con.execute("ALTER TABLE task_runs ADD COLUMN ended_at INTEGER")
        con.execute(
            "INSERT INTO task_runs (task_id, profile, status, started_at, ended_at) "
            "VALUES (?,?,?,?,?)",
            ("t1", "alpha", "completed", 1796700000, 1796700100),
        )
        con.commit()
        con.close()
        targeted = ctx["query"].query("fleet_workers", NODE_A, {"board": "alpha", "task_id": "t1"})
        assert targeted["state"] == "stopped", json.dumps(targeted)
        assert targeted["code"] is None
        assert targeted["live"] is True
        assert targeted["value"]["workers"][0]["worker_state"] == "stopped"
        assert targeted.get("stop_evidence") or targeted["value"]["workers"][0]["stop_evidence"]
        unfiltered = ctx["query"].query("fleet_workers", NODE_A, {"board": "alpha"})
        assert unfiltered["state"] != "stopped"
        assert all(w["worker_state"] != "stopped" for w in unfiltered["value"]["workers"] or [])
    finally:
        ctx["hub"].close()


@pytest.mark.federation
def test_v11_unreachable_is_distinct_from_empty_and_unknown(tmp_path: Path) -> None:
    from hermes_fleetwatch.federation.limits import UNREACHABLE_AFTER_S

    ctx = _cluster(tmp_path)
    try:
        ctx["clock"].set(T0 + UNREACHABLE_AFTER_S + 1)
        # no poller delivers a response, and the node is past the unreachable budget
        quiet = HubQueryClient(ctx["hub"], CONSUMER_TOKEN, pump=lambda: None, timeout_s=0.05)
        env = quiet.query("fleet_boards", NODE_A, {})
        assert env["state"] == "unreachable", env
        assert env["live"] is False
        assert env["code"] in ("E_TRANSPORT_TIMEOUT", "E_TRANSPORT_UNAVAILABLE")
    finally:
        ctx["hub"].close()


@pytest.mark.federation
def test_v11_connection_loss_then_reconnect(tmp_path: Path) -> None:
    from hermes_fleetwatch.federation.limits import UNREACHABLE_AFTER_S

    ctx = _cluster(tmp_path)
    try:
        node = ctx["node"]
        ctx["clock"].set(T0 + UNREACHABLE_AFTER_S + 1)
        quiet = HubQueryClient(ctx["hub"], CONSUMER_TOKEN, pump=lambda: None, timeout_s=0.05)
        lost = quiet.query("fleet_boards", NODE_A, {})
        assert lost["state"] == "unreachable", lost
        node.hello()
        ctx["clock"].set(T0 + UNREACHABLE_AFTER_S + 2)
        back = ctx["query"].query("fleet_boards", NODE_A, {})
        assert back["state"] == "ok", back
    finally:
        ctx["hub"].close()


def _synthetic_tls(tmp_path: Path) -> tuple[Any, Any]:
    """Throwaway CA + server + client certs for isolated mutual TLS on 127.0.0.1."""
    import datetime
    import ipaddress
    import ssl

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    now = datetime.datetime.now(datetime.timezone.utc)

    def key() -> Any:
        return rsa.generate_private_key(public_exponent=65537, key_size=2048)

    ca_key = key()
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "synthetic-test-ca")])
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(1001)
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=2))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(ca_key, hashes.SHA256())
    )

    def leaf(name: str, serial: int, usage: Any) -> tuple[Any, Any]:
        k = key()
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
        cert = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(ca_name)
            .public_key(k.public_key())
            .serial_number(serial)
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=2))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(
                x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
                critical=False,
            )
            .add_extension(x509.ExtendedKeyUsage([usage]), critical=False)
            .sign(ca_key, hashes.SHA256())
        )
        return k, cert

    server_key, server_cert = leaf("synthetic-hub", 2001, ExtendedKeyUsageOID.SERVER_AUTH)
    client_key, client_cert = leaf("synthetic-consumer", 2002, ExtendedKeyUsageOID.CLIENT_AUTH)
    certs = tmp_path / "tls"
    certs.mkdir()
    ca_path = certs / "ca.pem"
    ca_path.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
    srv_cert = certs / "server.pem"
    srv_key = certs / "server.key"
    srv_cert.write_bytes(server_cert.public_bytes(serialization.Encoding.PEM))
    srv_key.write_bytes(
        server_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    cli_cert = certs / "client.pem"
    cli_key = certs / "client.key"
    cli_cert.write_bytes(client_cert.public_bytes(serialization.Encoding.PEM))
    cli_key.write_bytes(
        client_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(str(srv_cert), str(srv_key))
    server_ctx.load_verify_locations(str(ca_path))
    server_ctx.verify_mode = ssl.CERT_REQUIRED
    client_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    client_ctx.load_verify_locations(str(ca_path))
    client_ctx.load_cert_chain(str(cli_cert), str(cli_key))
    client_ctx.check_hostname = True
    client_ctx.verify_mode = ssl.CERT_REQUIRED
    return server_ctx, client_ctx


@pytest.mark.federation
def test_two_nodes_over_mutual_tls_one_mcp_entry_point(tmp_path: Path) -> None:
    server_ctx, client_ctx = _synthetic_tls(tmp_path)
    clock = FakeClock(T0)
    hub = HubCore(
        hub_keypair=keypair_from_seed(bytes([7]) * 32),
        store_path=":memory:",
        clock=clock,
        hub_id="hub-synth-tls",
    )
    server = LoopbackHubServer(hub, ssl_context=server_ctx).start()
    try:
        cfg_a, home_a, api_a = _build_env(tmp_path / "mac-like")
        cfg_b, home_b, api_b = _build_env(tmp_path / "thinkpad-like")
        transport_a = LoopbackHttpTransport(server.base_url, ssl_context=client_ctx)
        transport_b = LoopbackHttpTransport(server.base_url, ssl_context=client_ctx)
        nodes: list[NodeClient] = []
        for node_key, seed, transport, api in (
            (NODE_A, 1, transport_a, api_a),
            (NODE_B, 2, transport_b, api_b),
        ):
            node = NodeClient(
                identity=synthetic_identity(node_key=node_key, seed=bytes([seed]) * 32),
                transport=transport,
                clock=clock,
                allowlist=NodeAllowlist.from_lists(
                    boards=("alpha",), profiles=("alpha",), kinds=list(REQUEST_KINDS)
                ),
                request_handler=api.handle,
                hub_fingerprint=hub.hub_fingerprint,
            )
            node.enroll(hub.create_invite())
            node.hello()
            node.heartbeat()
            assert node.protocol_version == "1.1"
            nodes.append(node)
        hub.register_consumer(
            "consumer-1",
            CONSUMER_TOKEN,
            {
                "nodes": [NODE_A, NODE_B],
                "boards": ["alpha"],
                "profiles": ["alpha"],
                "max_detail": "on-demand",
                "kinds": list(ALL_KINDS),
            },
        )

        def pump() -> None:
            for n in nodes:
                n.poll(wait_s=0)

        query = HubQueryClient(hub, CONSUMER_TOKEN, pump=pump, timeout_s=2.0)
        mcp_server = server_mod.build_server(cfg_a, tmp_root=tmp_path / "scratch", hub_query=query)
        for node_key, home in ((NODE_A, home_a), (NODE_B, home_b)):
            is_error, boards, text = _run(mcp_server, "fleet_boards", {"node_key": node_key})
            assert is_error is False, boards
            assert boards["state"] == "ok", boards
            assert boards["value"]["boards"], boards
            is_error, tasks, _ = _run(
                mcp_server,
                "fleet_tasks",
                {"board": "alpha", "node_key": node_key},
            )
            assert is_error is False and tasks["state"] == "ok", tasks
            assert tasks["value"]["tasks"], tasks
            is_error, task, text = _run(
                mcp_server,
                "fleet_task_detail",
                {"board": "alpha", "task_id": "t1", "node_key": node_key},
            )
            assert is_error is False and task["state"] == "ok", task
            assert "body" not in json.dumps(task) or "password" not in json.dumps(task)
            assert SECRET not in text and str(home) not in text
            is_error, agents, _ = _run(mcp_server, "fleet_agents", {"node_key": node_key})
            assert is_error is False and agents["state"] in ("ok", "empty"), agents
            is_error, detail, text = _run(
                mcp_server,
                "fleet_session_relations",
                {"profile": "alpha", "session": "s1", "node_key": node_key},
            )
            assert is_error is False and detail["state"] == "ok", detail
            assert "messages" not in json.dumps(detail)
            assert SECRET not in text and str(home) not in text
            is_error, workers, _ = _run(
                mcp_server, "fleet_workers", {"board": "alpha", "node_key": node_key}
            )
            assert is_error is False and workers["state"] in ("ok", "empty"), workers
    finally:
        server.stop()
        hub.close()
