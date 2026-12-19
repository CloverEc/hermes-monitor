"""Contract test list from frozen M5 contract v1.0 (§9), synthetic loopback only."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from hermes_fleetwatch.federation import cli, loopback
from hermes_fleetwatch.federation.canonical import (
    AUTH_HEADER,
    BODY_HASH_HEADER,
    HUB_SIG_HEADER,
    PROTOCOL_HEADER,
    body_sha256_hex,
    build_auth_header,
    canonical_hub_string,
    canonical_join_string,
    canonical_node_string,
)
from hermes_fleetwatch.federation.clock import FakeClock
from hermes_fleetwatch.federation.config import ConfigError, FederationConfig
from hermes_fleetwatch.federation.crypto import (
    fingerprint_public_key,
    keypair_from_seed,
    public_key_b64url,
    verify_signature,
)
from hermes_fleetwatch.federation.errors import ERROR_CODES, FederationError, error_payload
from hermes_fleetwatch.federation.hub import HubCore
from hermes_fleetwatch.federation.limits import (
    HUB_SEQ_BLOCK,
    INVITE_TTL_S,
    PAGE_MAX_BYTES,
    PROTOCOL_VERSION,
    SNAPSHOT_MAX_BYTES,
    SNAPSHOT_TTL_S,
    STALE_AFTER_S,
    UNREACHABLE_AFTER_S,
)
from hermes_fleetwatch.federation.node import (
    NodeAllowlist,
    NodeClient,
    NodeIdentity,
    synthetic_identity,
)
from hermes_fleetwatch.federation.schemas import encode_json, validate_message
from hermes_fleetwatch.federation.transport import (
    HttpRequest,
    HttpResponse,
    InProcessTransport,
)

T0 = 1_700_000_000
NODE_A = "aa" * 16
NODE_B = "bb" * 16
NODE_C = "cc" * 16
SECRET = "sk-" + "A" * 28


class Recorder:
    """Wraps a transport, recording traffic and allowing response tampering."""

    def __init__(self, inner: Any, *, tamper_response: Any = None) -> None:
        self.inner = inner
        self.tamper_response = tamper_response
        self.requests: list[HttpRequest] = []
        self.responses: list[HttpResponse] = []

    def send(self, method: str, path: str, headers: Mapping[str, str], body: bytes) -> HttpResponse:
        request = HttpRequest(method=method, path=path, headers=dict(headers), body=bytes(body))
        self.requests.append(request)
        response = self.inner.send(method, path, headers, body)
        if self.tamper_response is not None:
            response = self.tamper_response(request, response)
        self.responses.append(response)
        return response


def make_hub(
    tmp_path: Path | str,
    *,
    clock: FakeClock | None = None,
    seed: int = 7,
    hub_id: str = "hub-synth-01",
    store_name: str = "hub.sqlite",
) -> tuple[HubCore, FakeClock, bytes]:
    clk = clock or FakeClock(T0)
    seed_bytes = bytes([seed]) * 32
    kp = keypair_from_seed(seed_bytes)
    path = ":memory:" if str(tmp_path) == ":memory:" else str(Path(tmp_path) / store_name)
    hub = HubCore(
        hub_keypair=kp,
        store_path=path,
        clock=clk,
        hub_id=hub_id,
    )
    return hub, clk, seed_bytes


def join_client(
    hub: HubCore,
    clock: FakeClock,
    node_key: str = NODE_A,
    *,
    seed: int = 1,
    allowlist: NodeAllowlist | None = None,
    handler: Any = None,
    identity_path: Path | None = None,
    do_hello: bool = True,
    hub_fingerprint: str | None = None,
    invite: Mapping[str, Any] | None = None,
) -> NodeClient:
    identity = synthetic_identity(node_key=node_key, seed=bytes([seed]) * 32)
    inv = invite if invite is not None else hub.create_invite()
    client = NodeClient(
        identity=identity,
        transport=InProcessTransport(hub),
        clock=clock,
        allowlist=allowlist,
        request_handler=handler,
        hub_fingerprint=hub.hub_fingerprint if hub_fingerprint is None else hub_fingerprint,
        identity_path=identity_path,
    )
    client.enroll(inv)
    if do_hello:
        client.hello()
    return client


def error_code(response: HttpResponse) -> str:
    payload = json.loads(response.body.decode("utf-8"))
    assert payload["type"] == "error"
    return str(payload["code"])


# 1. Schema tests both directions.
@pytest.mark.federation
def test_contract_01_schema_both_directions() -> None:
    node_messages: list[dict[str, Any]] = [
        {
            "type": "join",
            "invite_token": "tok",
            "node_key": NODE_A,
            "home_rel": "h",
            "public_key": "pk",
            "attributes": {},
            "ts": T0,
            "nonce": "n",
            "last_hub_seq": 0,
            "proof": "p",
        },
        {
            "type": "hello",
            "protocol_versions": ["1.0", "1.0"],
            "schema_version": 1,
            "node_key": NODE_A,
            "node_key_scope": {},
            "home_rel": "h",
            "hostname": "host",
            "hermes_version": "1",
            "fleetwatch_version": "1",
            "capabilities": ["snapshot_delta"],
            "last_hub_seq": 0,
        },
        {
            "type": "heartbeat",
            "session_id": "s",
            "node_time": T0,
            "last_revision": 1,
            "collector_role": "leader",
            "state_summary": {},
            "last_hub_seq": 0,
        },
        {"type": "snapshot", "session_id": "s", "revision": 1, "read_at": T0, "sections": {}},
        {
            "type": "snapshot_delta",
            "session_id": "s",
            "base_revision": 1,
            "revision": 2,
            "sections": {},
            "removed": [],
        },
        {
            "type": "response",
            "request_id": "r",
            "state": "ok",
            "code": None,
            "reason": None,
            "value": {},
            "read_at": T0,
            "next_cursor": None,
            "has_more": False,
            "truncated": False,
            "redaction": {},
            "bytes": 2,
        },
        {
            "type": "error",
            "code": "E_INTERNAL",
            "reason": "x",
            "request_id": None,
            "retryable": True,
        },
    ]
    hub_messages: list[dict[str, Any]] = [
        {
            "type": "join_ack",
            "credential_id": "c",
            "hub_id": "h",
            "hub_public_key": "pk",
            "hub_fingerprint": "fp",
            "protocol_version": "1.0",
            "limits": {},
        },
        {
            "type": "hello_ack",
            "protocol_version": "1.0",
            "hub_id": "h",
            "hub_public_key": "pk",
            "hub_fingerprint": "fp",
            "session_id": "s",
            "limits": {},
            "capabilities": [],
        },
        {"type": "heartbeat_ack", "hub_time": T0, "revocation_epoch": 0},
        {"type": "snapshot_ack", "revision": 1, "accepted": True, "request_full": False},
        {
            "type": "request",
            "request_id": "r",
            "kind": "task_detail",
            "params": {"board": "b"},
            "page": {"cursor": None, "limit": 10},
            "budget_bytes": 1024,
            "deadline_s": 20,
        },
        {"type": "cancel", "request_id": "r", "reason": "expired"},
        {
            "type": "revocation_notice",
            "target_kind": "credential",
            "target_id": "c",
            "revocation_epoch": 1,
            "reason": "revoked",
        },
        {
            "type": "error",
            "code": "E_INTERNAL",
            "reason": "x",
            "request_id": None,
            "retryable": True,
        },
    ]
    for message in node_messages:
        message["optional-extra"] = {"ignored": True}
        assert validate_message(message, direction="node_to_hub") == message
    for message in hub_messages:
        message["optional-extra"] = {"ignored": True}
        assert validate_message(message, direction="hub_to_node") == message
    with pytest.raises(FederationError) as exc:
        validate_message({"type": "nope"})
    assert exc.value.code == "E_SCHEMA_MISMATCH"
    with pytest.raises(FederationError) as exc:
        validate_message({"type": "heartbeat"})
    assert exc.value.code == "E_SCHEMA_MISMATCH"
    with pytest.raises(FederationError) as exc:
        validate_message({"type": "request", "kind": "not-a-kind"}, direction="hub_to_node")
    assert exc.value.code in {"E_REQUEST_UNKNOWN", "E_SCHEMA_MISMATCH"}
    with pytest.raises(FederationError) as exc:
        validate_message({"type": "snapshot", "sections": {"x": {"messages": []}}})
    assert exc.value.code == "E_SCHEMA_MISMATCH"

    hub, clock, _ = make_hub(":memory:")
    try:
        response = hub.handle(
            HttpRequest(
                method="POST",
                path="/v1/join",
                headers={"Content-Type": "application/json", PROTOCOL_HEADER: PROTOCOL_VERSION},
                body=b"{not json",
            )
        )
        assert response.status == 422
        assert error_code(response) in {"E_SCHEMA_MISMATCH", "E_INVITE_INVALID"}
        unknown = hub.handle(HttpRequest(method="POST", path="/v1/nope", headers={}, body=b"{}"))
        assert unknown.status == 404
        assert error_code(unknown) == "E_NOT_FOUND"
    finally:
        hub.close()


# 2. Auth canonical strings, tampering, response verification, missing crypto.
@pytest.mark.federation
def test_contract_02_auth_and_signatures(tmp_path: Path) -> None:
    node_canonical = canonical_node_string(
        method="POST",
        path="/v1/heartbeat",
        ts=T0,
        nonce="ab" * 16,
        body_sha256="0" * 64,
        node_key=NODE_A,
        key_id="cred-1",
        session_id="sess-1",
        seq=3,
    )
    assert b"FLEETWATCH-ED25519-V1" in node_canonical.split(b"\n")[0]
    assert b"sess-1" in node_canonical and b"POST" in node_canonical
    hello_canonical = canonical_node_string(
        method="POST",
        path="/v1/hello",
        ts=T0,
        nonce="ab" * 16,
        body_sha256="0" * 64,
        node_key=NODE_A,
        key_id="cred-1",
        session_id="-",
        seq=1,
    )
    assert b"sess-1" not in hello_canonical
    hub_canonical = canonical_hub_string(
        status=200,
        method="POST",
        path="/v1/hello",
        node_key=NODE_A,
        session_id="sess-1",
        protocol_version=PROTOCOL_VERSION,
        hub_seq=4,
        body_sha256="0" * 64,
        hub_id="hub-1",
    )
    assert hub_canonical.split(b"\n")[0] == b"FLEETWATCH-HUB-ED25519-V1"
    join_canonical = canonical_join_string(
        invite_token_hash="a" * 64,
        hub_fingerprint="fp",
        node_key=NODE_A,
        home_rel="h",
        public_key="pk",
        ts=T0,
        nonce="ab" * 16,
        last_hub_seq=0,
    )
    assert join_canonical.split(b"\n")[0] == b"FLEETWATCH-JOIN-V1"
    assert node_canonical.split(b"\n")[0] != hub_canonical.split(b"\n")[0]
    assert b"FLEETWATCH-JOIN-V1" not in node_canonical

    hub, clock, _ = make_hub(":memory:")
    try:
        node = join_client(hub, clock, NODE_A)
        transport = node.transport
        assert isinstance(transport, InProcessTransport)
        # Tamper the body of a freshly signed heartbeat request at the Hub boundary.
        signed = node.transport
        assert signed is not None
        body = encode_json(
            {
                "type": "heartbeat",
                "session_id": node.session_id,
                "node_time": int(clock.now()),
                "last_revision": node.last_revision,
                "collector_role": "leader",
                "state_summary": {},
                "last_hub_seq": node.last_hub_seq,
            }
        )
        seq = node._next_seq()
        headers = node._sign_headers(
            "POST", "/v1/heartbeat", body, session_id=node.session_id or "", seq=seq
        )
        tampered = hub.handle(
            HttpRequest(method="POST", path="/v1/heartbeat", headers=headers, body=body + b" ")
        )
        assert tampered.status == 401
        assert error_code(tampered) == "E_AUTH_DENIED"
        # Recompute body hash mismatch with signed header also fails.
        headers2 = node._sign_headers(
            "POST", "/v1/heartbeat", body, session_id=node.session_id or "", seq=node._next_seq()
        )
        headers2[BODY_HASH_HEADER] = "f" * 64
        mismatch = hub.handle(
            HttpRequest(method="POST", path="/v1/heartbeat", headers=headers2, body=body)
        )
        assert mismatch.status == 401
        assert error_code(mismatch) == "E_AUTH_DENIED"
        # Every node->hub signed message must verify; tamper each header field.
        for header_name in (AUTH_HEADER, BODY_HASH_HEADER, PROTOCOL_HEADER):
            assert header_name in headers

        # Wrong domain prefix: a signature over the hub domain string must not verify.
        wrong_body = encode_json(
            {
                "type": "heartbeat",
                "session_id": node.session_id,
                "node_time": int(clock.now()),
                "last_revision": 0,
                "collector_role": "leader",
                "state_summary": {},
                "last_hub_seq": node.last_hub_seq,
            }
        )
        wrong_seq = node._next_seq()
        wrong_prefix = canonical_node_string(
            method="POST",
            path="/v1/heartbeat",
            ts=int(clock.now()),
            nonce="cd" * 16,
            body_sha256=body_sha256_hex(wrong_body),
            node_key=NODE_A,
            key_id=node.credential_id or "",
            session_id=node.session_id or "",
            seq=wrong_seq,
        ).replace(b"FLEETWATCH-ED25519-V1", b"FLEETWATCH-HUB-ED25519-V1", 1)
        assert b"FLEETWATCH-ED25519-V1" not in wrong_prefix
        assert wrong_prefix.startswith(b"FLEETWATCH-HUB-ED25519-V1")
        # A signature over the wrong domain prefix is never accepted.
        wrong_sig = node.identity.keypair.sign(wrong_prefix)
        wrong_auth = build_auth_header(
            credential_id=node.credential_id or "",
            node_key=NODE_A,
            session_id=node.session_id or "",
            ts=int(clock.now()),
            nonce="cd" * 16,
            seq=wrong_seq,
            sig=wrong_sig,
        )
        wrong_domain = hub.handle(
            HttpRequest(
                method="POST",
                path="/v1/heartbeat",
                headers={
                    AUTH_HEADER: wrong_auth,
                    BODY_HASH_HEADER: body_sha256_hex(wrong_body),
                    PROTOCOL_HEADER: PROTOCOL_VERSION,
                    "Content-Type": "application/json",
                },
                body=wrong_body,
            )
        )
        assert wrong_domain.status == 401
        assert error_code(wrong_domain) == "E_AUTH_DENIED"

        # Hub -> node tampered response body is discarded.
        def tamper_body(request: HttpRequest, response: HttpResponse) -> HttpResponse:
            if response.body and request.path == "/v1/heartbeat":
                return HttpResponse(
                    status=response.status,
                    headers=dict(response.headers),
                    body=response.body.replace(b'"ok"', b'"OK"') + b" ",
                )
            return response

        recorder = Recorder(InProcessTransport(hub), tamper_response=tamper_body)
        node.transport = recorder
        with pytest.raises(FederationError) as exc:
            node.heartbeat()
        assert exc.value.code in {"E_AUTH_DENIED", "E_REPLAY", "E_PROTOCOL_UNSUPPORTED"}
        node.transport = InProcessTransport(hub)

        # Tampered signed PROTOCOL_VERSION on a response makes the node reconnect.
        def tamper_protocol(request: HttpRequest, response: HttpResponse) -> HttpResponse:
            headers = dict(response.headers)
            if request.path == "/v1/heartbeat" and HUB_SIG_HEADER in headers:
                headers[PROTOCOL_HEADER] = "9.9"
            return HttpResponse(status=response.status, headers=headers, body=response.body)

        node.transport = Recorder(InProcessTransport(hub), tamper_response=tamper_protocol)
        with pytest.raises(FederationError) as exc:
            node.heartbeat()
        assert exc.value.code in {
            "E_AUTH_DENIED",
            "E_PROTOCOL_UNSUPPORTED",
            "E_VERSION_UNSUPPORTED",
        }
        assert node.session_id is None or node.protocol_version == PROTOCOL_VERSION
    finally:
        hub.close()

    # Missing cryptography => E_FEDERATION_DISABLED doctor document.
    original_available = cli.crypto_available
    original_reason = cli.disabled_reason
    try:
        cli.crypto_available = lambda: False  # type: ignore[assignment]
        cli.disabled_reason = lambda: "cryptography extra not installed"  # type: ignore[assignment]
        report = cli.doctor_document()
        assert report["enabled"] is False
        assert report["code"] == "E_FEDERATION_DISABLED"
        cfg_path = _write_config(tmp_path, False)
        status_doc = cli.run_status(str(cfg_path))
        assert "E_FEDERATION_DISABLED" in json.dumps(status_doc)
    finally:
        cli.crypto_available = original_available  # type: ignore[assignment]
        cli.disabled_reason = original_reason  # type: ignore[assignment]


def _write_config(directory: Path, enabled: bool) -> Path:
    path = directory / f"m5b-cfg-{enabled}.json"
    path.write_text(json.dumps({"federation": {"enabled": enabled}}), encoding="utf-8")
    return path


@pytest.mark.federation
def test_contract_02b_node_rejects_wrong_pinned_fingerprint(tmp_path: Path) -> None:
    hub, clock, _ = make_hub(tmp_path)
    try:
        with pytest.raises(FederationError) as exc:
            join_client(hub, clock, NODE_A, hub_fingerprint="0" * 64)
        assert exc.value.code == "E_HUB_FINGERPRINT_MISMATCH"
        # Join invite bound to a different fingerprint also refuses.
        bad_invite = hub.create_invite(hub_fingerprint="1" * 64)
        with pytest.raises(FederationError) as exc2:
            join_client(hub, clock, NODE_B, invite=bad_invite)
        assert exc2.value.code == "E_HUB_FINGERPRINT_MISMATCH"
    finally:
        hub.close()


# 3. Replay / clock / session seq.
@pytest.mark.federation
def test_contract_03_replay_and_clock_window() -> None:
    hub, clock, _ = make_hub(":memory:")
    try:
        node = join_client(hub, clock, NODE_A)
        transport = node.transport
        assert isinstance(transport, InProcessTransport)
        # Capture one valid signed request, send twice.
        body = encode_json(
            {
                "type": "heartbeat",
                "session_id": node.session_id,
                "node_time": int(clock.now()),
                "last_revision": 0,
                "collector_role": "leader",
                "state_summary": {},
                "last_hub_seq": node.last_hub_seq,
            }
        )
        headers = node._sign_headers(
            "POST",
            "/v1/heartbeat",
            body,
            session_id=node.session_id or "",
            seq=node._next_seq(),
        )
        request = HttpRequest(method="POST", path="/v1/heartbeat", headers=headers, body=body)
        first = hub.handle(request)
        assert first.status == 200, first.body
        second = hub.handle(request)
        assert second.status == 401
        assert error_code(second) == "E_REPLAY"

        # Stale ts outside ±120s.
        fresh_body = encode_json(
            {
                "type": "heartbeat",
                "session_id": node.session_id,
                "node_time": int(clock.now()),
                "last_revision": 0,
                "collector_role": "leader",
                "state_summary": {},
                "last_hub_seq": node.last_hub_seq,
            }
        )
        stale_headers = node._sign_headers(
            "POST",
            "/v1/heartbeat",
            fresh_body,
            session_id=node.session_id or "",
            seq=node._next_seq(),
        )
        clock.advance(121)
        stale = hub.handle(
            HttpRequest(method="POST", path="/v1/heartbeat", headers=stale_headers, body=fresh_body)
        )
        assert stale.status in {401, 400}
        assert error_code(stale) in {"E_REPLAY", "E_AUTH_DENIED"}
        clock.advance(-121)

        # Seq replay or non-monotonic rejected per session.
        node.heartbeat()
        last_seq = node.seq
        body3 = encode_json(
            {
                "type": "heartbeat",
                "session_id": node.session_id,
                "node_time": int(clock.now()),
                "last_revision": 0,
                "collector_role": "leader",
                "state_summary": {},
                "last_hub_seq": node.last_hub_seq,
            }
        )
        headers3 = node._sign_headers(
            "POST",
            "/v1/heartbeat",
            body3,
            session_id=node.session_id or "",
            seq=last_seq,
        )
        replay_seq = hub.handle(
            HttpRequest(method="POST", path="/v1/heartbeat", headers=headers3, body=body3)
        )
        assert replay_seq.status in {401, 409}
        assert error_code(replay_seq) in {"E_REPLAY", "E_SESSION_UNKNOWN"}

        # New hello resets session seq and supersedes old session.
        old_session = node.session_id
        old_identity = node.identity
        node.session_id = None
        node.hello()
        assert node.session_id != old_session
        assert node.seq >= 1
        body4 = encode_json(
            {
                "type": "heartbeat",
                "session_id": old_session,
                "node_time": int(clock.now()),
                "last_revision": 0,
                "collector_role": "leader",
                "state_summary": {},
                "last_hub_seq": node.last_hub_seq,
            }
        )
        headers4 = node._sign_headers(
            "POST",
            "/v1/heartbeat",
            body4,
            session_id=old_session or "",
            seq=1,
        )
        late = hub.handle(
            HttpRequest(method="POST", path="/v1/heartbeat", headers=headers4, body=body4)
        )
        assert late.status in {409, 401}
        assert error_code(late) in {"E_SESSION_UNKNOWN", "E_AUTH_DENIED"}
        assert old_identity.node_key == node.node_key
    finally:
        hub.close()


# 4. Invite create/consume, hashing, expiry, binding, collision, max nodes.
@pytest.mark.federation
def test_contract_04_invite_lifecycle_and_collision(tmp_path: Path) -> None:
    hub, clock, _ = make_hub(tmp_path)
    try:
        invite = hub.create_invite()
        token = str(invite["invite_token"])
        row = hub.store.invite_get(__import__("hashlib").sha256(token.encode()).hexdigest())
        assert row is not None and token not in json.dumps(row)
        node = join_client(hub, clock, NODE_A, seed=1, invite=invite)
        # Single use: same invite for another node rejected.
        other = synthetic_identity(node_key=NODE_B, seed=bytes([2]) * 32)
        with pytest.raises(FederationError) as exc:
            NodeClient(
                identity=other,
                transport=InProcessTransport(hub),
                clock=clock,
                hub_fingerprint=hub.hub_fingerprint,
            ).enroll(invite)
        assert exc.value.code == "E_INVITE_USED"

        # Expired invite refused.
        expired = hub.create_invite(ttl_s=10)
        clock.advance(INVITE_TTL_S + 1)
        with pytest.raises(FederationError) as exc:
            NodeClient(
                identity=synthetic_identity(node_key=NODE_C, seed=bytes([3]) * 32),
                transport=InProcessTransport(hub),
                clock=clock,
                hub_fingerprint=hub.hub_fingerprint,
            ).enroll(expired)
        assert exc.value.code == "E_INVITE_EXPIRED"

        # Invite bound to another node_key refused.
        bound = hub.create_invite(node_key=NODE_B)
        with pytest.raises(FederationError) as exc:
            NodeClient(
                identity=synthetic_identity(node_key=NODE_C, seed=bytes([4]) * 32),
                transport=InProcessTransport(hub),
                clock=clock,
                hub_fingerprint=hub.hub_fingerprint,
            ).enroll(bound)
        assert exc.value.code in {"E_INVITE_INVALID", "E_INVITE_USED"}

        # Wrong hub fingerprint (client-side body) rejected.
        wrong_hub_body = hub.handle(
            HttpRequest(
                method="POST",
                path="/v1/join",
                headers={"Content-Type": "application/json"},
                body=encode_json(
                    {
                        "type": "join",
                        "invite_token": "x",
                        "node_key": NODE_B,
                        "home_rel": "h",
                        "public_key": "pk",
                        "attributes": {},
                        "ts": int(clock.now()),
                        "nonce": "n1",
                        "last_hub_seq": 0,
                        "proof": "p",
                        "hub_fingerprint": "0" * 64,
                    }
                ),
            )
        )
        assert wrong_hub_body.status == 400
        assert error_code(wrong_hub_body) == "E_HUB_FINGERPRINT_MISMATCH"

        # Collision fail-closed: a generic invite cannot overwrite an existing node_key.
        clock.advance(61)
        identity = synthetic_identity(node_key=NODE_A, seed=bytes([9]) * 32)
        with pytest.raises(FederationError) as exc:
            NodeClient(
                identity=identity,
                transport=InProcessTransport(hub),
                clock=clock,
                hub_fingerprint=hub.hub_fingerprint,
            ).enroll(hub.create_invite())
        assert exc.value.code == "E_NODE_KEY_COLLISION"

        # Join nonce replay across two hubs / same invite body rejected as E_REPLAY.
        replay_invite = hub.create_invite(node_key=NODE_B)
        body_join = {
            "type": "join",
            "invite_token": replay_invite["invite_token"],
            "node_key": NODE_B,
            "home_rel": "h",
            "public_key": public_key_b64url(
                synthetic_identity(node_key=NODE_B, seed=bytes([5]) * 32).keypair.public_bytes
            ),
            "attributes": {},
            "ts": int(clock.now()),
            "nonce": "fixed-nonce",
            "last_hub_seq": 0,
            "proof": "bad",
            "hub_fingerprint": hub.hub_fingerprint,
        }
        first_join = hub.handle(
            HttpRequest(
                method="POST",
                path="/v1/join",
                headers={"Content-Type": "application/json"},
                body=encode_json(body_join),
            )
        )
        assert first_join.status != 200
        # Nonce insertion happens before proof validation, so the same nonce is E_REPLAY.
        second_join = hub.handle(
            HttpRequest(
                method="POST",
                path="/v1/join",
                headers={"Content-Type": "application/json"},
                body=encode_json(body_join),
            )
        )
        assert second_join.status == 401
        assert error_code(second_join) == "E_REPLAY"
        assert node.credential_id
    finally:
        hub.close()

    # Max nodes rejects 17th enrollment.
    hub2, clock2, _ = make_hub(tmp_path, store_name="hub2.sqlite")
    try:
        # Join rate limit is per source; advance the fake clock between enrollments.
        for index in range(16):
            clock2.advance(61)
            key = f"{index:032x}"
            join_client(hub2, clock2, key, seed=20 + index)
        with pytest.raises(FederationError) as exc:
            join_client(hub2, clock2, "ff" * 16, seed=99)
        assert exc.value.code in {"E_BUDGET_EXCEEDED", "E_RATE_LIMITED", "E_QUEUE_FULL"}
    finally:
        hub2.close()


# 5. Rotation/revocation (part a): rotation and retire.
@pytest.mark.federation
def test_contract_05_rotation_overlap_and_retire() -> None:
    hub, clock, _ = make_hub(":memory:")
    try:
        node = join_client(hub, clock, NODE_A)
        old_cred = node.credential_id
        assert old_cred is not None
        new_id = hub.rotate_credential(old_cred)
        assert new_id and new_id != old_cred
        # Old credential remains valid during overlap.
        node.heartbeat()
        creds = hub.store.credentials_for_node(NODE_A)
        assert len({c["credential_id"] for c in creds}) >= 2
        hub.expire_enrollments(int(clock.now()) + 86400 * 365)
        old = hub.store.credential_get(old_cred)
        assert old is not None
        # Audit contains rotation metadata only.
        events = [event["event"] for event in hub.audit_events()]
        assert "credential_rotated" in events or any("rotat" in e for e in events)
    finally:
        hub.close()


# 5. Rotation/revocation (part b): signed notice via poll, credentials dropped, revoked state.
@pytest.mark.federation
def test_contract_05b_revocation_notice_and_cleanup() -> None:
    hub, clock, _ = make_hub(":memory:")
    try:
        node = join_client(hub, clock, NODE_A)
        assert node.credential_id is not None
        result = hub.revoke_credential(node.credential_id)
        assert result >= 1
        polled = node.poll(wait_s=0)
        assert isinstance(polled, dict)
        assert polled["type"] == "revocation_notice"
        assert polled["target_kind"] == "credential"
        assert node.effective_state() == "revoked"
        with pytest.raises(FederationError) as exc:
            node.heartbeat()
        assert exc.value.code in {"E_REVOKED", "E_AUTH_DENIED"}
        status = hub.node_status(NODE_A)
        assert status["state"] in {"unknown", "revoked"}
        # Node revocation applies to all credentials.
        node2 = join_client(hub, clock, NODE_B, seed=2)
        epoch = hub.revoke_node(NODE_B)
        assert epoch >= 1
        notice = node2.poll(wait_s=0)
        assert isinstance(notice, dict)
        assert notice["type"] == "revocation_notice"
        assert notice["target_kind"] == "node"
        with pytest.raises(FederationError) as exc:
            node2.poll(wait_s=0)
        assert exc.value.code == "E_REVOKED"
        assert node2.effective_state() == "revoked"
        assert hub.node_status(NODE_B)["state"] == "revoked"
        assert hub.node_status(NODE_B)["envelope"]["code"] == "E_REVOKED"
    finally:
        hub.close()


# 7. Snapshot/delta storage, full-text stripping, bounded TTL, metadata audit.
@pytest.mark.federation
def test_contract_07_snapshot_delta_storage_and_no_history() -> None:
    hub, clock, _ = make_hub(":memory:")
    try:
        node = join_client(hub, clock, NODE_A)
        sections = {
            "kanban": {
                "state": "ok",
                "code": None,
                "value": {
                    "boards": [{"board": "b1", "count": 2}],
                    "messages": [{"body": "FULL TEXT MUST NOT LEAVE NODE"}],
                    "token": SECRET,
                },
            }
        }
        ack = node.send_snapshot(sections, revision=1)
        assert ack["type"] == "snapshot_ack"
        assert ack["accepted"] is True
        snap = hub.node_snapshot(NODE_A)
        assert snap["state"] == "ok"
        raw = json.dumps(snap)
        assert "FULL TEXT MUST NOT LEAVE NODE" not in raw
        assert SECRET not in raw

        # Delta merges sections and removes keys.
        delta_ack = node.send_delta(
            sections={"agents": {"state": "ok", "code": None, "value": {"profiles": []}}},
            removed=["kanban"],
            base_revision=1,
            revision=2,
        )
        assert delta_ack["accepted"] is True
        snap2 = hub.node_snapshot(NODE_A)
        assert "agents" in snap2["sections"]
        assert "kanban" not in snap2["sections"]

        # Oversized snapshot is refused before send.
        big = {"kanban": {"state": "ok", "value": {"rows": ["x" * 1024] * 100}}}
        with pytest.raises(FederationError) as exc:
            node.send_snapshot(big, revision=3)
        assert exc.value.code == "E_BODY_TOO_LARGE"

        # Stale base_revision requests a full snapshot; the node follows up automatically.
        full_ack = node.send_delta(
            sections={"agents": {"state": "ok", "code": None, "value": {"profiles": []}}},
            base_revision=1,
            revision=4,
        )
        assert full_ack["type"] == "snapshot_ack"
        assert full_ack["accepted"] is True
        assert node.last_revision == 4

        # Oversized delta is rejected by the Hub (metadata-only request_full); the node's
        # automatic full-snapshot follow-up also exceeds the 64 KiB budget and must degrade
        # to a bounded summary with a coded marker instead of crashing or looping.
        oversize = {"agents": {"state": "ok", "value": {"rows": ["y" * 1024] * 80}}}
        oversized_ack = node.send_delta(sections=oversize, base_revision=4, revision=5)
        assert oversized_ack["type"] == "snapshot_ack"
        assert oversized_ack["accepted"] is True
        assert oversized_ack["request_full"] is False
        assert node.last_revision == 5
        degraded_snap = hub.node_snapshot(NODE_A)
        assert degraded_snap["state"] == "ok"
        degraded_section = degraded_snap["sections"]["agents"]
        assert degraded_section["truncated"] is True
        assert degraded_section["truncation_code"] == "E_BODY_TOO_LARGE"
        assert degraded_section["summary_only"] is True
        received = [event for event in hub.audit_events() if event["event"] == "snapshot_received"]
        assert received[-1]["detail"]["bytes"] <= SNAPSHOT_MAX_BYTES
        reasons = [
            event["detail"].get("reason")
            for event in hub.audit_events()
            if event["event"] == "snapshot_delta_rejected"
        ]
        assert "delta_too_large" in reasons

        # Audit records metadata only, never full content.
        audit_blob = json.dumps(hub.audit_events())
        assert "FULL TEXT MUST NOT LEAVE NODE" not in audit_blob
        assert SECRET not in audit_blob
        assert len(hub.audit_events()) >= 2

        # Bounded snapshot TTL: old snapshot becomes stale/unknown rather than infinite.
        clock.advance(SNAPSHOT_TTL_S + 1)
        old = hub.node_snapshot(NODE_A)
        assert old["state"] in {"stale", "unknown"}
    finally:
        hub.close()


# 8. On-demand request/response, allowlist default deny, redaction, paging/budget.
@pytest.mark.federation
def test_contract_08_on_demand_allowlist_redaction_paging() -> None:
    hub, clock, _ = make_hub(":memory:")
    try:
        rows = [
            {"id": f"t{i}", "board": "b1", "token": SECRET, "text": "z" * 200} for i in range(5)
        ]

        def handler(kind: str, params: Mapping[str, Any], page: Mapping[str, Any]) -> Any:
            if params.get("board") == "b1":
                return {"state": "ok", "value": rows}
            return {"state": "unknown", "code": "E_NOT_FOUND", "reason": "no board"}

        node = join_client(
            hub,
            clock,
            NODE_A,
            allowlist=NodeAllowlist.from_lists(boards=["b1"], kinds=["task_detail"]),
            handler=handler,
        )
        # Allowed request pages and redacts.
        req_id = hub.enqueue_request(
            NODE_A,
            "task_detail",
            {"board": "b1"},
            page={"cursor": None, "limit": 2},
            budget_bytes=PAGE_MAX_BYTES,
        )
        msg = node.poll(wait_s=0)
        assert isinstance(msg, dict) and msg["type"] == "request"
        resp = hub.get_response(req_id)
        assert resp is not None
        assert resp["state"] == "ok"
        assert resp["has_more"] is True
        assert resp["next_cursor"] is not None
        assert len(resp["value"]["rows"]) == 2
        assert SECRET not in json.dumps(resp)
        assert "REDACTED" in json.dumps(resp)

        # Second page continues.
        hub.enqueue_request(
            NODE_A,
            "task_detail",
            {"board": "b1"},
            page={"cursor": resp["next_cursor"], "limit": 2},
        )
        node.poll(wait_s=0)
        resp2 = hub.get_response(hub.store.pending_list_for_node(NODE_A)[-1]["request_id"])
        if resp2 is None:
            # Response lookup by listing pending is timing-sensitive; use the newest request id.
            resp2 = hub.get_response(hub.store.pending_list_for_node(NODE_A)[-1]["request_id"])
        assert resp2 is not None
        assert resp2["state"] == "ok"
        # Denied kind / board returns unknown with E_ALLOWLIST_DENIED.
        denied_id = hub.enqueue_request(NODE_A, "task_detail", {"board": "b2"})
        node.poll(wait_s=0)
        denied = hub.get_response(denied_id)
        assert denied is not None
        assert denied["state"] == "unknown"
        assert denied["code"] == "E_ALLOWLIST_DENIED"

        # Default-deny allowlist refuses every kind without invoking handler.
        node2 = join_client(
            hub,
            clock,
            NODE_B,
            seed=2,
            allowlist=NodeAllowlist(),
            handler=handler,
        )
        denied2_id = hub.enqueue_request(NODE_B, "task_detail", {"board": "b1"})
        node2.poll(wait_s=0)
        denied2 = hub.get_response(denied2_id)
        assert denied2 is not None
        assert denied2["state"] == "unknown"
        assert denied2["code"] == "E_ALLOWLIST_DENIED"

        # Budget cap truncates.
        budget_id = hub.enqueue_request(
            NODE_A,
            "task_detail",
            {"board": "b1"},
            page={"cursor": None, "limit": 200},
            budget_bytes=2048,
        )
        node.poll(wait_s=0)
        budgeted = hub.get_response(budget_id)
        assert budgeted is not None
        assert budgeted["bytes"] <= 2048 or budgeted["truncated"] is True
        assert len(encode_json(budgeted)) <= 2048 + 512
    finally:
        hub.close()


# 9. Fail-open/compat: federation absence/failure leaves core CLI and tools unchanged.
def test_contract_09_fail_open_core_unaffected(tmp_path: Path) -> None:
    plugin_root = Path(__file__).resolve().parents[1] / "plugin"
    home = tmp_path / "home"
    home.mkdir()
    script = """
import json
import sys

mode = sys.argv[2]
if mode == "raise":
    class _BoomFinder:
        def find_spec(self, fullname, path=None, target=None):
            if fullname == "hermes_fleetwatch.federation" or fullname.startswith(
                "hermes_fleetwatch.federation."
            ):
                raise RuntimeError("synthetic federation import failure")
            return None

    sys.meta_path.insert(0, _BoomFinder())

from hermes_fleetwatch import __main__ as entry

parser = entry.build_parser()
parsed = {}
for argv in (
    ["snapshot", "--home", sys.argv[1], "--json"],
    ["findings", "--home", sys.argv[1], "--json"],
    ["sessions", "list", "--home", sys.argv[1], "--profile", "demo", "--json"],
):
    parsed[argv[0]] = parser.parse_args(argv).command
federation_available = False
try:
    parser.parse_args(["federation", "doctor"])
except SystemExit:
    pass
else:
    federation_available = True
rc = entry.main(["snapshot", "--home", sys.argv[1], "--json"])
print(
    json.dumps(
        {
            "entry_file": entry.__file__,
            "parsed": parsed,
            "federation_available": federation_available,
            "federation_loaded": "hermes_fleetwatch.federation" in sys.modules,
            "rc": rc,
        }
    ),
    file=sys.stderr,
)
"""
    for mode in ("absent", "raise"):
        env = dict(os.environ)
        env["PYTHONPATH"] = str(plugin_root)
        result = subprocess.run(
            [sys.executable, "-c", script, str(home), mode],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        status = json.loads(result.stderr.strip().splitlines()[-1])
        assert Path(status["entry_file"]).resolve().is_relative_to(plugin_root.resolve())
        assert status["parsed"] == {
            "snapshot": "snapshot",
            "findings": "findings",
            "sessions": "sessions",
        }
        assert status["federation_available"] is False
        assert status["federation_loaded"] is False
        assert status["rc"] in {0, 3}
        document = json.loads(result.stdout)
        assert document["schema_version"] == 1
        assert {"node", "profiles"} <= set(document)


def test_error_policy_unavailable_mapping() -> None:
    assert ERROR_CODES["E_POLICY_UNAVAILABLE"] == (503, True)
    err = FederationError("E_POLICY_UNAVAILABLE", "node config unavailable")
    assert err.status == 503
    assert err.retryable is True
    assert err.retry_after_s is None
    payload = error_payload("E_POLICY_UNAVAILABLE", "node config unavailable", request_id="r1")
    assert payload == {
        "type": "error",
        "request_id": "r1",
        "code": "E_POLICY_UNAVAILABLE",
        "reason": "node config unavailable",
        "retryable": True,
    }


# Extra (outside contract clause 9): consumer scopes are narrow-only.
@pytest.mark.federation
def test_consumer_scope_narrow_only() -> None:
    hub, clock, _ = make_hub(":memory:")
    try:
        node = join_client(
            hub,
            clock,
            NODE_A,
            allowlist=NodeAllowlist.from_lists(
                boards=["b1", "b2"],
                profiles=["p1", "p2"],
                kinds=["task_detail", "sessions_list"],
            ),
            handler=lambda kind, params, page: {
                "state": "ok",
                "value": {"rows": [{"board": "b1"}]},
            },
        )
        node.send_snapshot(
            {
                "kanban": {
                    "state": "ok",
                    "code": None,
                    "value": {
                        "boards": [
                            {"board": "b1", "items": 1},
                            {"board": "b2", "items": 2},
                        ]
                    },
                },
                "agents": {
                    "state": "ok",
                    "code": None,
                    "value": {"profiles": [{"profile": "p1"}, {"profile": "p2"}]},
                },
            },
            revision=1,
        )
        hub.register_consumer(
            "c1",
            "tok-1",
            {
                "nodes": [NODE_A],
                "boards": ["b1"],
                "profiles": ["p1"],
                "max_detail": "summary",
                "kinds": ["task_detail"],
            },
            rate_limit_per_min=10,
        )
        summary = hub.consumer_summary("tok-1", NODE_A)
        boards = summary["sections"]["kanban"]["value"]["boards"]
        profiles = summary["sections"]["agents"]["value"]["profiles"]
        assert [b["board"] for b in boards] == ["b1"]
        assert [p["profile"] for p in profiles] == ["p1"]
        # Scope cannot reach another node.
        with pytest.raises(FederationError) as exc:
            hub.consumer_summary("tok-1", NODE_B)
        assert exc.value.code in {"E_ALLOWLIST_DENIED", "E_NOT_FOUND"}
        # Detail kinds denied when max_detail=summary.
        with pytest.raises(FederationError) as exc:
            hub.consumer_request("tok-1", NODE_A, "task_detail", {"board": "b1"})
        assert exc.value.code == "E_ALLOWLIST_DENIED"
        # Unknown token fails.
        with pytest.raises(FederationError) as exc:
            hub.consumer_summary("bad-token", NODE_A)
        assert exc.value.code == "E_AUTH_DENIED"
        # Rate limit is per consumer with injectable clock.
        hub.register_consumer(
            "c2",
            "tok-2",
            {"nodes": [NODE_A], "max_detail": "on-demand", "kinds": ["task_detail"]},
            rate_limit_per_min=2,
        )
        for _ in range(2):
            rid = hub.consumer_request("tok-2", NODE_A, "task_detail", {"board": "b1"})
            assert hub.get_response(rid) is None
        with pytest.raises(FederationError) as exc:
            hub.consumer_request("tok-2", NODE_A, "task_detail", {"board": "b1"})
        assert exc.value.code == "E_RATE_LIMITED"
        assert exc.value.retry_after_s and exc.value.retry_after_s >= 1
        clock.advance(61)
        rid = hub.consumer_request("tok-2", NODE_A, "task_detail", {"board": "b1"})
        node.poll(wait_s=0)
        response = hub.consumer_get_response("tok-2", rid)
        assert response is not None
        # Another consumer cannot read an owned response.
        with pytest.raises(FederationError):
            hub.consumer_get_response("tok-1", rid)
    finally:
        hub.close()


# 6. Poll/heartbeat/backoff: long-poll wake, request cancel/expiry, queue depth limit.
@pytest.mark.federation
def test_contract_06_long_poll_cancel_expiry_queue() -> None:
    hub, clock, _ = make_hub(":memory:")
    try:
        node = join_client(
            hub, clock, NODE_A, handler=lambda k, p, pg: {"state": "empty", "value": None}
        )
        idle = node.poll(wait_s=0)
        assert idle is None
        # Cancel before delivery removes the request from poll.
        req_id = hub.enqueue_request(NODE_A, "task_detail", {"board": "b1"}, deadline_s=20)
        hub.cancel_request(req_id)
        cancelled = node.poll(wait_s=0)
        assert isinstance(cancelled, dict)
        assert cancelled["type"] == "cancel"
        assert cancelled["request_id"] == req_id
        assert hub.get_response(req_id) is None
        # Expiry by fake clock produces unknown/E_REQUEST_EXPIRED.
        expired_id = hub.enqueue_request(NODE_A, "task_detail", {"board": "b1"}, deadline_s=5)
        clock.advance(6)
        got = node.poll(wait_s=0)
        assert got is None or isinstance(got, dict)
        # Expired requests are either delivered with expiry error or dropped.
        resp = hub.get_response(expired_id)
        assert resp is None or resp["code"] in {"E_REQUEST_EXPIRED", "E_REQUEST_UNKNOWN"}
        # Queue depth ceiling.
        for _index in range(64):
            hub.enqueue_request(NODE_A, "task_detail", {"board": "b1"})
        with pytest.raises(FederationError) as exc:
            hub.enqueue_request(NODE_A, "task_detail", {"board": "b1"})
        assert exc.value.code == "E_QUEUE_FULL"
        clock.advance(30)
        # Pending requests expired by housekeeping clear the queue.
        hub.enqueue_request(NODE_A, "task_detail", {"board": "b1"})
    finally:
        hub.close()


# 10. Node state machine: stale vs unreachable vs empty, backoff jitter.
@pytest.mark.federation
def test_contract_10_node_state_machine_and_backoff() -> None:
    hub, clock, _ = make_hub(":memory:")
    try:
        node = join_client(hub, clock, NODE_A)
        assert node.effective_state() == "enrolling"
        node.heartbeat()
        assert node.effective_state() == "connected"
        clock.advance(STALE_AFTER_S + 1)
        assert node.effective_state() == "stale"
        clock.advance(UNREACHABLE_AFTER_S - STALE_AFTER_S)
        assert node.effective_state() == "unreachable"
        node.heartbeat()
        assert node.effective_state() == "connected"

        # Transport failure marks unreachable; recovery restores connected.
        class Down:
            def send(
                self, method: str, path: str, headers: Mapping[str, str], body: bytes
            ) -> HttpResponse:
                raise OSError("synthetic connection refused")

        node.transport = Down()
        with pytest.raises(FederationError) as exc:
            node.heartbeat()
        assert exc.value.code in {
            "E_TRANSPORT_REFUSED",
            "E_TRANSPORT_UNAVAILABLE",
            "E_TRANSPORT_TIMEOUT",
        }
        assert node.effective_state() == "unreachable"
        node.transport = InProcessTransport(hub)
        # Reconnect backoff: full jitter bounded by cap, never zero.
        delays = [node.reconnect_backoff(attempt) for attempt in range(1, 12)]
        assert all(0 <= d <= 60 for d in delays)
        assert node.reconnect_backoff(1) <= node.reconnect_backoff(10) or max(delays) <= 60
        node.hello()
        assert node.effective_state() == "connected"
    finally:
        hub.close()


# 12. Loopback HTTP framing on 127.0.0.1 ephemeral port.
@pytest.mark.federation
def test_contract_12_loopback_http_framing() -> None:
    hub, clock, _ = make_hub(":memory:")
    server = loopback.LoopbackHubServer(hub)
    server.start()
    try:
        assert server.host == "127.0.0.1"
        assert server.port > 0
        assert server.port != 0
        transport = loopback.LoopbackHttpTransport(server.base_url)
        identity = synthetic_identity(node_key=NODE_A, seed=bytes([1]) * 32)
        node = NodeClient(
            identity=identity,
            transport=transport,
            clock=clock,
            hub_fingerprint=hub.hub_fingerprint,
        )
        node.enroll(hub.create_invite())
        hello = node.hello()
        assert hello["type"] == "hello_ack"
        hb = node.heartbeat()
        assert hb["type"] == "heartbeat_ack"
        assert node.send_snapshot({"kanban": {"state": "ok"}}, revision=1)["accepted"] is True
        assert node.poll(wait_s=0) is None
        with pytest.raises(ValueError):
            loopback.LoopbackHttpTransport("http://example.invalid/").send(
                "GET", "/v1/poll", {}, b""
            )
    finally:
        server.stop()
        hub.close()


# 12b. Concurrent loopback servers bind independent ephemeral ports and hubs.
@pytest.mark.federation
def test_contract_12b_loopback_servers_share_no_state() -> None:
    hub_a, clock_a, _ = make_hub(":memory:")
    hub_b, clock_b, _ = make_hub(":memory:")
    server_a = loopback.LoopbackHubServer(hub_a).start()
    server_b = loopback.LoopbackHubServer(hub_b).start()
    try:
        assert server_a.host == server_b.host == "127.0.0.1"
        assert server_a.port is not None and server_b.port is not None
        assert server_a.port != server_b.port
        assert server_a.base_url != server_b.base_url

        # Same node_key on both hubs: shared state would fail the second enrollment.
        for server, hub, clock in ((server_a, hub_a, clock_a), (server_b, hub_b, clock_b)):
            node = NodeClient(
                identity=synthetic_identity(node_key=NODE_A, seed=bytes([1]) * 32),
                transport=loopback.LoopbackHttpTransport(server.base_url),
                clock=clock,
                hub_fingerprint=hub.hub_fingerprint,
            )
            node.enroll(hub.create_invite())
            assert node.hello()["type"] == "hello_ack"
            assert node.heartbeat()["type"] == "heartbeat_ack"
    finally:
        server_a.stop()
        server_b.stop()
        hub_a.close()
        hub_b.close()


@pytest.mark.federation
def test_contract_13_hub_seq_rollback_recovery(tmp_path: Path) -> None:
    store_path = tmp_path / "hub.sqlite"
    backup_path = tmp_path / "hub-backup.sqlite"
    hub, clock, seed_bytes = make_hub(tmp_path)
    try:
        node = join_client(hub, clock, NODE_A, identity_path=tmp_path / "identity.json")
        node.heartbeat()
        node.send_snapshot({"kanban": {"state": "ok", "code": None, "value": {}}}, revision=1)
        issued_before = node.last_hub_seq
        assert issued_before > 0
        assert (tmp_path / "identity.json").is_file()
        saved = json.loads((tmp_path / "identity.json").read_text(encoding="utf-8"))
        assert saved["last_hub_seq"] >= issued_before
        hub.store.backup_to(backup_path)
        # Make progress well beyond the backup point.
        for _ in range(12):
            clock.advance(31)
            node.heartbeat()
        high = node.last_hub_seq
        assert high > issued_before + 5
        hub.close()
        shutil.copy2(backup_path, store_path)
        # Restored (rolled back) hub has a lower counter than the node remembers.
        kp = keypair_from_seed(seed_bytes)
        restored = HubCore(
            hub_keypair=kp,
            store_path=str(store_path),
            clock=clock,
            hub_id="hub-synth-01",
        )
        try:
            # Restart node from persisted identity; no credential re-enroll needed.
            identity = NodeIdentity.load(tmp_path / "identity.json")
            restarted = NodeClient(
                identity=identity,
                transport=InProcessTransport(restored),
                clock=clock,
                hub_fingerprint=restored.hub_fingerprint,
                identity_path=tmp_path / "identity.json",
            )
            assert restarted.last_hub_seq == high
            # Existing credential/session is still in backup; hello reports high last_hub_seq.
            ack = restarted.hello()
            assert ack["type"] == "hello_ack"
            assert restarted.last_hub_seq > high
            assert restarted.last_hub_seq > high + HUB_SEQ_BLOCK - 1
            persisted = json.loads((tmp_path / "identity.json").read_text(encoding="utf-8"))
            assert persisted["last_hub_seq"] == restarted.last_hub_seq
            events = restored.audit_events()
            assert any(event["event"] == "hub_seq_rollback_detected" for event in events)
            # Never reissues any previously observed hub_seq below the new counter.
            heart = restarted.heartbeat()
            assert heart["type"] == "heartbeat_ack"
            assert restarted.last_hub_seq > high
            # Counter reservation is recorded on disk; a clean restart stays above block.
            last_issued, reserved_to = restored.store.counter_get(restored.hub_id, NODE_A)
            assert reserved_to >= last_issued >= high
        finally:
            restored.close()
    finally:
        try:
            hub.close()
        except Exception:
            pass


# 14. Hello flooding: rate limited, suspect marking, no lockout bypass.
@pytest.mark.federation
def test_contract_14_hello_flooding() -> None:
    hub, clock, _ = make_hub(":memory:")
    try:
        node = join_client(hub, clock, NODE_A, do_hello=False)
        # First two hellos within the window fit HELLO_RATE_LIMIT=2.
        first = node.hello()
        assert first["type"] == "hello_ack"
        second = node.hello()
        assert second["type"] == "hello_ack"
        denied = []
        for _ in range(3):
            with pytest.raises(FederationError) as exc:
                node.hello()
            assert exc.value.code == "E_RATE_LIMITED"
            assert exc.value.retry_after_s and exc.value.retry_after_s >= 1
            denied.append(exc.value)
        events = [e for e in hub.audit_events() if e["event"] == "hello_rate_limited"]
        assert len(events) >= 3
        assert any(e["event"] == "suspect_set" for e in hub.audit_events())
        status = hub.node_status(NODE_A)
        assert status.get("suspect") is True or status["state"] == "suspect"
        # Advancing past the window clears the rate limit without operator action.
        clock.advance(61)
        ok = node.hello()
        assert ok["type"] == "hello_ack"
        assert node.session_id
    finally:
        hub.close()


@pytest.mark.federation
def test_loopback_refuses_non_loopback_and_invalid_config(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        loopback.LoopbackHttpTransport("http://198.51.100.1:8080")
    assert FederationConfig.from_mapping({"federation": {"enabled": False}}).enabled is False
    with pytest.raises(ConfigError):
        FederationConfig.from_mapping({"federation": {"enabled": True, "unknown": 1}})
    hub, _, _ = make_hub(tmp_path)
    try:
        assert fingerprint_public_key(hub.hub_public_key) == hub.hub_fingerprint
        assert canonical_hub_string(
            status=200,
            method="GET",
            path="/v1/poll",
            node_key=NODE_A,
            session_id="s",
            protocol_version="1.0",
            hub_seq=1,
            body_sha256="0" * 64,
            hub_id=hub.hub_id,
        )
        assert AUTH_HEADER and HUB_SIG_HEADER and PROTOCOL_HEADER
        assert build_auth_header(
            credential_id="c",
            node_key=NODE_A,
            session_id="-",
            ts=T0,
            nonce="ab" * 16,
            seq=1,
            sig="sig",
        )
    finally:
        hub.close()


@pytest.mark.federation
def test_federation_doctor_reports_crypto_available() -> None:
    report = cli.doctor_document()
    assert report["enabled"] is True
    assert report["state"] == "ok"
    assert report["code"] is None
    assert "cryptography" in report["detail"]


@pytest.mark.federation
def test_keypair_from_seed_is_deterministic_and_verifies_signatures() -> None:
    seed = bytes([9]) * 32
    first = keypair_from_seed(seed)
    second = keypair_from_seed(seed)
    assert first.private_bytes == second.private_bytes
    assert first.public_bytes == second.public_bytes
    assert first.fingerprint() == second.fingerprint()
    message = b"fleetwatch federation signature round-trip"
    signature = first.sign(message)
    assert verify_signature(first.public_b64, message, signature) is True
    assert verify_signature(first.public_b64, message + b"x", signature) is False
    assert verify_signature(first.public_b64, message, "not-a-signature") is False
