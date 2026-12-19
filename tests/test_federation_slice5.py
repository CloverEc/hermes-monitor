"""M5c slice 5: Hub serve entry, MCP bridge, hub_seq persistence, unit templates.

All certificates, keys, tokens and loopback sockets in this module are synthetic
throwaway fixtures under ``tmp_path``.  Nothing touches a real host, credential or
Hermes profile, and no service is installed or started.
"""

from __future__ import annotations

import datetime
import http.client
import ipaddress
import json
import plistlib
import ssl
import stat
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from hermes_fleetwatch.federation.bridge import HubHttpBridge, build_http_bridge
from hermes_fleetwatch.federation.clock import FakeClock
from hermes_fleetwatch.federation.config import ConfigError, FederationConfig
from hermes_fleetwatch.federation.consumer_auth import ConsumerAuth
from hermes_fleetwatch.federation.crypto import keypair_from_seed
from hermes_fleetwatch.federation.cursor import CursorKeyring, save_keyring_file
from hermes_fleetwatch.federation.errors import FederationError
from hermes_fleetwatch.federation.hub import HubCore
from hermes_fleetwatch.federation.loopback import LoopbackHttpTransport
from hermes_fleetwatch.federation.node import (
    NodeAllowlist,
    NodeClient,
    NodeIdentity,
    synthetic_identity,
)
from hermes_fleetwatch.federation.query import HubQueryClient
from hermes_fleetwatch.federation.schemas import REQUEST_KINDS
from hermes_fleetwatch.federation.serve import (
    HubServeServer,
    build_server_tls_context,
    create_hub_server,
    load_hub_keypair,
    validate_bind_host,
)
from hermes_fleetwatch.federation.templates import (
    render_launchd_plist,
    render_systemd_user_unit,
    service_command,
)
from hermes_fleetwatch.mcp_server import server as server_mod
from tests.test_federation_query import (
    CONSUMER_TOKEN,
    NODE_A,
    SECRET,
    T0,
    _build_env,
    _core_fields,
)
from tests.test_mcp_server import _run

CONSUMER_ID = "slice5-consumer"


def _write_key_file(path: Path, seed: bytes = bytes([5]) * 32) -> Path:
    path.write_text(json.dumps({"seed": seed.hex()}), encoding="utf-8")
    path.chmod(0o600)
    return path


def _write_consumer_auth(
    path: Path,
    *,
    hub_url: str = "https://127.0.0.1:9/v1",
    token: str = CONSUMER_TOKEN,
) -> Path:
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "hub_url": hub_url,
                "hub_fingerprint": "ab" * 32,
                "consumer_id": CONSUMER_ID,
                "token": token,
                "protocol_versions": ["1.0", "1.1"],
            }
        ),
        encoding="utf-8",
    )
    path.chmod(0o600)
    return path


def _write_keyring(path: Path) -> Path:
    save_keyring_file(CursorKeyring.generate(), path)
    return path


def _tls_files(tmp_path: Path) -> dict[str, Path]:
    """Throwaway CA + server + client cert/key PEM files under tmp_path/tls."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    now = datetime.datetime.now(datetime.timezone.utc)

    def key() -> Any:
        return rsa.generate_private_key(public_exponent=65537, key_size=2048)

    ca_key = key()
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "slice5-synthetic-ca")])
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(5001)
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=2))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(ca_key, hashes.SHA256())
    )

    def leaf(name: str, serial: int, usage: Any) -> tuple[Any, Any]:
        private = key()
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
        cert = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(ca_name)
            .public_key(private.public_key())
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
        return private, cert

    def pem_key(private: Any) -> bytes:
        return private.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )

    server_key, server_cert = leaf("slice5-hub", 5002, ExtendedKeyUsageOID.SERVER_AUTH)
    client_key, client_cert = leaf("slice5-client", 5003, ExtendedKeyUsageOID.CLIENT_AUTH)
    out = tmp_path / "tls"
    out.mkdir()
    files = {
        "ca": out / "ca.pem",
        "server_cert": out / "server.pem",
        "server_key": out / "server.key",
        "client_cert": out / "client.pem",
        "client_key": out / "client.key",
    }
    files["ca"].write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
    files["server_cert"].write_bytes(server_cert.public_bytes(serialization.Encoding.PEM))
    files["server_key"].write_bytes(pem_key(server_key))
    files["client_cert"].write_bytes(client_cert.public_bytes(serialization.Encoding.PEM))
    files["client_key"].write_bytes(pem_key(client_key))
    return files


def _serve_config(
    tmp_path: Path,
    tls: dict[str, Path],
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    consumers: dict[str, Any] | None = None,
    auth: Path | None = None,
) -> Path:
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    key_file = _write_key_file(tmp_path / "hub-key.json")
    keyring = _write_keyring(tmp_path / "cursor-keyring.json")
    consumer_auth = auth or _write_consumer_auth(tmp_path / "consumer-auth.json")
    scopes = (
        consumers
        if consumers is not None
        else {
            CONSUMER_ID: {
                "nodes": [NODE_A],
                "boards": ["alpha"],
                "profiles": ["alpha"],
                "max_detail": "on-demand",
                "kinds": list(REQUEST_KINDS),
            }
        }
    )
    raw = {
        "federation": {
            "enabled": True,
            "hub": {
                "id": "hub-synth-slice5",
                "listen_host": host,
                "listen_port": port,
                "state_dir": str(state),
                "cursor_keyring_file": str(keyring),
                "key_file": str(key_file),
                "tls_cert_file": str(tls["server_cert"]),
                "tls_key_file": str(tls["server_key"]),
                "tls_client_ca_file": str(tls["ca"]),
                "consumers": scopes,
            },
            "consumer": {"auth_file": str(consumer_auth)},
        }
    }
    path = tmp_path / "federation.json"
    path.write_text(json.dumps(raw), encoding="utf-8")
    return path


OTHER_CONSUMER_TOKEN = "synthetic-other-consumer-token-not-real"


def _start_serve(
    tmp_path: Path, consumers: dict[str, Any] | None = None
) -> tuple[dict[str, Path], HubCore, HubServeServer]:
    tls = _tls_files(tmp_path)
    config_path = _serve_config(tmp_path, tls, consumers=consumers)
    cfg = FederationConfig.from_mapping(json.loads(config_path.read_text(encoding="utf-8")))
    hub, server = create_hub_server(cfg, clock=FakeClock(T0), query_timeout_s=0.5)
    server.start()
    return tls, hub, server


def _post_consumer_query(
    server: HubServeServer,
    tls: dict[str, Path],
    payload: Any,
    *,
    token: str = CONSUMER_TOKEN,
) -> tuple[int, dict[str, Any]]:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(str(tls["ca"]))
    context.load_cert_chain(str(tls["client_cert"]), str(tls["client_key"]))
    context.check_hostname = True
    context.verify_mode = ssl.CERT_REQUIRED
    conn = http.client.HTTPSConnection("127.0.0.1", server.port, timeout=5, context=context)
    try:
        conn.request(
            "POST",
            "/v1/consumer/query",
            body=json.dumps(payload),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {token}",
            },
        )
        response = conn.getresponse()
        raw = response.read()
        return response.status, json.loads(raw.decode("utf-8"))
    finally:
        conn.close()


@pytest.mark.federation
def test_consumer_query_denied_v10_kind_is_not_found(tmp_path: Path) -> None:
    kinds = sorted(set(REQUEST_KINDS) - {"task_detail"})
    consumers = {
        CONSUMER_ID: {
            "nodes": [NODE_A],
            "boards": ["alpha"],
            "profiles": ["alpha"],
            "max_detail": "on-demand",
            "kinds": kinds,
        }
    }
    tls, hub, server = _start_serve(tmp_path, consumers)
    try:
        hub.register_consumer(
            "slice5-lookup-consumer",
            OTHER_CONSUMER_TOKEN,
            {
                "nodes": [NODE_A],
                "boards": ["alpha"],
                "profiles": ["alpha"],
                "max_detail": "on-demand",
                "kinds": list(REQUEST_KINDS),
            },
        )
        payload = {
            "tool": "fleet_task_detail",
            "node_key": NODE_A,
            "args": {"board": "alpha", "task_id": "t1"},
        }
        status, denied = _post_consumer_query(server, tls, payload)
        assert status == 200
        assert denied["state"] == "unknown" and denied["code"] == "E_NOT_FOUND"
        assert denied["reason"] == "not found" and denied["value"] is None
        assert "E_ALLOWLIST_DENIED" not in json.dumps(denied)

        # No-oracle: a denied v1.0 kind is indistinguishable from a missing board.
        missing_payload = {
            "tool": "fleet_task_detail",
            "node_key": NODE_A,
            "args": {"board": "beta", "task_id": "t1"},
        }
        status2, missing = _post_consumer_query(
            server, tls, missing_payload, token=OTHER_CONSUMER_TOKEN
        )
        assert status2 == 200
        assert _core_fields(denied) == _core_fields(missing)
    finally:
        server.stop()
        hub.close()


@pytest.mark.federation
def test_consumer_query_canonicalizes_v10_builder_allowlist_denied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tls = _tls_files(tmp_path)
    config_path = _serve_config(tmp_path, tls)
    cfg = FederationConfig.from_mapping(json.loads(config_path.read_text(encoding="utf-8")))
    hub, server = create_hub_server(cfg, clock=FakeClock(T0), query_timeout_s=0.5)

    def deny(*_args: Any, **_kwargs: Any) -> Any:
        raise FederationError("E_ALLOWLIST_DENIED", "consumer scope does not permit task_detail")

    monkeypatch.setattr(HubQueryClient, "_build_query", deny)
    server.start()
    try:
        payload = {
            "tool": "fleet_task_detail",
            "node_key": NODE_A,
            "args": {"board": "alpha", "task_id": "t1"},
        }
        status, denied = _post_consumer_query(server, tls, payload)
        assert status == 200
        assert _core_fields(denied) == (
            "unknown",
            "E_NOT_FOUND",
            "not found",
            None,
            f"hub/{NODE_A}",
        )
        assert "E_ALLOWLIST_DENIED" not in json.dumps(denied)
        assert "scope does not permit" not in json.dumps(denied)
    finally:
        server.stop()
        hub.close()


@pytest.mark.federation
def test_consumer_query_rejects_empty_node_key_at_serve(tmp_path: Path) -> None:
    tls, hub, server = _start_serve(tmp_path)
    try:
        payload = {
            "tool": "fleet_task_detail",
            "node_key": "",
            "args": {"board": "alpha", "task_id": "t1"},
        }
        status, body = _post_consumer_query(server, tls, payload)
        assert status == 400
        assert body["error"] == "E_SCHEMA_MISMATCH"
        assert body["reason"] == "tool and node_key must be non-empty strings"
        assert CONSUMER_TOKEN not in json.dumps(body)
    finally:
        server.stop()
        hub.close()


@pytest.mark.federation
def test_serve_config_requires_explicit_paths_and_valid_consumers(tmp_path: Path) -> None:
    tls = _tls_files(tmp_path)
    cfg_path = _serve_config(tmp_path, tls)
    cfg = FederationConfig.from_mapping(json.loads(cfg_path.read_text(encoding="utf-8")))
    assert cfg.listen_host == "127.0.0.1"
    assert cfg.hub_key_file == str(tmp_path / "hub-key.json")
    assert cfg.hub_tls_client_ca_file == str(tls["ca"])
    assert cfg.hub_consumers[CONSUMER_ID]["boards"] == ["alpha"]

    for bad_hub in (
        {"key_file": "relative/key.json"},
        {"tls_cert_file": "~/cert.pem"},
        {"tls_key_file": "/tmp/../key.pem"},
        {"tls_client_ca_file": "/tmp/../ca.pem"},
    ):
        with pytest.raises(ConfigError):
            FederationConfig.from_mapping({"federation": {"enabled": True, "hub": bad_hub}})
    with pytest.raises(ConfigError):
        FederationConfig.from_mapping(
            {
                "federation": {
                    "enabled": True,
                    "hub": {"consumers": {CONSUMER_ID: {"unknown_scope": True}}},
                }
            }
        )
    with pytest.raises(ConfigError):
        FederationConfig.from_mapping(
            {"federation": {"enabled": True, "hub": {"consumers": ["not", "a", "map"]}}}
        )


@pytest.mark.federation
def test_load_hub_keypair_is_strict_and_generic(tmp_path: Path) -> None:
    path = _write_key_file(tmp_path / "hub-key.json")
    kp = load_hub_keypair(str(path))
    assert kp.fingerprint() == keypair_from_seed(bytes([5]) * 32).fingerprint()
    path.chmod(0o644)
    with pytest.raises(ConfigError) as excinfo:
        load_hub_keypair(str(path))
    assert "0600" in str(excinfo.value)
    assert bytes([5]).hex() * 32 not in str(excinfo.value)
    with pytest.raises(ConfigError):
        load_hub_keypair("relative/key.json")


@pytest.mark.federation
def test_serve_refuses_non_loopback_unless_explicit_and_requires_mtls(tmp_path: Path) -> None:
    assert validate_bind_host("127.0.0.1") == "127.0.0.1"
    assert validate_bind_host("localhost") == "127.0.0.1"
    with pytest.raises(ConfigError) as excinfo:
        validate_bind_host("0.0.0.0")
    assert "allow-non-loopback" in str(excinfo.value)
    assert validate_bind_host("0.0.0.0", allow_non_loopback=True) == "0.0.0.0"
    with pytest.raises(ConfigError):
        validate_bind_host("0.0.0.0.example")

    tls = _tls_files(tmp_path)
    ctx = build_server_tls_context(str(tls["server_cert"]), str(tls["server_key"]), str(tls["ca"]))
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    with pytest.raises(ConfigError):
        build_server_tls_context("relative.pem", str(tls["server_key"]), str(tls["ca"]))

    hub = HubCore(
        hub_keypair=keypair_from_seed(bytes([5]) * 32),
        store_path=":memory:",
        hub_id="hub-synth-serve-refusal",
    )
    try:
        with pytest.raises(ConfigError):
            HubServeServer(hub, host="0.0.0.0", ssl_context=ctx)
        with pytest.raises(ConfigError):
            HubServeServer(
                hub, host="127.0.0.1", ssl_context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            )
        server = HubServeServer(hub, host="0.0.0.0", ssl_context=ctx, allow_non_loopback=True)
        assert server.host == "0.0.0.0"
        assert server.started is False
    finally:
        hub.close()


@pytest.mark.federation
def test_serve_cli_refuses_non_loopback_config_without_flag(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from hermes_fleetwatch import __main__ as entry

    tls = _tls_files(tmp_path)
    config = _serve_config(tmp_path, tls, host="0.0.0.0")
    rc = entry.main(["federation", "serve", "--config", str(config), "--json"])
    out = capsys.readouterr()
    assert rc == 4
    assert "allow-non-loopback" in out.err
    assert "token" not in out.err.lower()

    rc = entry.main(["federation", "serve"])
    out = capsys.readouterr()
    assert rc == 4
    assert "--config" in out.err


@pytest.mark.federation
def test_hub_serve_mcp_bridge_e2e_and_fail_closed_on_hub_down(tmp_path: Path) -> None:
    tls = _tls_files(tmp_path)
    config_path = _serve_config(tmp_path, tls)
    cfg_fed = FederationConfig.from_mapping(json.loads(config_path.read_text(encoding="utf-8")))
    clock = FakeClock(T0)
    hub, server = create_hub_server(cfg_fed, clock=clock, query_timeout_s=0.5)
    server.start()
    stop_poll = threading.Event()
    poll_errors: list[Exception] = []
    try:
        cfg_node, home, api = _build_env(tmp_path / "node")
        client_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        client_ctx.load_verify_locations(str(tls["ca"]))
        client_ctx.load_cert_chain(str(tls["client_cert"]), str(tls["client_key"]))
        client_ctx.check_hostname = True
        client_ctx.verify_mode = ssl.CERT_REQUIRED
        transport = LoopbackHttpTransport(server.base_url, ssl_context=client_ctx, timeout=5.0)
        node = NodeClient(
            identity=synthetic_identity(node_key=NODE_A, seed=bytes([1]) * 32),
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

        def poll_loop() -> None:
            while not stop_poll.is_set():
                try:
                    node.poll(wait_s=0)
                except Exception as exc:  # pragma: no cover - surfaced below
                    poll_errors.append(exc)
                    return
                time.sleep(0.01)

        poller = threading.Thread(target=poll_loop, daemon=True)
        poller.start()

        auth = ConsumerAuth(
            hub_url=server.base_url + "/v1",
            hub_fingerprint=hub.hub_fingerprint,
            consumer_id=CONSUMER_ID,
            protocol_versions=("1.0", "1.1"),
            token=CONSUMER_TOKEN,
        )
        bridge = build_http_bridge(
            auth,
            ca_file=str(tls["ca"]),
            cert_file=str(tls["client_cert"]),
            key_file=str(tls["client_key"]),
            timeout_s=2.0,
        )
        assert bridge.tls_ready is True
        mcp = server_mod.build_server(cfg_node, tmp_root=tmp_path / "scratch", hub_query=bridge)
        is_error, tasks, text = _run(
            mcp, "fleet_tasks", {"board": "alpha", "node_key": NODE_A, "limit": 1}
        )
        assert is_error is False and tasks["state"] == "ok", json.dumps(tasks)
        assert tasks["via"] == "hub" and tasks["node_key"] == NODE_A
        assert tasks["value"]["tasks"]
        assert SECRET not in text and str(home) not in text
        boards = _run(mcp, "fleet_boards", {"node_key": NODE_A})[1]
        assert boards["state"] == "ok", boards
        assert boards["value"]["boards"]

        # Missing/invalid bearer is refused with 401 and never leaks the token.
        conn = http.client.HTTPSConnection("127.0.0.1", server.port, timeout=5, context=client_ctx)
        try:
            conn.request(
                "POST",
                "/v1/consumer/query",
                body=json.dumps({"tool": "fleet_boards", "node_key": NODE_A, "args": {}}),
                headers={"Content-Type": "application/json", "Authorization": "Bearer wrong"},
            )
            resp = conn.getresponse()
            raw = resp.read()
            assert resp.status == 401
            assert b"E_AUTH_DENIED" in raw
            assert CONSUMER_TOKEN.encode() not in raw
        finally:
            conn.close()

        # A client without a client certificate cannot complete mutual TLS.
        no_cert = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        no_cert.load_verify_locations(str(tls["ca"]))
        bad_conn = http.client.HTTPSConnection("127.0.0.1", server.port, timeout=5, context=no_cert)
        with pytest.raises((ssl.SSLError, OSError, http.client.HTTPException)):
            bad_conn.request("GET", "/v1/poll?wait_s=0")
            bad_conn.getresponse()
        bad_conn.close()

        # Hub down: bridge fails closed as unreachable, never empty, never local.
        stop_poll.set()
        poller.join(timeout=2.0)
        server.stop()
        down = bridge.query("fleet_tasks", NODE_A, {"board": "alpha"})
        assert down["state"] == "unreachable", down
        assert down["value"] is None and down["state"] != "empty"
        down_tool = _run(mcp, "fleet_tasks", {"board": "alpha", "node_key": NODE_A})[1]
        assert down_tool["state"] == "unreachable", down_tool
        assert down_tool["value"] is None
        assert not poll_errors, poll_errors
    finally:
        stop_poll.set()
        server.stop()
        hub.close()


@pytest.mark.federation
def test_bridge_incomplete_tls_and_fingerprint_mismatch_fail_closed(tmp_path: Path) -> None:
    auth = ConsumerAuth(
        hub_url="https://127.0.0.1:9/v1",
        hub_fingerprint="ab" * 32,
        consumer_id=CONSUMER_ID,
        protocol_versions=("1.0", "1.1"),
        token=CONSUMER_TOKEN,
    )
    bridge = build_http_bridge(auth)
    assert bridge.tls_ready is False
    env = bridge.query("fleet_boards", NODE_A, {})
    assert env["state"] == "unknown" and env["code"] == "E_AUTH_CONFIG_INVALID"
    assert env["value"] is None and CONSUMER_TOKEN not in json.dumps(env)

    tls = _tls_files(tmp_path)
    wrong = HubHttpBridge(
        hub_url=auth.hub_url,
        hub_fingerprint=auth.hub_fingerprint,
        token=auth.token,
        consumer_id=auth.consumer_id,
        ssl_context=build_server_tls_context(
            str(tls["server_cert"]), str(tls["server_key"]), str(tls["ca"])
        ),
        timeout_s=0.2,
    )
    # Port 9 is closed locally: transport failure is unreachable, never empty.
    env2 = wrong.query("fleet_boards", NODE_A, {})
    assert env2["state"] == "unreachable" and env2["code"] == "E_TRANSPORT_UNAVAILABLE"
    assert env2["value"] is None


@pytest.mark.federation
def test_hub_seq_persists_and_hub_identity_restores(tmp_path: Path) -> None:
    store_path = tmp_path / "hub.sqlite3"
    keypair = keypair_from_seed(bytes([7]) * 32)
    clock = FakeClock(T0)
    hub = HubCore(hub_keypair=keypair, store_path=store_path, clock=clock)
    try:
        assert hub.hub_id
        hub_id = hub.hub_id
        identity_path = tmp_path / "node-identity.json"
        identity = synthetic_identity(node_key=NODE_A, seed=bytes([1]) * 32)
        node = NodeClient(
            identity=identity,
            transport=__import__(
                "hermes_fleetwatch.federation.transport", fromlist=["InProcessTransport"]
            ).InProcessTransport(hub),
            clock=clock,
            hub_fingerprint=hub.hub_fingerprint,
            identity_path=identity_path,
        )
        node.enroll(hub.create_invite())
        node.hello()
        node.heartbeat()
        seq_before = node.last_hub_seq
        assert seq_before > 0
        last_issued, reserved_to = hub.store.counter_get(hub_id, NODE_A)
        assert reserved_to >= last_issued >= seq_before
    finally:
        hub.close()

    # Restart with no hub_id restores the persisted identity and keeps seq monotonic.
    restored = HubCore(hub_keypair=keypair, store_path=store_path, clock=clock)
    try:
        assert restored.hub_id == hub_id
        saved = NodeIdentity.load(identity_path)
        restarted = NodeClient(
            identity=saved,
            transport=__import__(
                "hermes_fleetwatch.federation.transport", fromlist=["InProcessTransport"]
            ).InProcessTransport(restored),
            clock=clock,
            hub_fingerprint=restored.hub_fingerprint,
            identity_path=identity_path,
        )
        assert restarted.last_hub_seq == seq_before
        ack = restarted.hello()
        assert ack["type"] == "hello_ack"
        assert restarted.last_hub_seq > seq_before
        last2, reserved2 = restored.store.counter_get(hub_id, NODE_A)
        assert reserved2 >= last2 >= restarted.last_hub_seq
    finally:
        restored.close()

    # A mismatched explicit hub_id or different keypair cannot silently reset counters.
    with pytest.raises(ConfigError):
        HubCore(hub_keypair=keypair, store_path=store_path, hub_id="other-hub")
    other_key = keypair_from_seed(bytes([8]) * 32)
    with pytest.raises(ConfigError):
        HubCore(hub_keypair=other_key, store_path=store_path)


@pytest.mark.federation
def test_service_unit_templates_are_text_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from hermes_fleetwatch import __main__ as entry

    cfg_path = tmp_path / "federation.json"
    cfg_path.write_text(json.dumps({"federation": {"enabled": True}}), encoding="utf-8")
    before = sorted(p.name for p in tmp_path.iterdir())

    rc = entry.main(
        [
            "federation",
            "template",
            "--config",
            str(cfg_path),
            "--format",
            "launchd",
            "--stdout",
            "/var/tmp/fleetwatch-hub.out.log",
        ]
    )
    out = capsys.readouterr()
    assert rc == 0, out.err
    plist = plistlib.loads(out.out.encode("utf-8"))
    assert plist["Label"] == "com.fleetwatch.federation.hub"
    assert plist["ProgramArguments"] == [
        "hermes-fleetwatch",
        "federation",
        "serve",
        "--config",
        str(cfg_path),
    ]
    assert plist["RunAtLoad"] is True and plist["KeepAlive"] is True
    assert plist["StandardOutPath"] == "/var/tmp/fleetwatch-hub.out.log"
    assert sorted(p.name for p in tmp_path.iterdir()) == before

    rc = entry.main(
        [
            "federation",
            "service-template",
            "--config",
            str(cfg_path),
            "--format",
            "systemd",
            "--json",
        ]
    )
    out = capsys.readouterr()
    assert rc == 0, out.err
    document = json.loads(out.out)
    assert document["installed"] is False and document["format"] == "systemd"
    unit = document["unit"]
    assert "[Unit]" in unit and "[Service]" in unit and "WantedBy=default.target" in unit
    assert f"ExecStart=hermes-fleetwatch federation serve --config {cfg_path}" in unit
    assert sorted(p.name for p in tmp_path.iterdir()) == before

    with pytest.raises(ConfigError):
        render_launchd_plist(service_command(str(cfg_path)), label="bad\nlabel")
    with pytest.raises(ConfigError):
        render_systemd_user_unit(["hermes-fleetwatch", "bad\narg"])
    assert render_systemd_user_unit(["prog", "arg with space"]).count("ExecStart=") == 1
    assert '"arg with space"' in render_systemd_user_unit(["prog", "arg with space"])

    rc = entry.main(["federation", "template", "--config", "relative.json", "--format", "systemd"])
    out = capsys.readouterr()
    assert rc == 4
    assert "absolute" in out.err


@pytest.mark.federation
def test_mcp_consumer_config_enables_bridge_fail_closed_without_tls(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    tls = _tls_files(tmp_path)
    auth = _write_consumer_auth(tmp_path / "consumer-auth.json")

    rc = server_mod.main(
        [
            "--homes",
            str(home),
            "--consumer-config",
            str(auth),
            "--consumer-tls-ca",
            str(tls["ca"]),
            "--consumer-tls-cert",
            str(tls["client_cert"]),
            "--consumer-tls-key",
            str(tls["client_key"]),
            "--check",
        ]
    )
    out = capsys.readouterr()
    assert rc == 0, out.err
    summary = json.loads(out.out)
    assert summary["consumer"]["configured"] is True
    assert summary["hub_bridge"]["configured"] is True
    assert summary["hub_bridge"]["tls_ready"] is True
    assert len(summary["tools"]) == 18
    assert CONSUMER_TOKEN not in out.out and CONSUMER_TOKEN not in out.err

    rc = server_mod.main(["--homes", str(home), "--consumer-config", str(auth), "--check"])
    out = capsys.readouterr()
    assert rc == 0, out.err
    summary = json.loads(out.out)
    assert summary["hub_bridge"]["configured"] is True
    assert summary["hub_bridge"]["tls_ready"] is False
    assert "refusal" in summary["hub_bridge"]
    assert CONSUMER_TOKEN not in out.out and CONSUMER_TOKEN not in out.err
    assert stat.S_IMODE(auth.stat().st_mode) == 0o600


@pytest.mark.federation
def test_serve_config_repr_and_errors_never_expose_secrets(tmp_path: Path) -> None:
    tls = _tls_files(tmp_path)
    cfg = FederationConfig.from_mapping(
        json.loads(_serve_config(tmp_path, tls).read_text(encoding="utf-8"))
    )
    assert CONSUMER_TOKEN not in repr(cfg)
    assert "seed" not in repr(cfg)
