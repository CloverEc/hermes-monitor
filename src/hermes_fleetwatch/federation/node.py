"""Node client for the M5 federation protocol (synthetic loopback in M5b).

The client speaks only over an injectable ``Transport``; in M5b that is either the
in-process synthetic transport or the test-only 127.0.0.1 loopback transport.  No
network discovery, no listening socket, no service manager, no real Hermes profile
access happens here.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import random
import secrets
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from hermes_fleetwatch import __version__
from hermes_fleetwatch.core.redact import redact_obj

from . import canonical
from .clock import Clock, SystemClock
from .crypto import (
    KeyPair,
    fingerprint_public_key,
    generate_keypair,
    keypair_from_seed,
    verify_signature,
)
from .errors import ERROR_CODES, FederationError, error_payload
from .limits import (
    ACK_LIMITS,
    AUTH_FAILURE_BACKOFF_S,
    BACKOFF_BASE_S,
    BACKOFF_CAP_S,
    HEARTBEAT_INTERVAL_S,
    PAGE_MAX_BYTES,
    PAGE_MAX_ITEMS,
    PROTOCOL_VERSION,
    SNAPSHOT_MAX_BYTES,
    STALE_AFTER_S,
    SUPPORTED_PROTOCOL_VERSIONS,
    UNREACHABLE_AFTER_S,
    VALID_PROTOCOL_VERSIONS,
)
from .schemas import (
    V11_REQUEST_KINDS,
    encode_json,
    highest_common,
    protocol_range,
    strip_full_text,
    validate_message,
)
from .transport import HttpResponse, Transport


def _iso(ts: float | int | None) -> str | None:
    if ts is None:
        return None
    return _dt.datetime.fromtimestamp(float(ts), tz=_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


_TRUNCATION_CODE = "E_BODY_TOO_LARGE"


def _clip_text(value: Any, limit: int = 160) -> str:
    text = value if isinstance(value, str) else ("" if value is None else str(value))
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _bounded_value(value: Any, *, depth: int = 0, max_items: int = 4, max_str: int = 64) -> Any:
    """Return a JSON-safe, size-bounded projection of a snapshot value."""
    if isinstance(value, str):
        return _clip_text(value, max_str)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if depth >= 3:
        return _clip_text(value, max_str)
    if isinstance(value, Mapping):
        projected: dict[str, Any] = {}
        for index, (key, child) in enumerate(value.items()):
            if index >= max_items:
                break
            projected[_clip_text(key, 40)] = _bounded_value(
                child, depth=depth + 1, max_items=max_items, max_str=max_str
            )
        return projected
    if isinstance(value, (list, tuple)):
        return [
            _bounded_value(item, depth=depth + 1, max_items=max_items, max_str=max_str)
            for item in value[:max_items]
        ]
    return _clip_text(value, max_str)


def _degraded_section(section: Any, *, minimal: bool) -> dict[str, Any]:
    raw = section if isinstance(section, Mapping) else {}
    state = raw.get("state") if isinstance(raw.get("state"), str) else "unknown"
    code = raw.get("code") if isinstance(raw.get("code"), str) else None
    reason = _clip_text(raw.get("reason")) if raw.get("reason") is not None else None
    if minimal:
        out: dict[str, Any] = {
            "state": state,
            "code": code,
            "reason": reason,
            "value": None,
        }
    else:
        out = dict(_bounded_value(raw))
        out["state"] = state
        out["code"] = code
        if reason is not None:
            out["reason"] = reason
    out["truncated"] = True
    out["truncation_code"] = _TRUNCATION_CODE
    out["summary_only"] = True
    return out


def _degrade_snapshot_sections(sections: Mapping[str, Any], *, minimal: bool) -> dict[str, Any]:
    """Bound an oversized snapshot to a summary projection with a coded marker."""
    degraded: dict[str, Any] = {}
    for key, value in sections.items():
        degraded[str(key)] = _degraded_section(value, minimal=minimal)
    return degraded


@dataclass(frozen=True)
class NodeIdentity:
    node_key: str
    home_rel: str
    keypair: KeyPair
    hostname: str = "synthetic-node"
    last_hub_seq: int = 0
    credential_id: str | None = None
    hub_id: str | None = None
    hub_public_key: str | None = None
    hub_fingerprint: str | None = None

    def save(self, path: str | Path) -> None:
        """Persist a *synthetic test* identity.  Never called implicitly."""
        payload = {
            "node_key": self.node_key,
            "home_rel": self.home_rel,
            "private_key": self.keypair.private_b64(),
            "public_key": self.keypair.public_b64,
            "hostname": self.hostname,
            "last_hub_seq": int(self.last_hub_seq),
            "credential_id": self.credential_id,
            "hub_id": self.hub_id,
            "hub_public_key": self.hub_public_key,
            "hub_fingerprint": self.hub_fingerprint,
        }
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
        try:
            p.chmod(0o600)
        except OSError:
            pass

    @classmethod
    def load(cls, path: str | Path) -> NodeIdentity:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls(
            node_key=data["node_key"],
            home_rel=data["home_rel"],
            keypair=KeyPair.from_private_b64(data["private_key"]),
            hostname=data.get("hostname", "synthetic-node"),
            last_hub_seq=int(data.get("last_hub_seq", 0)),
            credential_id=data.get("credential_id"),
            hub_id=data.get("hub_id"),
            hub_public_key=data.get("hub_public_key"),
            hub_fingerprint=data.get("hub_fingerprint"),
        )

    def with_last_hub_seq(self, seq: int) -> NodeIdentity:
        return replace(self, last_hub_seq=max(int(seq), int(self.last_hub_seq)))


def synthetic_identity(
    *, node_key: str, home_rel: str = "synthetic/home", seed: bytes | None = None
) -> NodeIdentity:
    """Test helper: deterministic synthetic Ed25519 identity, never for production."""
    kp = keypair_from_seed(seed) if seed is not None else generate_keypair()
    return NodeIdentity(node_key=node_key, home_rel=home_rel, keypair=kp)


@dataclass
class NodeAllowlist:
    """Node-side export allowlist.  Empty default denies every on-demand request."""

    boards: frozenset[str] = field(default_factory=frozenset)
    profiles: frozenset[str] = field(default_factory=frozenset)
    kinds: frozenset[str] = field(default_factory=frozenset)

    @classmethod
    def from_lists(
        cls,
        boards: tuple[str, ...] | list[str] = (),
        profiles: tuple[str, ...] | list[str] = (),
        kinds: tuple[str, ...] | list[str] = (),
    ) -> NodeAllowlist:
        return cls(frozenset(boards), frozenset(profiles), frozenset(kinds))

    def check(self, kind: str, params: Mapping[str, Any]) -> tuple[bool, str]:
        if not self.kinds or kind not in self.kinds:
            return False, "allowlist default deny: kind not exported"
        if kind in ("task_detail", "task_comments", "task_events", "tasks_list", "task_summary"):
            board = params.get("board")
            if not isinstance(board, str) or not board:
                return False, "request missing board"
            if board not in self.boards:
                return False, "allowlist default deny: board not exported"
        if kind in ("agent_summary", "session_detail"):
            profile = params.get("profile")
            if not isinstance(profile, str) or not profile:
                return False, "request missing profile"
            if profile not in self.profiles:
                return False, "allowlist default deny: profile not exported"
        if kind in (
            "sessions_list",
            "session_messages",
            "session_search",
            "session_relations",
        ):
            profile = params.get("profile")
            if not isinstance(profile, str) or not profile:
                return False, "request missing profile"
            if profile not in self.profiles:
                return False, "allowlist default deny: profile not exported"
        return True, "allowed"

    def to_dict(self) -> dict[str, list[str]]:
        return {
            "boards": sorted(self.boards),
            "profiles": sorted(self.profiles),
            "kinds": sorted(self.kinds),
        }

    def capabilities(self) -> list[str]:
        """Capabilities advertised in hello: only locally allowlisted features."""
        caps = ["snapshot_delta"]
        if self.kinds:
            caps.append("on_demand_detail")
            caps.append("continuation")
            if "session_search" in self.kinds:
                caps.append("session_search")
            if "session_relations" in self.kinds:
                caps.append("session_relations")
        return caps


@dataclass
class NodeStatus:
    node_key: str
    state: str
    session_id: str | None
    last_heartbeat_at: int | None
    last_good_at: int | None
    hub_id: str | None
    hub_fingerprint: str | None
    last_hub_seq: int
    revocation_epoch: int
    suspect: bool
    allowlist: dict[str, list[str]]
    retry_after_s: int | None


class NodeClient:
    """Stateful federation node client (one collector path; no background thread)."""

    def __init__(
        self,
        *,
        identity: NodeIdentity,
        transport: Transport | None = None,
        clock: Clock | None = None,
        allowlist: NodeAllowlist | None = None,
        request_handler: Callable[[str, Mapping[str, Any], Mapping[str, Any]], Any] | None = None,
        hub_fingerprint: str | None = None,
        hub_id: str | None = None,
        hub_public_key: str | None = None,
        heartbeat_interval_s: int = HEARTBEAT_INTERVAL_S,
        page_budget_bytes: int = PAGE_MAX_BYTES,
        page_items: int = PAGE_MAX_ITEMS,
        identity_path: str | Path | None = None,
        protocol_versions: tuple[str, str] | None = None,
    ) -> None:
        self.protocol_versions: tuple[str, str] = (
            protocol_range(list(protocol_versions))
            if protocol_versions is not None
            else (SUPPORTED_PROTOCOL_VERSIONS[0], SUPPORTED_PROTOCOL_VERSIONS[-1])
        )
        self.identity = identity
        self.identity_path = Path(identity_path) if identity_path is not None else None
        self.transport = transport
        self.clock: Clock = clock or SystemClock()
        self.allowlist = allowlist or NodeAllowlist()
        self.request_handler = request_handler
        self.hub_fingerprint = hub_fingerprint or identity.hub_fingerprint
        self.hub_id = hub_id or identity.hub_id
        self.hub_public_key = hub_public_key or identity.hub_public_key
        self.heartbeat_interval_s = heartbeat_interval_s
        self.page_budget_bytes = min(page_budget_bytes, PAGE_MAX_BYTES)
        self.page_items = min(page_items, PAGE_MAX_ITEMS)
        # Credential / session state (synthetic credentials only in tests).
        self.credential_id: str | None = identity.credential_id
        self.session_id: str | None = None
        self.seq = 0
        self.last_hub_seq = int(identity.last_hub_seq)
        self.protocol_version = self.protocol_versions[0]
        self._pending_hub_seq: int | None = None
        self.revocation_epoch = 0
        self.last_revision = 0
        self.last_heartbeat_at: int | None = None
        self.last_good_at: int | None = None
        self._phase = "unenrolled"
        self._transport_down = False
        self._retry_after_s: int | None = None
        self._suspect = False
        self._cancelled: set[str] = set()
        self._answered: set[str] = set()
        self._sections: dict[str, Any] = {}
        self._limit_attempt = 0
        self._rng = random.Random(int(identity.node_key[:16], 16))
        self._hello_done = False
        self.limits: dict[str, int] = dict(ACK_LIMITS)

    # -- status / state machine -----------------------------------------
    @property
    def node_key(self) -> str:
        return self.identity.node_key

    def effective_state(self, now: int | None = None) -> str:
        now = int(self.clock.now()) if now is None else now
        if self._phase in ("revoked", "incompatible", "unenrolled"):
            return self._phase
        if self._transport_down:
            return "unreachable"
        if self._phase == "enrolling" or self.last_heartbeat_at is None:
            return "enrolling"
        age = max(0, now - self.last_heartbeat_at)
        if age > UNREACHABLE_AFTER_S:
            return "unreachable"
        if age > STALE_AFTER_S:
            return "stale"
        return "connected"

    def status(self) -> NodeStatus:
        now = int(self.clock.now())
        return NodeStatus(
            node_key=self.node_key,
            state=self.effective_state(now),
            session_id=self.session_id,
            last_heartbeat_at=self.last_heartbeat_at,
            last_good_at=self.last_good_at,
            hub_id=self.hub_id,
            hub_fingerprint=self.hub_fingerprint,
            last_hub_seq=self.last_hub_seq,
            revocation_epoch=self.revocation_epoch,
            suspect=self._suspect,
            allowlist=self.allowlist.to_dict(),
            retry_after_s=self._retry_after_s,
        )

    # -- signing ---------------------------------------------------------
    def _sign_headers(
        self,
        method: str,
        path: str,
        body: bytes,
        *,
        session_id: str,
        seq: int,
    ) -> dict[str, str]:
        if self.credential_id is None:
            raise FederationError("E_AUTH_DENIED", "node has no credential; join first")
        now = int(self.clock.now())
        nonce = secrets.token_hex(16)
        body_hash = canonical.body_sha256_hex(body)
        canonical_str = canonical.canonical_node_string(
            method=method,
            path=path,
            ts=now,
            nonce=nonce,
            body_sha256=body_hash,
            node_key=self.node_key,
            key_id=self.credential_id,
            session_id=session_id,
            seq=seq,
        )
        sig = self.identity.keypair.sign(canonical_str)
        auth = canonical.build_auth_header(
            credential_id=self.credential_id,
            node_key=self.node_key,
            session_id=session_id,
            ts=now,
            nonce=nonce,
            seq=seq,
            sig=sig,
        )
        return {
            canonical.AUTH_HEADER: auth,
            canonical.BODY_HASH_HEADER: body_hash,
            canonical.PROTOCOL_HEADER: PROTOCOL_VERSION,
            "Content-Type": canonical.CONTENT_TYPE,
        }

    def _next_seq(self) -> int:
        self.seq += 1
        return self.seq

    def _send(
        self, method: str, path: str, headers: Mapping[str, str], body: bytes
    ) -> HttpResponse:
        if self.transport is None:
            raise FederationError("E_TRANSPORT_UNAVAILABLE", "no transport configured")
        try:
            response = self.transport.send(method, path, headers, body)
        except FederationError:
            self._transport_down = True
            raise
        except Exception as exc:
            self._transport_down = True
            raise FederationError(
                "E_TRANSPORT_UNAVAILABLE", f"transport error: {type(exc).__name__}"
            ) from exc
        return response

    def _verify_hub_response(
        self,
        response: HttpResponse,
        *,
        method: str,
        path: str,
        request_session: str,
        allow_new_session: bool = False,
        expected_node_key: str | None = None,
        expected_protocol: str | None = None,
    ) -> dict[str, Any] | None:
        self._pending_hub_seq = None
        sig_header = canonical.header_get(response.headers, canonical.HUB_SIG_HEADER)
        parsed = canonical.parse_hub_sig_header(sig_header)
        if parsed is None:
            raise FederationError("E_AUTH_DENIED", "missing or malformed Hub signature header")
        body_obj: dict[str, Any] | None = None
        if response.body:
            try:
                loaded = json.loads(response.body.decode("utf-8"))
            except Exception as exc:
                raise FederationError("E_SCHEMA_MISMATCH", "Hub response is not JSON") from exc
            if not isinstance(loaded, dict):
                raise FederationError("E_SCHEMA_MISMATCH", "Hub response must be a JSON object")
            body_obj = loaded
        expected_sid = request_session
        if (
            allow_new_session
            and response.status == 200
            and body_obj is not None
            and body_obj.get("type") == "hello_ack"
        ):
            new_sid = body_obj.get("session_id")
            if isinstance(new_sid, str):
                expected_sid = new_sid
        expected_nk = expected_node_key or self.node_key
        if parsed.node_key != expected_nk:
            raise FederationError("E_AUTH_DENIED", "Hub signature node_key mismatch")
        if self.hub_id is not None and parsed.hub_id != self.hub_id:
            raise FederationError("E_AUTH_DENIED", "Hub signature hub_id mismatch")
        if parsed.session_id != expected_sid:
            raise FederationError("E_AUTH_DENIED", "Hub signature session_id mismatch")
        protocol = canonical.header_get(response.headers, canonical.PROTOCOL_HEADER)
        want_protocol = (
            expected_protocol if expected_protocol is not None else self.protocol_version
        )
        if want_protocol == "*":
            if protocol not in VALID_PROTOCOL_VERSIONS:
                raise FederationError(
                    "E_PROTOCOL_VERSION_MISMATCH",
                    f"Hub PROTOCOL_VERSION {protocol!r} is not supported",
                )
        elif protocol is None or protocol != want_protocol:
            raised = (
                "E_PROTOCOL_UNSUPPORTED"
                if protocol not in VALID_PROTOCOL_VERSIONS
                else "E_PROTOCOL_VERSION_MISMATCH"
            )
            raise FederationError(
                raised,
                f"Hub PROTOCOL_VERSION {protocol!r} does not match negotiated {want_protocol!r}",
            )
        body_hash = canonical.body_sha256_hex(response.body)
        candidate_key = self.hub_public_key
        if candidate_key is None and allow_new_session:
            # First join_ack bootstraps the pinned Hub key from the signed body after
            # checking the out-of-band pinned fingerprint.  Error bodies are unsigned
            # for this purpose (no privileged content) and are surfaced to the caller.
            if body_obj is not None and body_obj.get("type") == "join_ack":
                maybe_key = body_obj.get("hub_public_key")
                if not isinstance(maybe_key, str):
                    raise FederationError("E_HUB_FINGERPRINT_MISMATCH", "join_ack lacks hub key")
                try:
                    body_fp = fingerprint_public_key(maybe_key)
                except ValueError as exc:
                    raise FederationError(
                        "E_HUB_FINGERPRINT_MISMATCH", "join_ack hub key is malformed"
                    ) from exc
                if self.hub_fingerprint is None or body_fp != self.hub_fingerprint:
                    raise FederationError(
                        "E_HUB_FINGERPRINT_MISMATCH",
                        "join_ack hub key does not match pinned fingerprint",
                    )
                candidate_key = maybe_key
            elif (
                body_obj is not None and body_obj.get("type") == "error" and response.status >= 400
            ):
                try:
                    validate_message(body_obj, direction="hub_to_node")
                except FederationError:
                    raise FederationError("E_AUTH_DENIED", "unsigned Hub error body") from None
                return body_obj
        if candidate_key is None:
            raise FederationError("E_AUTH_DENIED", "hub public key is not pinned")
        canonical_str = canonical.canonical_hub_string(
            status=response.status,
            method=method,
            path=path,
            node_key=expected_nk,
            session_id=expected_sid,
            protocol_version=protocol,
            hub_seq=parsed.hub_seq,
            body_sha256=body_hash,
            hub_id=parsed.hub_id,
        )
        if not verify_signature(candidate_key, canonical_str, parsed.sig):
            raise FederationError("E_AUTH_DENIED", "Hub response signature verification failed")
        if parsed.hub_seq <= self.last_hub_seq:
            raise FederationError(
                "E_REPLAY", f"Hub hub_seq did not advance ({parsed.hub_seq} <= {self.last_hub_seq})"
            )
        self._pending_hub_seq = parsed.hub_seq
        self._transport_down = False
        if response.status == 204:
            if response.body:
                raise FederationError("E_SCHEMA_MISMATCH", "204 response must be bodyless")
            return None
        assert body_obj is not None
        return body_obj

    def _commit_hub_seq(self) -> None:
        """Persist the accepted response's hub_seq only after full acceptance."""
        seq = self._pending_hub_seq
        self._pending_hub_seq = None
        if seq is None or seq <= self.last_hub_seq:
            return
        self.last_hub_seq = int(seq)
        self.identity = self.identity.with_last_hub_seq(self.last_hub_seq)
        if self.identity_path is not None:
            self.identity.save(self.identity_path)
        self._transport_down = False
        self._retry_after_s = None

    def _require_not_terminal(self) -> None:
        if self._phase == "revoked":
            raise FederationError("E_REVOKED", "node is revoked")
        if self._phase == "incompatible":
            raise FederationError("E_PROTOCOL_UNSUPPORTED", "node is incompatible")

    def _handle_error_response(
        self, response: HttpResponse, body_obj: dict[str, Any] | None
    ) -> FederationError:
        if body_obj is None or body_obj.get("type") != "error":
            return FederationError(
                "E_SCHEMA_MISMATCH", f"HTTP {response.status} without error message"
            )
        if self._pending_hub_seq is None:
            # Only the unverified first-enrollment error path reaches this without a
            # pending hub_seq; it carries no privileged content.
            pass
        else:
            validate_message(body_obj, direction="hub_to_node")
            self._commit_hub_seq()
        code = str(body_obj.get("code", "E_INTERNAL"))
        if code not in ERROR_CODES:
            code = "E_INTERNAL"
        err = FederationError(
            code,
            str(body_obj.get("reason", code)),
            retry_after_s=body_obj.get("retry_after_s")
            if isinstance(body_obj.get("retry_after_s"), int)
            else None,
            status=response.status,
        )
        self._retry_after_s = err.retry_after_s
        if code == "E_RATE_LIMITED":
            self._limit_attempt += 1
        if code in ("E_REVOKED", "E_INVITE_INVALID", "E_INVITE_USED", "E_INVITE_EXPIRED"):
            if code == "E_REVOKED":
                self._phase = "revoked"
                self.session_id = None
        if code == "E_SESSION_UNKNOWN":
            # Drop the dead session; callers re-hello only after reconnect backoff.
            self.session_id = None
            self.seq = 0
        if code in ("E_PROTOCOL_UNSUPPORTED", "E_PROTOCOL_VERSION_MISMATCH"):
            self._phase = "incompatible"
            self.session_id = None
        return err

    # -- backoff ---------------------------------------------------------
    def reconnect_backoff(self, attempt: int) -> float:
        """Exponential backoff 1s doubling to 60s cap with seeded full jitter."""
        exp = max(0, min(int(attempt), 16))
        base = min(float(BACKOFF_CAP_S), float(BACKOFF_BASE_S * (2**exp)))
        return float(self._rng.uniform(0.0, base))

    def next_backoff(self, attempt: int, *, auth_failure: bool = False) -> float:
        if auth_failure:
            return float(AUTH_FAILURE_BACKOFF_S)
        return self.reconnect_backoff(attempt)

    def record_auth_failure(self) -> None:
        self._retry_after_s = AUTH_FAILURE_BACKOFF_S

    # -- join ------------------------------------------------------------
    def _in_range(self, version: str) -> bool:
        if version not in VALID_PROTOCOL_VERSIONS:
            return False
        low = VALID_PROTOCOL_VERSIONS.index(self.protocol_versions[0])
        high = VALID_PROTOCOL_VERSIONS.index(self.protocol_versions[1])
        return low <= VALID_PROTOCOL_VERSIONS.index(version) <= high

    def enroll(
        self,
        invite: str | Mapping[str, Any],
        *,
        transport: Transport | None = None,
        attributes: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        if transport is not None:
            self.transport = transport
        if isinstance(invite, Mapping):
            token = str(invite["invite_token"])
            invite_fp = invite.get("hub_fingerprint")
        else:
            token = str(invite)
            invite_fp = self.hub_fingerprint
        if (
            self.hub_fingerprint is not None
            and invite_fp is not None
            and invite_fp != self.hub_fingerprint
        ):
            raise FederationError(
                "E_HUB_FINGERPRINT_MISMATCH",
                "invite hub_fingerprint does not match pinned fingerprint",
            )
        fp = self.hub_fingerprint or invite_fp
        if fp is None:
            raise FederationError(
                "E_HUB_FINGERPRINT_MISMATCH", "hub fingerprint must be pinned before join"
            )
        token_hash = hashlib.sha256(token.encode("ascii")).hexdigest()
        now = int(self.clock.now())
        nonce = secrets.token_hex(16)
        public_key = self.identity.keypair.public_b64
        canonical_str = canonical.canonical_join_string(
            invite_token_hash=token_hash,
            hub_fingerprint=fp,
            node_key=self.node_key,
            home_rel=self.identity.home_rel,
            public_key=public_key,
            ts=now,
            nonce=nonce,
            last_hub_seq=self.last_hub_seq,
        )
        proof = self.identity.keypair.sign(canonical_str)
        attrs = dict(attributes or {})
        attrs.setdefault("hostname", self.identity.hostname)
        attrs.setdefault("hermes_version", "synthetic")
        attrs.setdefault("fleetwatch_version", __version__)
        body_obj = {
            "type": "join",
            "invite_token": token,
            "hub_fingerprint": fp,
            "protocol_versions": list(self.protocol_versions),
            "node_key": self.node_key,
            "home_rel": self.identity.home_rel,
            "public_key": public_key,
            "attributes": attrs,
            "ts": now,
            "nonce": nonce,
            "last_hub_seq": self.last_hub_seq,
            "proof": proof,
        }
        body = encode_json(body_obj)
        headers = {
            canonical.BODY_HASH_HEADER: canonical.body_sha256_hex(body),
            canonical.PROTOCOL_HEADER: self.protocol_versions[0],
            "Content-Type": canonical.CONTENT_TYPE,
        }
        response = self._send("POST", "/v1/join", headers, body)
        body_resp = self._verify_hub_response(
            response,
            method="POST",
            path="/v1/join",
            request_session="-",
            allow_new_session=True,
            expected_protocol="*",
        )
        if response.status != 200 or body_resp is None or body_resp.get("type") != "join_ack":
            raise self._handle_error_response(response, body_resp)
        validate_message(body_resp, direction="hub_to_node")
        if body_resp.get("hub_fingerprint") != fp:
            raise FederationError("E_HUB_FINGERPRINT_MISMATCH", "join_ack fingerprint mismatch")
        selected = body_resp.get("protocol_version")
        if selected not in VALID_PROTOCOL_VERSIONS or not self._in_range(str(selected)):
            raise FederationError(
                "E_PROTOCOL_VERSION_MISMATCH", "join_ack selected version outside node range"
            )
        ack_header = canonical.header_get(response.headers, canonical.PROTOCOL_HEADER)
        if ack_header != selected:
            raise FederationError(
                "E_PROTOCOL_VERSION_MISMATCH", "join_ack header/body version mismatch"
            )
        ack_versions = body_resp.get("protocol_versions")
        if ack_versions is not None:
            hub_range = protocol_range(ack_versions, "join_ack.protocol_versions")
            if highest_common(self.protocol_versions, hub_range) != selected:
                raise FederationError(
                    "E_PROTOCOL_VERSION_MISMATCH",
                    "join_ack version is not the highest common",
                )
        if fingerprint_public_key(body_resp["hub_public_key"]) != body_resp["hub_fingerprint"]:
            raise FederationError(
                "E_HUB_FINGERPRINT_MISMATCH", "hub public key/fingerprint mismatch"
            )
        self._commit_hub_seq()
        self.credential_id = body_resp["credential_id"]
        self.hub_id = body_resp["hub_id"]
        self.hub_public_key = body_resp["hub_public_key"]
        self.hub_fingerprint = body_resp["hub_fingerprint"]
        self.protocol_version = str(body_resp["protocol_version"])
        self._phase = "enrolling"
        self.identity = replace(
            self.identity,
            credential_id=self.credential_id,
            hub_id=self.hub_id,
            hub_public_key=self.hub_public_key,
            hub_fingerprint=self.hub_fingerprint,
            last_hub_seq=max(self.last_hub_seq, int(self.identity.last_hub_seq)),
        )
        if self.identity_path is not None:
            self.identity.save(self.identity_path)
        return body_resp

    # -- hello / heartbeat ----------------------------------------------
    def hello(self, *, transport: Transport | None = None) -> dict[str, Any]:
        if transport is not None:
            self.transport = transport
        self._require_not_terminal()
        if self.credential_id is None:
            raise FederationError("E_AUTH_DENIED", "node has no credential; join first")
        body_obj = {
            "type": "hello",
            "protocol_versions": list(self.protocol_versions),
            "schema_version": 1,
            "node_key": self.node_key,
            "node_key_scope": {
                "node_key": self.node_key,
                "home_rel": self.identity.home_rel,
            },
            "home_rel": self.identity.home_rel,
            "hostname": self.identity.hostname,
            "hermes_version": "synthetic",
            "fleetwatch_version": __version__,
            "capabilities": self.allowlist.capabilities(),
            "last_hub_seq": self.last_hub_seq,
        }
        body = encode_json(body_obj)
        headers = self._sign_headers("POST", "/v1/hello", body, session_id="-", seq=1)
        response = self._send("POST", "/v1/hello", headers, body)
        body_resp = self._verify_hub_response(
            response,
            method="POST",
            path="/v1/hello",
            request_session="-",
            allow_new_session=True,
            expected_protocol="*",
        )
        if response.status != 200 or body_resp is None or body_resp.get("type") != "hello_ack":
            raise self._handle_error_response(response, body_resp)
        validate_message(body_resp, direction="hub_to_node")
        if body_resp.get("hub_fingerprint") != self.hub_fingerprint:
            raise FederationError("E_HUB_FINGERPRINT_MISMATCH", "hub fingerprint mismatch")
        selected = body_resp.get("protocol_version")
        if selected not in VALID_PROTOCOL_VERSIONS or not self._in_range(str(selected)):
            raise FederationError(
                "E_PROTOCOL_VERSION_MISMATCH", "hello_ack selected version outside node range"
            )
        hello_header = canonical.header_get(response.headers, canonical.PROTOCOL_HEADER)
        if hello_header != selected:
            raise FederationError(
                "E_PROTOCOL_VERSION_MISMATCH", "hello_ack header/body version mismatch"
            )
        ack_versions = body_resp.get("protocol_versions")
        if ack_versions is not None:
            hub_range = protocol_range(ack_versions, "hello_ack.protocol_versions")
            if highest_common(self.protocol_versions, hub_range) != selected:
                raise FederationError(
                    "E_PROTOCOL_VERSION_MISMATCH",
                    "hello_ack version is not the highest common",
                )
        if self._hello_done and selected != self.protocol_version:
            raise FederationError(
                "E_PROTOCOL_VERSION_MISMATCH", "live session protocol version changed"
            )
        if fingerprint_public_key(body_resp["hub_public_key"]) != body_resp["hub_fingerprint"]:
            raise FederationError(
                "E_HUB_FINGERPRINT_MISMATCH", "hub public key/fingerprint mismatch"
            )
        if self.hub_public_key is not None and body_resp["hub_public_key"] != self.hub_public_key:
            raise FederationError("E_HUB_FINGERPRINT_MISMATCH", "hub public key changed")
        if self.hub_id is not None and body_resp.get("hub_id") != self.hub_id:
            raise FederationError("E_AUTH_DENIED", "hub_id mismatch")
        self._commit_hub_seq()
        self.protocol_version = str(body_resp["protocol_version"])
        self.session_id = body_resp["session_id"]
        self.seq = 1
        self._hello_done = True
        if isinstance(body_resp.get("limits"), dict):
            self.limits.update(body_resp["limits"])
        return body_resp

    def heartbeat(self, *, transport: Transport | None = None) -> dict[str, Any]:
        if transport is not None:
            self.transport = transport
        self._require_not_terminal()
        if self.credential_id is None or self.session_id is None:
            raise FederationError("E_SESSION_UNKNOWN", "no active session; hello first")
        now = int(self.clock.now())
        body_obj = {
            "type": "heartbeat",
            "session_id": self.session_id,
            "node_time": now,
            "last_revision": self.last_revision,
            "collector_role": "node-client",
            "state_summary": {
                "state": self.effective_state(),
                "allowlist": self.allowlist.to_dict(),
            },
            "last_hub_seq": self.last_hub_seq,
        }
        body = encode_json(body_obj)
        seq = self._next_seq()
        headers = self._sign_headers(
            "POST", "/v1/heartbeat", body, session_id=self.session_id, seq=seq
        )
        response = self._send("POST", "/v1/heartbeat", headers, body)
        body_resp = self._verify_hub_response(
            response,
            method="POST",
            path="/v1/heartbeat",
            request_session=self.session_id,
        )
        if response.status != 200 or body_resp is None or body_resp.get("type") != "heartbeat_ack":
            raise self._handle_error_response(response, body_resp)
        validate_message(body_resp, direction="hub_to_node")
        self._commit_hub_seq()
        self.last_heartbeat_at = now
        self.last_good_at = now
        self.revocation_epoch = int(body_resp.get("revocation_epoch", self.revocation_epoch))
        self._phase = "connected"
        return body_resp

    # -- poll ------------------------------------------------------------
    def poll(
        self,
        wait_s: int = 25,
        *,
        transport: Transport | None = None,
        auto_respond: bool = True,
    ) -> dict[str, Any] | None:
        if transport is not None:
            self.transport = transport
        self._require_not_terminal()
        if self.credential_id is None or self.session_id is None:
            raise FederationError("E_SESSION_UNKNOWN", "no active session; hello first")
        path = f"/v1/poll?wait_s={int(wait_s)}"
        seq = self._next_seq()
        headers = self._sign_headers("GET", path, b"", session_id=self.session_id, seq=seq)
        response = self._send("GET", path, headers, b"")
        body_resp = self._verify_hub_response(
            response,
            method="GET",
            path=path,
            request_session=self.session_id,
        )
        if response.status == 204:
            self._commit_hub_seq()
            return None
        if body_resp is None:
            raise FederationError("E_SCHEMA_MISMATCH", "poll response without body")
        if response.status != 200:
            raise self._handle_error_response(response, body_resp)
        if body_resp.get("type") == "error":
            raise self._handle_error_response(response, body_resp)
        validate_message(body_resp, direction="hub_to_node")
        self._commit_hub_seq()
        mtype = body_resp["type"]
        if mtype == "revocation_notice":
            self._phase = "revoked"
            self.revocation_epoch = int(body_resp.get("revocation_epoch", self.revocation_epoch))
            return body_resp
        if mtype == "cancel":
            request_id = str(body_resp["request_id"])
            self._cancelled.add(request_id)
            return body_resp
        if mtype == "request":
            if auto_respond:
                self._respond_to_request(body_resp)
            return body_resp
        return body_resp

    # -- snapshots -------------------------------------------------------
    def send_snapshot(
        self,
        sections: Mapping[str, Any],
        *,
        revision: int | None = None,
        read_at: int | None = None,
        transport: Transport | None = None,
        degrade_on_oversize: bool = False,
    ) -> dict[str, Any]:
        if transport is not None:
            self.transport = transport
        self._require_not_terminal()
        if self.credential_id is None or self.session_id is None:
            raise FederationError("E_SESSION_UNKNOWN", "no active session; hello first")
        if revision is not None:
            self.last_revision = int(revision)
        else:
            self.last_revision += 1
        now = int(self.clock.now())
        redacted = redact_obj(strip_full_text(dict(sections)))
        body_obj = {
            "type": "snapshot",
            "session_id": self.session_id,
            "revision": self.last_revision,
            "read_at": now if read_at is None else read_at,
            "sections": redacted,
        }
        body = encode_json(body_obj)
        if len(body) > SNAPSHOT_MAX_BYTES:
            if not degrade_on_oversize:
                raise FederationError("E_BODY_TOO_LARGE", "snapshot exceeds 64 KiB")
            for minimal in (False, True):
                redacted = _degrade_snapshot_sections(redacted, minimal=minimal)
                body_obj["sections"] = redacted
                body = encode_json(body_obj)
                if len(body) <= SNAPSHOT_MAX_BYTES:
                    break
            else:
                # Last resort: keep a single coded marker well under the bound.
                redacted = {
                    "_truncated": {
                        "state": "unknown",
                        "code": _TRUNCATION_CODE,
                        "reason": "snapshot exceeded 64 KiB and was degraded",
                        "value": None,
                        "truncated": True,
                        "truncation_code": _TRUNCATION_CODE,
                        "summary_only": True,
                    }
                }
                body_obj["sections"] = redacted
                body = encode_json(body_obj)
        seq = self._next_seq()
        headers = self._sign_headers(
            "POST", "/v1/messages", body, session_id=self.session_id, seq=seq
        )
        response = self._send("POST", "/v1/messages", headers, body)
        body_resp = self._verify_hub_response(
            response,
            method="POST",
            path="/v1/messages",
            request_session=self.session_id,
        )
        if response.status >= 400 or (body_resp is not None and body_resp.get("type") == "error"):
            raise self._handle_error_response(response, body_resp)
        if body_resp is None or body_resp.get("type") != "snapshot_ack":
            raise FederationError("E_SCHEMA_MISMATCH", "expected snapshot_ack")
        validate_message(body_resp, direction="hub_to_node")
        self._commit_hub_seq()
        if body_resp.get("accepted"):
            self._sections = redacted
        return body_resp

    def send_delta(
        self,
        *,
        base_revision: int,
        revision: int,
        sections: Mapping[str, Any],
        removed: list[str] | None = None,
        read_at: int | None = None,
        transport: Transport | None = None,
    ) -> dict[str, Any]:
        if transport is not None:
            self.transport = transport
        self._require_not_terminal()
        if self.credential_id is None or self.session_id is None:
            raise FederationError("E_SESSION_UNKNOWN", "no active session; hello first")
        now = int(self.clock.now())
        redacted = redact_obj(strip_full_text(dict(sections)))
        body_obj = {
            "type": "snapshot_delta",
            "session_id": self.session_id,
            "base_revision": int(base_revision),
            "revision": int(revision),
            "sections": redacted,
            "removed": list(removed or []),
            "read_at": now if read_at is None else read_at,
        }
        body = encode_json(body_obj)
        seq = self._next_seq()
        headers = self._sign_headers(
            "POST", "/v1/messages", body, session_id=self.session_id, seq=seq
        )
        response = self._send("POST", "/v1/messages", headers, body)
        body_resp = self._verify_hub_response(
            response,
            method="POST",
            path="/v1/messages",
            request_session=self.session_id,
        )
        if response.status >= 400 or (body_resp is not None and body_resp.get("type") == "error"):
            raise self._handle_error_response(response, body_resp)
        if body_resp is None or body_resp.get("type") != "snapshot_ack":
            raise FederationError("E_SCHEMA_MISMATCH", "expected snapshot_ack")
        validate_message(body_resp, direction="hub_to_node")
        self._commit_hub_seq()
        if body_resp.get("accepted"):
            self.last_revision = int(revision)
            merged = dict(self._sections)
            merged.update(redacted)
            for key in removed or []:
                merged.pop(key, None)
            self._sections = merged
        elif body_resp.get("request_full"):
            merged = dict(self._sections)
            merged.update(redacted)
            for key in removed or []:
                merged.pop(key, None)
            return self.send_snapshot(
                merged,
                revision=int(revision),
                read_at=read_at,
                transport=transport,
                degrade_on_oversize=True,
            )
        return body_resp

    def send_error(self, code: str, reason: str, *, request_id: str | None = None) -> None:
        self._require_not_terminal()
        if self.credential_id is None or self.session_id is None:
            raise FederationError("E_SESSION_UNKNOWN", "no active session; hello first")
        body_obj = error_payload(code, reason, request_id=request_id)
        body = encode_json(body_obj)
        seq = self._next_seq()
        headers = self._sign_headers(
            "POST", "/v1/messages", body, session_id=self.session_id, seq=seq
        )
        response = self._send("POST", "/v1/messages", headers, body)
        body_resp = self._verify_hub_response(
            response,
            method="POST",
            path="/v1/messages",
            request_session=self.session_id,
        )
        if response.status >= 400 or (body_resp is not None and body_resp.get("type") == "error"):
            raise self._handle_error_response(response, body_resp)
        self._commit_hub_seq()

    # -- on-demand requests ---------------------------------------------
    def _respond_to_request(self, request_msg: dict[str, Any]) -> None:
        request_id = str(request_msg["request_id"])
        if request_id in self._cancelled:
            return
        if request_id in self._answered:
            return
        kind = str(request_msg["kind"])
        if kind in V11_REQUEST_KINDS and self.protocol_version != "1.1":
            self._send_response(
                request_id,
                state="unknown",
                code="E_REQUEST_UNKNOWN",
                reason="request kind is not valid on a 1.0 session",
                value=None,
                read_at=_iso(self.clock.now()),
                next_cursor=None,
                has_more=False,
                truncated=False,
            )
            return
        raw_params = request_msg.get("params")
        params: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}
        raw_page = request_msg.get("page")
        page: dict[str, Any] = raw_page if isinstance(raw_page, dict) else {}
        budget = int(request_msg.get("budget_bytes", self.page_budget_bytes))
        budget = max(1, min(budget, PAGE_MAX_BYTES))
        allowed, why = self.allowlist.check(kind, params)
        if not allowed:
            self._send_response(
                request_id,
                state="unknown",
                code="E_ALLOWLIST_DENIED",
                reason=why,
                value=None,
                read_at=_iso(self.clock.now()),
                next_cursor=None,
                has_more=False,
                truncated=False,
            )
            return
        if self.request_handler is None:
            self._send_response(
                request_id,
                state="unknown",
                code="E_NOT_FOUND",
                reason="node has no reader for this request",
                value=None,
                read_at=_iso(self.clock.now()),
                next_cursor=None,
                has_more=False,
                truncated=False,
            )
            return
        try:
            raw = self.request_handler(kind, params, page)
        except FederationError as exc:
            self._send_response(
                request_id,
                state="unknown",
                code=exc.code,
                reason=exc.reason,
                value=None,
                read_at=_iso(self.clock.now()),
                next_cursor=None,
                has_more=False,
                truncated=False,
            )
            return
        except Exception as exc:
            self._send_response(
                request_id,
                state="unknown",
                code="E_INTERNAL",
                reason=f"handler error: {type(exc).__name__}",
                value=None,
                read_at=_iso(self.clock.now()),
                next_cursor=None,
                has_more=False,
                truncated=False,
            )
            return
        redacted = redact_obj(raw)
        state = "ok"
        code: str | None = None
        reason = "read succeeded"
        value: Any = redacted
        meta: dict[str, Any] = redacted if isinstance(redacted, dict) else {}
        has_more = False
        truncated = False
        next_cursor: str | None = None
        handler_paged = False
        stop_evidence: dict[str, Any] | None = None
        worker_state: str | None = None
        if isinstance(redacted, dict):
            # Accept either a bare payload or an existing FleetWatch envelope
            # ({"schema_version":..,"state":..,"value":..}); response carries the fields
            # at top level per contract §3.
            if "value" in redacted and ("state" in redacted or "schema_version" in redacted):
                value = redacted.get("value")
            state = str(redacted.get("state", "ok"))
            raw_code = redacted.get("code")
            code = str(raw_code) if isinstance(raw_code, str) else None
            reason = str(redacted.get("reason", "read succeeded"))
            if isinstance(redacted.get("stop_evidence"), dict):
                stop_evidence = dict(redacted["stop_evidence"])
            if isinstance(redacted.get("worker_state"), str):
                worker_state = str(redacted["worker_state"])
            # A handler that owns paging (e.g. the real node read API) publishes the
            # opaque continuation cursor explicitly; honour it instead of re-slicing a
            # ``rows``/``items`` list a second time.
            if "next_cursor" in redacted or "has_more" in redacted:
                handler_paged = True
                raw_next = redacted.get("next_cursor")
                next_cursor = raw_next if isinstance(raw_next, str) and raw_next else None
                has_more = bool(redacted.get("has_more", False))
                truncated = bool(redacted.get("truncated", False))
        if state == "stopped":
            if self.protocol_version != "1.1" or not stop_evidence:
                state, code, reason, value, next_cursor = (
                    "unknown",
                    "E_SCHEMA_MISMATCH",
                    "stopped requires v1.1 durable evidence",
                    None,
                    None,
                )
                has_more = False
                stop_evidence = None
                worker_state = None
        if state not in ("ok", "stale", "unreachable", "empty", "unknown", "stopped"):
            state = "ok"
        if state == "empty":
            code = None
        if state == "unknown":
            if code is None:
                code = "E_NOT_FOUND"
            value = None
        # Paging / budget for list-shaped values.  Leave room for the response envelope
        # so the full POST body stays within the 256 KiB request/page cap.
        value_budget = max(1, budget - 1024)
        cursor_value = page.get("cursor")
        limit = int(page.get("limit", 50))
        limit = max(1, min(limit, self.page_items, PAGE_MAX_ITEMS))
        if isinstance(value, list) and not handler_paged:
            value = {"rows": list(value)}
        list_key: str | None = None
        if isinstance(value, dict) and not handler_paged:
            for candidate_key in ("rows", "items"):
                if isinstance(value.get(candidate_key), list):
                    list_key = candidate_key
                    break
        if isinstance(value, dict) and list_key is not None:
            rows = list(value[list_key])
            try:
                offset = int(cursor_value) if cursor_value is not None else 0
            except (TypeError, ValueError):
                offset = 0
            if offset < 0:
                offset = 0
            total = len(rows)
            selected = rows[offset : offset + limit]
            trimmed = False
            while selected and len(encode_json({list_key: selected})) > value_budget:
                selected = selected[:-1]
                trimmed = True
            if not selected and offset < total:
                # Even one row exceeds budget: clip it deterministically and advance.
                clipped_row, was_clipped = _clip_to_budget(
                    rows[offset], max(64, value_budget - 128)
                )
                selected = [clipped_row]
                trimmed = trimmed or was_clipped
            next_offset = offset + len(selected)
            has_more = next_offset < total
            next_cursor = str(next_offset) if has_more else None
            truncated = trimmed or has_more
            paged_value: dict[str, Any] = {
                list_key: selected,
                "total": total,
                "offset": offset,
                "limit": limit,
            }
            for extra_key in ("tier", "revision"):
                if extra_key not in paged_value and extra_key in meta:
                    paged_value[extra_key] = meta[extra_key]
            value = paged_value
        elif value is not None and len(encode_json(value)) > value_budget:
            # Oversized scalar/detail: clip string fields deterministically.
            value, clipped = _clip_to_budget(value, value_budget)
            truncated = clipped
        self._send_response(
            request_id,
            state=state,
            code=code,
            reason=reason,
            value=value,
            read_at=_iso(self.clock.now()),
            next_cursor=next_cursor,
            has_more=has_more,
            truncated=truncated,
            stop_evidence=stop_evidence,
            worker_state=worker_state,
        )

    def _send_response(
        self,
        request_id: str,
        *,
        state: str,
        code: str | None,
        reason: str,
        value: Any,
        read_at: str | None,
        next_cursor: str | None,
        has_more: bool,
        truncated: bool,
        redaction: str = "core.redact",
        stop_evidence: dict[str, Any] | None = None,
        worker_state: str | None = None,
    ) -> dict[str, Any]:
        self._require_not_terminal()
        if self.credential_id is None or self.session_id is None:
            raise FederationError("E_SESSION_UNKNOWN", "no active session")
        redacted_value = redact_obj(value) if value is not None else None
        size = len(encode_json(redacted_value)) if redacted_value is not None else 0
        body_obj = {
            "type": "response",
            "request_id": request_id,
            "state": state,
            "code": code,
            "reason": reason,
            "value": redacted_value,
            "read_at": read_at,
            "next_cursor": next_cursor,
            "has_more": has_more,
            "truncated": truncated,
            "redaction": redaction,
            "bytes": size,
        }
        if stop_evidence is not None:
            body_obj["stop_evidence"] = stop_evidence
        if worker_state is not None:
            body_obj["worker_state"] = worker_state
        body = encode_json(body_obj)
        seq = self._next_seq()
        headers = self._sign_headers(
            "POST", "/v1/messages", body, session_id=self.session_id, seq=seq
        )
        response = self._send("POST", "/v1/messages", headers, body)
        body_resp = self._verify_hub_response(
            response,
            method="POST",
            path="/v1/messages",
            request_session=self.session_id,
        )
        if response.status >= 400 or (body_resp is not None and body_resp.get("type") == "error"):
            raise self._handle_error_response(response, body_resp)
        self._commit_hub_seq()
        self._answered.add(request_id)
        return {"ok": True, "bytes": len(body)}

    # -- synthetic helpers ----------------------------------------------
    def status_dict(self) -> dict[str, Any]:
        st = self.status()
        return {
            "node_key": st.node_key,
            "state": st.state,
            "session_id": st.session_id,
            "last_heartbeat_at": st.last_heartbeat_at,
            "last_good_at": st.last_good_at,
            "hub_id": st.hub_id,
            "hub_fingerprint": st.hub_fingerprint,
            "last_hub_seq": st.last_hub_seq,
            "revocation_epoch": st.revocation_epoch,
            "suspect": st.suspect,
            "allowlist": st.allowlist,
            "retry_after_s": st.retry_after_s,
        }


def _clip_to_budget(value: Any, budget: int) -> tuple[Any, bool]:
    """Deterministically trim oversized values to fit the byte budget."""
    if isinstance(value, str):
        # Binary search the largest prefix that fits.
        encoded = encode_json(value)
        if len(encoded) <= budget:
            return value, False
        lo, hi = 0, len(value)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if len(encode_json(value[:mid])) <= budget:
                lo = mid
            else:
                hi = mid - 1
        return value[:lo], True
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key in sorted(value):
            candidate = dict(out)
            candidate[key] = value[key]
            if len(encode_json(candidate)) <= budget:
                out = candidate
            else:
                clipped_val, _ = _clip_to_budget(
                    value[key], max(16, budget - len(encode_json(out)) - 16)
                )
                candidate = dict(out)
                candidate[key] = clipped_val
                if len(encode_json(candidate)) <= budget:
                    out = candidate
                return out, True
        return out, len(encode_json(out)) > budget or out != value
    if isinstance(value, list):
        out_list: list[Any] = []
        for item in value:
            next_list = out_list + [item]
            if len(encode_json(next_list)) <= budget:
                out_list = next_list
            else:
                return out_list, True
        return out_list, False
    return value, False


__all__ = [
    "NodeAllowlist",
    "NodeClient",
    "NodeIdentity",
    "NodeStatus",
    "synthetic_identity",
]
