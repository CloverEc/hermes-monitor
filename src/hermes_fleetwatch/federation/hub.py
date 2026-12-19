"""In-process Hub core for M5 federation protocol v1.0.

Synthetic loopback only: this module exposes ``handle(HttpRequest) -> HttpResponse`` and
never opens a socket.  Loopback HTTP (test-only) wraps it in ``loopback.py``; the manual
foreground HTTPS/mTLS listener lives in ``serve.py`` (explicit start only).
"""

from __future__ import annotations

import hmac
import json
import math
import secrets
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from . import canonical
from .clock import Clock, SystemClock
from .config import ConfigError, FederationConfig
from .consumer_auth import load_consumer_auth
from .crypto import (
    KeyPair,
    fingerprint_public_key,
    public_key_bytes,
    verify_signature,
)
from .cursor import CursorKeyring, load_keyring_file
from .cursor import issue_token as issue_cursor_token
from .cursor import verify_token as verify_cursor_token
from .errors import FederationError, error_payload
from .limits import (
    ACK_LIMITS,
    AUDIT_RETENTION_S,
    CLOCK_SKEW_S,
    CONSUMER_RATE_LIMIT,
    ENROLLING_TIMEOUT_S,
    HEARTBEAT_RATE_LIMIT,
    HELLO_RATE_LIMIT,
    HUB_CAPABILITIES,
    HUB_SEQ_BLOCK,
    INVITE_TTL_S,
    JOIN_RATE_LIMIT,
    LONG_POLL_WAIT_S,
    MAX_NODES,
    MAX_REQUEST_BODY_BYTES,
    NONCE_CACHE_S,
    PAGE_MAX_BYTES,
    PAGE_MAX_ITEMS,
    PENDING_REQUEST_QUEUE_MAX,
    PROTOCOL_VERSION,
    RATE_WINDOW_S,
    REQUEST_TTL_S,
    ROTATION_OVERLAP_S,
    SNAPSHOT_MAX_BYTES,
    SNAPSHOT_TTL_S,
    STALE_AFTER_S,
    SUPPORTED_PROTOCOL_VERSIONS,
    SUSPECT_CLEAR_S,
    SUSPECT_HELLO_WINDOW_S,
    SUSPECT_ROLLBACK_WINDOW_S,
    SUSPECT_THRESHOLD,
    UNREACHABLE_AFTER_S,
    VALID_PROTOCOL_VERSIONS,
)
from .schemas import (
    REQUEST_KINDS,
    encode_json,
    highest_common,
    kinds_for_version,
    protocol_range,
    validate_message,
)
from .store import HubStore
from .transport import HttpRequest, HttpResponse


@dataclass
class AuthContext:
    credential_id: str
    node_key: str
    session_id: str
    ts: int
    nonce: str
    seq: int
    credential: dict[str, Any]
    node: dict[str, Any]
    body_hash: str
    protocol_version: str = "1.1"


def _iso_ts(ts: int | None) -> str | None:
    if ts is None:
        return None
    import datetime as _dt

    return _dt.datetime.fromtimestamp(ts, tz=_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class HubCore:
    """Single-process Hub with SQLite state and an injectable clock/waiter."""

    def __init__(
        self,
        *,
        hub_keypair: KeyPair,
        store_path: str | Path,
        clock: Clock | None = None,
        hub_id: str | None = None,
        poll_waiter: Callable[[float], None] | None = None,
        snapshot_ttl_s: int = SNAPSHOT_TTL_S,
        max_nodes: int = MAX_NODES,
        invite_ttl_s: int = INVITE_TTL_S,
        cursor_keyring: CursorKeyring | None = None,
        protocol_versions: tuple[str, str] | None = None,
    ) -> None:
        self.clock: Clock = clock if clock is not None else SystemClock()
        self.cursor_keyring = (
            cursor_keyring if cursor_keyring is not None else CursorKeyring.generate()
        )
        self.protocol_versions: tuple[str, str] = (
            protocol_range(list(protocol_versions))
            if protocol_versions is not None
            else (SUPPORTED_PROTOCOL_VERSIONS[0], SUPPORTED_PROTOCOL_VERSIONS[-1])
        )
        self.hub_keypair = hub_keypair
        self.hub_public_key = hub_keypair.public_b64
        self.hub_fingerprint = fingerprint_public_key(self.hub_public_key)
        self.store = HubStore(store_path)
        stored_id = self.store.meta_get("hub_id")
        stored_fp = self.store.meta_get("hub_fingerprint")
        if stored_id is not None and hub_id is not None and hub_id != stored_id:
            self.store.close()
            raise ConfigError("hub_id does not match persisted Hub state")
        if stored_fp is not None and stored_fp != self.hub_fingerprint:
            self.store.close()
            raise ConfigError("hub keypair does not match persisted Hub state")
        self.hub_id = stored_id or hub_id or uuid.uuid4().hex
        if stored_id is None:
            self.store.meta_set("hub_id", self.hub_id)
        if stored_fp is None:
            self.store.meta_set("hub_fingerprint", self.hub_fingerprint)
        self.poll_waiter = poll_waiter
        self.snapshot_ttl_s = snapshot_ttl_s
        self.max_nodes = max_nodes
        self.invite_ttl_s = invite_ttl_s
        self._seq_lock = threading.RLock()
        self._poll_lock = threading.RLock()
        self._inflight_polls: set[str] = set()
        self._cancels: dict[str, list[dict[str, Any]]] = {}
        self._responses: dict[str, dict[str, Any]] = {}
        self._response_owner: dict[str, str] = {}
        self._response_order: list[str] = []
        self._response_lock = threading.RLock()

    # -- lifecycle -------------------------------------------------------
    def close(self) -> None:
        self.store.close()

    def now(self) -> int:
        return int(self.clock.now())

    @classmethod
    def from_config(
        cls,
        cfg: FederationConfig,
        *,
        hub_keypair: KeyPair,
        store_path: str | Path | None = None,
        clock: Clock | None = None,
        hub_id: str | None = None,
        poll_waiter: Callable[[float], None] | None = None,
    ) -> HubCore:
        """Hub start path: explicit config plus mode-0600 keyring/consumer auth.

        No implicit path discovery is performed: the cursor keyring file must be named
        explicitly in Hub config, and a configured consumer-auth file is validated once
        at startup (its token is not retained in the Hub process).
        """
        cfg.require_enabled()
        if not cfg.cursor_keyring_file:
            raise ConfigError(
                "$.federation.hub.cursor_keyring_file is required for Hub startup "
                "(explicit absolute path; no implicit keyring generation)"
            )
        try:
            keyring = load_keyring_file(cfg.cursor_keyring_file)
        except ValueError as exc:
            raise ConfigError(f"invalid cursor keyring: {exc}") from exc
        if cfg.consumer_auth_file:
            load_consumer_auth(cfg.consumer_auth_file)
        if store_path is None:
            if cfg.state_dir:
                state_dir = Path(cfg.state_dir)
                if not state_dir.is_dir():
                    raise ConfigError(
                        "$.federation.hub.state_dir must be an existing directory "
                        "(the Hub does not create state directories implicitly)"
                    )
                store_path = state_dir / "hub.sqlite3"
            else:
                store_path = ":memory:"
        return cls(
            hub_keypair=hub_keypair,
            store_path=store_path,
            clock=clock,
            hub_id=hub_id or cfg.hub_id or None,
            poll_waiter=poll_waiter,
            snapshot_ttl_s=cfg.snapshot_ttl_s,
            max_nodes=cfg.max_nodes,
            invite_ttl_s=cfg.invite_ttl_s,
            cursor_keyring=keyring,
            protocol_versions=cfg.protocol_versions,
        )

    # -- invites ---------------------------------------------------------
    def create_invite(
        self,
        *,
        node_key: str | None = None,
        home_rel: str | None = None,
        ttl_s: int | None = None,
        hub_fingerprint: str | None = None,
    ) -> dict[str, Any]:
        """Create a hashed, single-use invite. Plaintext token is returned once."""
        now = self.now()
        ttl = self.invite_ttl_s if ttl_s is None else int(ttl_s)
        if ttl <= 0:
            raise ValueError("invite ttl_s must be positive")
        token = secrets.token_urlsafe(32)
        token_hash = _sha256_hex(token.encode("ascii"))
        fp = hub_fingerprint or self.hub_fingerprint
        expires_at = now + ttl
        self.store.invite_create(
            invite_hash=token_hash,
            hub_fingerprint=fp,
            node_key=node_key,
            home_rel=home_rel,
            created_at=now,
            expires_at=expires_at,
        )
        self.store.audit_add(
            ts=now,
            hub_id=self.hub_id,
            event="invite_created",
            node_key=node_key,
            detail={"invite_hash_prefix": token_hash[:12], "expires_at": expires_at},
        )
        return {
            "invite_token": token,
            "invite_hash": token_hash,
            "hub_id": self.hub_id,
            "hub_public_key": self.hub_public_key,
            "hub_fingerprint": fp,
            "expires_at": expires_at,
            "node_key": node_key,
            "home_rel": home_rel,
        }

    # -- revocation / rotation / state ----------------------------------
    def revoke_credential(self, credential_id: str, reason: str = "revoked") -> int:
        now = self.now()
        cred = self.store.credential_get(credential_id)
        if cred is None:
            raise FederationError("E_NOT_FOUND", "unknown credential")
        node = self.store.node_get(cred["node_key"])
        epoch = int(node["revocation_epoch"]) + 1 if node else 1
        self.store.credential_update(
            credential_id, state="revoked", revoked_at=now, suspect_until=0
        )
        if node:
            self.store.node_update(cred["node_key"], revocation_epoch=epoch)
        self.store.session_deactivate_all(credential_id)
        self.store.audit_add(
            ts=now,
            hub_id=self.hub_id,
            event="credential_revoked",
            node_key=cred["node_key"],
            credential_id=credential_id,
            detail={"reason": reason, "revocation_epoch": epoch},
        )
        return epoch

    def revoke_node(self, node_key: str, reason: str = "revoked") -> int:
        now = self.now()
        node = self.store.node_get(node_key)
        if node is None:
            raise FederationError("E_NOT_FOUND", "unknown node")
        epoch = int(node["revocation_epoch"]) + 1
        self.store.node_update(node_key, revoked=1, revocation_epoch=epoch, incompatible=0)
        for cred in self.store.credentials_for_node(node_key):
            if cred["state"] != "revoked":
                self.store.credential_update(
                    cred["credential_id"], state="revoked", revoked_at=now, suspect_until=0
                )
        self.store.session_deactivate_for_node(node_key)
        self.store.audit_add(
            ts=now,
            hub_id=self.hub_id,
            event="node_revoked",
            node_key=node_key,
            detail={"reason": reason, "revocation_epoch": epoch},
        )
        return epoch

    def rotate_credential(
        self,
        credential_id: str,
        *,
        new_public_key: str | None = None,
        overlap_s: int = ROTATION_OVERLAP_S,
    ) -> dict[str, Any]:
        """Synthetic rotation helper (no wire rotation endpoint exists in v1.0).

        Marks the old credential retiring until ``retire_at`` and activates a new one.
        """
        now = self.now()
        old = self.store.credential_get(credential_id)
        if old is None:
            raise FederationError("E_NOT_FOUND", "unknown credential")
        if old["state"] != "active":
            raise FederationError("E_AUTH_DENIED", "only an active credential can rotate")
        if new_public_key is None:
            from .crypto import generate_keypair

            new_public_key = generate_keypair().public_b64
        public_key_bytes(new_public_key)  # validate 32 bytes
        new_id = uuid.uuid4().hex
        retire_at = now + int(overlap_s)
        self.store.credential_update(
            credential_id, state="retiring", retire_at=retire_at, suspect_until=0
        )
        self.store.credential_insert(
            credential_id=new_id,
            node_key=old["node_key"],
            public_key=new_public_key,
            created_at=now,
            rotated_from=credential_id,
        )
        self.store.audit_add(
            ts=now,
            hub_id=self.hub_id,
            event="credential_rotated",
            node_key=old["node_key"],
            credential_id=new_id,
            detail={"rotated_from": credential_id, "retire_at": retire_at},
        )
        return {
            "credential_id": new_id,
            "node_key": old["node_key"],
            "public_key": new_public_key,
            "retire_at": retire_at,
            "rotated_from": credential_id,
        }

    def clear_suspect(self, credential_id: str) -> None:
        """Owner action: clear the suspect display flag without changing credentials."""
        cred = self.store.credential_get(credential_id)
        if cred is None:
            raise FederationError("E_NOT_FOUND", "unknown credential")
        self.store.credential_update(credential_id, suspect_until=0)
        self.store.audit_add(
            ts=self.now(),
            hub_id=self.hub_id,
            event="suspect_cleared",
            node_key=cred["node_key"],
            credential_id=credential_id,
            detail={"reason": "owner_action"},
        )

    def expire_enrollments(self, now: int | None = None) -> list[str]:
        now = self.now() if now is None else now
        expired: list[str] = []
        for node in self.store.node_list():
            if node["revoked"] or node["pending_expired"] or node["last_heartbeat_at"] is not None:
                continue
            if node["hello_at"] is not None:
                continue
            enrolled = node["enrolled_at"]
            if enrolled is not None and now - int(enrolled) > ENROLLING_TIMEOUT_S:
                self.store.node_update(node["node_key"], pending_expired=1)
                self.store.credential_delete_for_node(node["node_key"])
                self.store.pending_delete_for_node(node["node_key"])
                self.store.audit_add(
                    ts=now,
                    hub_id=self.hub_id,
                    event="enrollment_timeout",
                    node_key=node["node_key"],
                    detail={"enrolled_at": enrolled, "timeout_s": ENROLLING_TIMEOUT_S},
                )
                expired.append(node["node_key"])
        return expired

    def node_status(self, node_key: str, now: int | None = None) -> dict[str, Any]:
        now = self.now() if now is None else now
        self.expire_enrollments(now)
        node = self.store.node_get(node_key)
        if node is None:
            return {
                "node_key": node_key,
                "state": "unknown",
                "last_good_at": None,
                "age_s": None,
                "revocation_epoch": 0,
                "suspect": False,
                "envelope": {"state": "unknown", "code": "E_NOT_FOUND", "reason": "unknown node"},
            }
        suspect = False
        creds = self.store.credentials_for_node(node_key)
        for cred in creds:
            if cred["suspect_until"] and int(cred["suspect_until"]) <= now:
                self.store.credential_update(cred["credential_id"], suspect_until=0)
            elif cred["suspect_until"] and int(cred["suspect_until"]) > now:
                suspect = True
        all_credentials_revoked = bool(creds) and all(cred["state"] == "revoked" for cred in creds)
        last_good = node["last_good_at"]
        envelope: dict[str, Any]
        if node["revoked"] or all_credentials_revoked:
            state = "revoked"
            envelope = {"state": "unknown", "code": "E_REVOKED", "reason": "node revoked"}
        elif node["incompatible"]:
            state = "incompatible"
            envelope = {
                "state": "unknown",
                "code": "E_PROTOCOL_UNSUPPORTED",
                "reason": "no common protocol version",
            }
        elif node["last_heartbeat_at"] is not None:
            hb = int(node["last_heartbeat_at"])
            age = max(0, now - hb)
            if age <= STALE_AFTER_S:
                state = "connected"
                envelope = {"state": "ok", "code": None, "reason": "heartbeat within stale window"}
            elif age <= UNREACHABLE_AFTER_S:
                state = "stale"
                envelope = {
                    "state": "stale",
                    "code": "E_STALE_BUDGET",
                    "reason": f"last heartbeat {age}s ago",
                }
            else:
                state = "unreachable"
                envelope = {
                    "state": "unreachable",
                    "code": "E_TRANSPORT_TIMEOUT",
                    "reason": f"last heartbeat {age}s ago",
                }
        elif node["pending_expired"]:
            state = "unreachable"
            envelope = {
                "state": "unreachable",
                "code": "E_TRANSPORT_TIMEOUT",
                "reason": "enrollment timed out; new invite required",
            }
        elif node["enrolled_at"] is not None:
            state = "enrolling"
            envelope = {
                "state": "unknown",
                "code": "E_TRANSPORT_TIMEOUT",
                "reason": "enrollment in progress",
            }
        else:
            state = "unknown"
            envelope = {"state": "unknown", "code": "E_NOT_FOUND", "reason": "no state yet"}
        age_s = None if last_good is None else max(0, now - int(last_good))
        return {
            "node_key": node_key,
            "state": state,
            "last_good_at": last_good,
            "last_good_at_iso": _iso_ts(last_good),
            "age_s": age_s,
            "revocation_epoch": int(node["revocation_epoch"]),
            "suspect": suspect,
            "envelope": envelope,
        }

    def node_snapshot(self, node_key: str, now: int | None = None) -> dict[str, Any]:
        now = self.now() if now is None else now
        snap = self.store.snapshot_get(node_key)
        if snap is None:
            return {
                "node_key": node_key,
                "state": "unknown",
                "code": "E_NOT_FOUND",
                "reason": "no snapshot received",
                "stale": False,
                "sections": {},
                "revision": None,
                "updated_at": None,
                "received_at": None,
                "age_s": None,
            }
        sections = json.loads(snap["sections"])
        received_at = int(snap["received_at"])
        age = max(0, now - received_at)
        stale = age > self.snapshot_ttl_s
        if stale:
            return {
                "node_key": node_key,
                "state": "stale",
                "code": "E_STALE_BUDGET",
                "reason": f"snapshot older than {self.snapshot_ttl_s}s",
                "stale": True,
                "sections": sections,
                "revision": int(snap["revision"]),
                "updated_at": int(snap["updated_at"]),
                "received_at": received_at,
                "age_s": age,
            }
        return {
            "node_key": node_key,
            "state": "ok",
            "code": None,
            "reason": "snapshot within TTL",
            "stale": False,
            "sections": sections,
            "revision": int(snap["revision"]),
            "updated_at": int(snap["updated_at"]),
            "received_at": received_at,
            "age_s": age,
        }

    # -- hub_seq helpers -------------------------------------------------
    def _allocate_hub_seq(self, node_key: str) -> int:
        with self._seq_lock:
            last, reserved = self.store.counter_get(self.hub_id, node_key)
            if last >= reserved:
                reserved = last + HUB_SEQ_BLOCK
                # Persist the reservation ceiling BEFORE issuing any value in it.
                self.store.counter_set(self.hub_id, node_key, last, reserved)
            last += 1
            self.store.counter_set(self.hub_id, node_key, last, reserved)
            return last

    def _detect_rollback(
        self, node_key: str, credential_id: str | None, reported: int, now: int, source: str
    ) -> int | None:
        if not isinstance(reported, int) or isinstance(reported, bool) or reported < 0:
            raise FederationError(
                "E_SCHEMA_MISMATCH", "last_hub_seq must be a non-negative integer"
            )
        with self._seq_lock:
            last, reserved = self.store.counter_get(self.hub_id, node_key)
            if reported <= last:
                return None
            ff = max(reported, last) + HUB_SEQ_BLOCK
            # Fast-forward the persisted counter and persist before issuing any response.
            # Keep any already-reserved ceiling that is above the fast-forward value.
            self.store.counter_set(self.hub_id, node_key, ff, max(ff, reserved))
        self.store.audit_add(
            ts=now,
            hub_id=self.hub_id,
            event="hub_seq_rollback_detected",
            node_key=node_key,
            credential_id=credential_id,
            detail={"reported": reported, "fast_forwarded_to": ff, "source": source},
        )
        self._maybe_set_suspect_rollback(node_key, credential_id, now)
        return ff

    def _maybe_set_suspect_rollback(
        self, node_key: str, credential_id: str | None, now: int
    ) -> None:
        if credential_id is None:
            return
        events = self.store.audit_recent(
            event="hub_seq_rollback_detected",
            since=now - SUSPECT_ROLLBACK_WINDOW_S + 1,
            credential_id=credential_id,
        )
        if len(events) >= SUSPECT_THRESHOLD:
            self.store.credential_update(credential_id, suspect_until=now + SUSPECT_CLEAR_S)
            self.store.audit_add(
                ts=now,
                hub_id=self.hub_id,
                event="suspect_set",
                node_key=node_key,
                credential_id=credential_id,
                detail={"reason": "rollback_threshold", "events": len(events)},
            )

    # -- rate limit helpers ---------------------------------------------
    def _rate_hit(self, scope: str, subject: str, now: int, limit: int) -> tuple[bool, int]:
        self.store.rate_hit_add(scope, subject, now)
        hits = self.store.rate_hit_timestamps(scope, subject, now - RATE_WINDOW_S)
        if len(hits) <= limit:
            return True, 0
        oldest = hits[0]
        retry_after = max(1, int(math.ceil(oldest + RATE_WINDOW_S - now)))
        return False, retry_after

    # -- HTTP dispatch ---------------------------------------------------
    def handle(self, request: HttpRequest) -> HttpResponse:
        now = self.now()
        try:
            self._housekeeping(now)
            path_only = urlsplit(request.path).path
            if request.method.upper() == "POST" and path_only == "/v1/join":
                return self._handle_join(request, now)
            if request.method.upper() == "POST" and path_only == "/v1/hello":
                return self._handle_hello(request, now)
            if request.method.upper() == "POST" and path_only == "/v1/heartbeat":
                return self._handle_heartbeat(request, now)
            if request.method.upper() == "GET" and path_only == "/v1/poll":
                return self._handle_poll(request, now)
            if request.method.upper() == "POST" and path_only == "/v1/messages":
                return self._handle_messages(request, now)
            raise FederationError("E_NOT_FOUND", f"unknown endpoint {path_only}")
        except FederationError as exc:
            return self._error_response(request, exc, now)
        except Exception as exc:  # pragma: no cover - defensive server boundary
            err = FederationError("E_INTERNAL", f"internal hub error: {type(exc).__name__}")
            return self._error_response(request, err, now)

    def _housekeeping(self, now: int) -> None:
        self.store.audit_purge(now - AUDIT_RETENTION_S)
        self.store.rate_hit_purge(now - 86400)
        self.store.pending_expire(now)
        self.expire_enrollments(now)

    def _http_body_limit(self, request: HttpRequest) -> None:
        if len(request.body) > MAX_REQUEST_BODY_BYTES:
            raise FederationError("E_BODY_TOO_LARGE", "request body exceeds 256 KiB")

    def _parse_json_body(self, request: HttpRequest) -> dict[str, Any]:
        self._http_body_limit(request)
        try:
            text = request.body.decode("utf-8")
            value = json.loads(text)
        except Exception as exc:
            raise FederationError(
                "E_SCHEMA_MISMATCH", "body must be one UTF-8 JSON object"
            ) from exc
        if not isinstance(value, dict):
            raise FederationError("E_SCHEMA_MISMATCH", "body must be one JSON object")
        return value

    def _identity_for_error(self, request: HttpRequest) -> tuple[str, str]:
        auth_val = canonical.header_get(request.headers, canonical.AUTH_HEADER)
        parsed = canonical.parse_auth_header(auth_val)
        node_key = parsed.node_key if parsed and _is_hex32(parsed.node_key) else "0" * 32
        session_id = parsed.session_id if parsed and _is_hex32_or_dash(parsed.session_id) else "-"
        if parsed is None and urlsplit(request.path).path == "/v1/join":
            # Join is unauthenticated; use the claimed node_key from the body so a
            # genuine join error can still be verified by that node's public key.
            try:
                body = json.loads(request.body.decode("utf-8"))
                claimed = body.get("node_key") if isinstance(body, dict) else None
                if _is_hex32(claimed):
                    node_key = str(claimed)
            except Exception:
                pass
        return node_key, session_id

    def _error_response(self, request: HttpRequest, exc: FederationError, now: int) -> HttpResponse:
        node_key, session_id = self._identity_for_error(request)
        retry_after = exc.retry_after_s
        if exc.code == "E_RATE_LIMITED" and retry_after is None:
            retry_after = 1
        body = encode_json(error_payload(exc.code, exc.reason, retry_after_s=retry_after))
        response = HttpResponse(
            status=exc.status,
            headers={"Content-Type": canonical.CONTENT_TYPE},
            body=body,
        )
        return self._sign_response(
            response,
            method=request.method,
            path=request.path,
            node_key=node_key,
            session_id=session_id,
            protocol_version=PROTOCOL_VERSION,
        )

    def _sign_response(
        self,
        response: HttpResponse,
        *,
        method: str,
        path: str,
        node_key: str,
        session_id: str,
        protocol_version: str = PROTOCOL_VERSION,
    ) -> HttpResponse:
        if session_id not in ("-", "") and _is_hex32(session_id):
            session = self.store.session_get(session_id)
            if session is not None:
                protocol_version = str(session.get("protocol_version") or protocol_version)
        if not _is_hex32(node_key):
            node_key = "0" * 32
        if not _is_hex32_or_dash(session_id):
            session_id = "-"
        hub_seq = self._allocate_hub_seq(node_key)
        body_hash = canonical.body_sha256_hex(response.body)
        canonical_str = canonical.canonical_hub_string(
            status=response.status,
            method=method,
            path=path,
            node_key=node_key,
            session_id=session_id,
            protocol_version=protocol_version,
            hub_seq=hub_seq,
            body_sha256=body_hash,
            hub_id=self.hub_id,
        )
        sig = self.hub_keypair.sign(canonical_str)
        headers = dict(response.headers)
        headers[canonical.HUB_SIG_HEADER] = canonical.build_hub_sig_header(
            hub_id=self.hub_id,
            node_key=node_key,
            session_id=session_id,
            hub_seq=hub_seq,
            sig=sig,
        )
        headers[canonical.PROTOCOL_HEADER] = protocol_version
        if response.status == 204:
            headers.pop("Content-Type", None)
        return HttpResponse(status=response.status, headers=headers, body=response.body)

    def _json_response(
        self,
        obj: dict[str, Any],
        *,
        request: HttpRequest,
        node_key: str,
        session_id: str,
        status: int = 200,
        protocol_version: str = PROTOCOL_VERSION,
    ) -> HttpResponse:
        response = HttpResponse(
            status=status,
            headers={"Content-Type": canonical.CONTENT_TYPE},
            body=encode_json(obj),
        )
        return self._sign_response(
            response,
            method=request.method,
            path=request.path,
            node_key=node_key,
            session_id=session_id,
            protocol_version=protocol_version,
        )

    def _no_content_response(
        self,
        *,
        request: HttpRequest,
        node_key: str,
        session_id: str,
        protocol_version: str = PROTOCOL_VERSION,
    ) -> HttpResponse:
        response = HttpResponse(status=204, headers={}, body=b"")
        return self._sign_response(
            response,
            method=request.method,
            path=request.path,
            node_key=node_key,
            session_id=session_id,
            protocol_version=protocol_version,
        )

    # -- authentication --------------------------------------------------
    def _authenticate(
        self, request: HttpRequest, now: int, *, allow_revoked: bool = False
    ) -> AuthContext:
        protocol = canonical.header_get(request.headers, canonical.PROTOCOL_HEADER)
        if protocol not in VALID_PROTOCOL_VERSIONS:
            raise FederationError(
                "E_PROTOCOL_UNSUPPORTED",
                f"missing or unsupported X-FleetWatch-Protocol header {protocol!r}",
            )
        auth_val = canonical.header_get(request.headers, canonical.AUTH_HEADER)
        auth = canonical.parse_auth_header(auth_val)
        if auth is None:
            raise FederationError("E_AUTH_DENIED", "malformed or missing Authorization header")
        declared_hash = canonical.header_get(request.headers, canonical.BODY_HASH_HEADER)
        actual_hash = canonical.body_sha256_hex(request.body)
        if declared_hash is None or not hmac.compare_digest(declared_hash, actual_hash):
            raise FederationError("E_AUTH_DENIED", "body hash header does not match raw body bytes")
        cred = self.store.credential_get(auth.credential_id)
        if cred is None or cred["node_key"] != auth.node_key:
            raise FederationError("E_AUTH_DENIED", "unknown credential for node_key")
        if auth.session_id == "-":
            negotiated = str(cred.get("protocol_version") or "1.0")
            if protocol != negotiated:
                raise FederationError(
                    "E_PROTOCOL_VERSION_MISMATCH",
                    "header protocol version does not match join-negotiated version",
                )
        else:
            session = self.store.session_get(auth.session_id)
            if session is not None:
                negotiated = str(session.get("protocol_version") or "1.0")
                if protocol != negotiated:
                    raise FederationError(
                        "E_PROTOCOL_VERSION_MISMATCH",
                        "header protocol version does not match session version",
                    )
        if cred["state"] == "revoked":
            if not allow_revoked:
                raise FederationError("E_REVOKED", "credential revoked")
        elif cred["state"] == "retiring" and cred["retire_at"] is not None:
            if now >= int(cred["retire_at"]):
                raise FederationError("E_AUTH_DENIED", "retiring credential expired")
        node = self.store.node_get(auth.node_key)
        if node is None:
            raise FederationError("E_AUTH_DENIED", "unknown node")
        canonical_str = canonical.canonical_node_string(
            method=request.method,
            path=request.path,
            ts=auth.ts,
            nonce=auth.nonce,
            body_sha256=actual_hash,
            node_key=auth.node_key,
            key_id=auth.credential_id,
            session_id=auth.session_id,
            seq=auth.seq,
        )
        if not verify_signature(cred["public_key"], canonical_str, auth.sig):
            raise FederationError("E_AUTH_DENIED", "signature verification failed")
        if abs(now - auth.ts) > CLOCK_SKEW_S:
            raise FederationError("E_REPLAY", "timestamp outside allowed clock-skew window")
        inserted = self.store.nonce_insert(
            scope="node_request",
            subject=auth.credential_id,
            nonce=auth.nonce,
            ts=auth.ts,
            expires_at=now + NONCE_CACHE_S,
            now=now,
        )
        if not inserted:
            raise FederationError("E_REPLAY", "nonce already seen")
        return AuthContext(
            credential_id=auth.credential_id,
            node_key=auth.node_key,
            session_id=auth.session_id,
            ts=auth.ts,
            nonce=auth.nonce,
            seq=auth.seq,
            credential=cred,
            node=node,
            body_hash=actual_hash,
            protocol_version=protocol,
        )

    def _require_active_session(
        self, ctx: AuthContext, session_id: str, now: int
    ) -> dict[str, Any]:
        if session_id == "-":
            raise FederationError("E_SESSION_UNKNOWN", "established endpoints require a session_id")
        session = self.store.session_get(session_id)
        if (
            session is None
            or not session["active"]
            or session["credential_id"] != ctx.credential_id
            or session["node_key"] != ctx.node_key
        ):
            raise FederationError("E_SESSION_UNKNOWN", "unknown or superseded session")
        return session

    def _accept_seq(self, session: dict[str, Any], seq: int) -> None:
        if seq <= int(session["seq_last"]):
            raise FederationError("E_REPLAY", "seq must be strictly greater than last accepted seq")
        if not self.store.session_advance_seq(session["session_id"], seq, self.now()):
            raise FederationError("E_REPLAY", "seq replay detected")

    # -- join ------------------------------------------------------------
    def _handle_join(self, request: HttpRequest, now: int) -> HttpResponse:
        body = self._parse_json_body(request)
        source_key = request.source_key or "unknown"
        allowed, retry_after = self._rate_hit("join_source", source_key, now, JOIN_RATE_LIMIT)
        if not allowed:
            raise FederationError(
                "E_RATE_LIMITED",
                "join rate limit exceeded for source",
                retry_after_s=retry_after,
            )
        required = (
            "type",
            "invite_token",
            "node_key",
            "home_rel",
            "public_key",
            "attributes",
            "ts",
            "nonce",
            "last_hub_seq",
            "proof",
        )
        for field in required:
            if field not in body:
                raise FederationError("E_SCHEMA_MISMATCH", f"join.{field} is required")
        if body.get("type") != "join":
            raise FederationError("E_SCHEMA_MISMATCH", "join.type must be 'join'")
        token = body["invite_token"]
        node_key = body["node_key"]
        home_rel = body["home_rel"]
        public_key = body["public_key"]
        ts = body["ts"]
        nonce = body["nonce"]
        last_hub_seq = body["last_hub_seq"]
        proof = body["proof"]
        if (
            not isinstance(token, str)
            or not isinstance(node_key, str)
            or not _is_hex32(node_key)
            or not isinstance(home_rel, str)
            or not isinstance(public_key, str)
            or not isinstance(nonce, str)
            or not isinstance(proof, str)
            or not isinstance(ts, int)
            or isinstance(ts, bool)
            or not isinstance(last_hub_seq, int)
            or isinstance(last_hub_seq, bool)
        ):
            raise FederationError("E_SCHEMA_MISMATCH", "join has invalid field types")
        if abs(now - ts) > CLOCK_SKEW_S:
            raise FederationError("E_REPLAY", "join timestamp outside allowed clock-skew window")
        body_fp = body.get("hub_fingerprint")
        if body_fp is not None and body_fp != self.hub_fingerprint:
            raise FederationError(
                "E_HUB_FINGERPRINT_MISMATCH", "join was pinned to a different hub fingerprint"
            )
        token_hash = _sha256_hex(token.encode("ascii"))
        nonce_ok = self.store.nonce_insert(
            scope="join",
            subject=node_key,
            nonce=nonce,
            ts=ts,
            expires_at=now + NONCE_CACHE_S,
            now=now,
        )
        if not nonce_ok:
            raise FederationError("E_REPLAY", "join nonce already seen")
        invite = self.store.invite_get(token_hash)
        if invite is None:
            raise FederationError("E_INVITE_INVALID", "invite token is not recognised")
        if invite["hub_fingerprint"] != self.hub_fingerprint:
            raise FederationError(
                "E_HUB_FINGERPRINT_MISMATCH", "invite bound to a different hub fingerprint"
            )
        if invite["state"] == "used":
            raise FederationError("E_INVITE_USED", "invite has already been consumed")
        if now >= int(invite["expires_at"]):
            raise FederationError("E_INVITE_EXPIRED", "invite has expired")
        if invite["node_key"] is not None and invite["node_key"] != node_key:
            raise FederationError("E_INVITE_INVALID", "invite is bound to a different node_key")
        if invite["home_rel"] is not None and invite["home_rel"] != home_rel:
            raise FederationError("E_INVITE_INVALID", "invite is bound to a different home_rel")
        try:
            public_key_bytes(public_key)
        except ValueError as exc:
            raise FederationError("E_INVITE_INVALID", "join public_key is not Ed25519") from exc
        canonical_join = canonical.canonical_join_string(
            invite_token_hash=token_hash,
            hub_fingerprint=invite["hub_fingerprint"],
            node_key=node_key,
            home_rel=home_rel,
            public_key=public_key,
            ts=ts,
            nonce=nonce,
            last_hub_seq=last_hub_seq,
        )
        if not verify_signature(public_key, canonical_join, proof):
            raise FederationError("E_AUTH_DENIED", "join proof verification failed")
        join_range = (
            protocol_range(body.get("protocol_versions"), "join.protocol_versions")
            if "protocol_versions" in body
            else ("1.0", "1.0")
        )
        selected_version = highest_common(join_range, self.protocol_versions)
        if selected_version is None:
            if self.store.invite_consume_cas(token_hash, now):
                self.store.audit_add(
                    ts=now,
                    hub_id=self.hub_id,
                    event="protocol_incompatible",
                    node_key=node_key,
                    detail={"peer_versions": list(join_range), "stage": "join"},
                )
            raise FederationError(
                "E_PROTOCOL_VERSION_MISMATCH",
                "no common protocol version with joining node",
            )
        existing_node = self.store.node_get(node_key)
        if existing_node is not None and invite["node_key"] != node_key:
            # A generic invite must never merge/overwrite an existing node identity.
            raise FederationError(
                "E_NODE_KEY_COLLISION",
                "node_key already enrolled; re-enrollment requires an invite bound to node_key",
            )
        if existing_node is None and self.store.node_count() >= self.max_nodes:
            raise FederationError("E_BUDGET_EXCEEDED", f"hub node limit {self.max_nodes} reached")
        if not self.store.invite_consume_cas(token_hash, now):
            raise FederationError("E_INVITE_USED", "invite consumed concurrently")
        # Roll back detection before issuing any signed response.
        self._detect_rollback(node_key, None, last_hub_seq, now, "join")
        hostname = ""
        attrs = body.get("attributes")
        if isinstance(attrs, dict):
            maybe_host = attrs.get("hostname")
            if isinstance(maybe_host, str):
                hostname = maybe_host[:200]
        if existing_node is None:
            self.store.node_create(
                node_key=node_key,
                hub_id=self.hub_id,
                home_rel=home_rel,
                hostname=hostname,
                now=now,
            )
        else:
            self.store.node_update(
                node_key,
                home_rel=home_rel,
                hostname=hostname or existing_node["hostname"],
                enrolled_at=now,
                revoked=0,
                incompatible=0,
                pending_expired=0,
                hello_at=None,
                last_heartbeat_at=None,
            )
        self.store.node_update(node_key, enrolled_at=now)
        credential_id = uuid.uuid4().hex
        self.store.credential_insert(
            credential_id=credential_id,
            node_key=node_key,
            public_key=public_key,
            created_at=now,
            protocol_version=selected_version,
        )
        self.store.audit_add(
            ts=now,
            hub_id=self.hub_id,
            event="invite_consumed",
            node_key=node_key,
            credential_id=credential_id,
            detail={"home_rel": home_rel},
        )
        ack = {
            "type": "join_ack",
            "credential_id": credential_id,
            "hub_id": self.hub_id,
            "hub_public_key": self.hub_public_key,
            "hub_fingerprint": self.hub_fingerprint,
            "protocol_version": selected_version,
            "limits": dict(ACK_LIMITS),
        }
        return self._json_response(
            ack,
            request=request,
            node_key=node_key,
            session_id="-",
            protocol_version=selected_version,
        )

    # -- hello -----------------------------------------------------------
    def _handle_hello(self, request: HttpRequest, now: int) -> HttpResponse:
        ctx = self._authenticate(request, now)
        body = self._parse_json_body(request)
        validate_message(body, direction="node_to_hub")
        if body["type"] != "hello":
            raise FederationError("E_SCHEMA_MISMATCH", "expected hello message")
        if body["node_key"] != ctx.node_key:
            raise FederationError("E_AUTH_DENIED", "hello node_key does not match Authorization")
        if ctx.session_id != "-" or ctx.seq != 1:
            raise FederationError("E_AUTH_DENIED", "hello requires session_id='-' and seq=1")
        last_hub_seq = body["last_hub_seq"]
        if not isinstance(last_hub_seq, int) or isinstance(last_hub_seq, bool):
            raise FederationError("E_SCHEMA_MISMATCH", "hello.last_hub_seq must be an integer")
        # Rate limit is checked AFTER signature verification and only valid-sig hellos count.
        allowed, retry_after = self._rate_hit("hello", ctx.credential_id, now, HELLO_RATE_LIMIT)
        if not allowed:
            self.store.audit_add(
                ts=now,
                hub_id=self.hub_id,
                event="hello_rate_limited",
                node_key=ctx.node_key,
                credential_id=ctx.credential_id,
                detail={"retry_after_s": retry_after},
            )
            events = self.store.audit_recent(
                event="hello_rate_limited",
                since=now - SUSPECT_HELLO_WINDOW_S + 1,
                credential_id=ctx.credential_id,
            )
            if len(events) >= SUSPECT_THRESHOLD:
                self.store.credential_update(ctx.credential_id, suspect_until=now + SUSPECT_CLEAR_S)
                self.store.audit_add(
                    ts=now,
                    hub_id=self.hub_id,
                    event="suspect_set",
                    node_key=ctx.node_key,
                    credential_id=ctx.credential_id,
                    detail={"reason": "hello_flood", "events": len(events)},
                )
            raise FederationError(
                "E_RATE_LIMITED",
                "hello rate limit exceeded for credential",
                retry_after_s=retry_after,
            )
        node = ctx.node
        if node["revoked"]:
            raise FederationError("E_REVOKED", "node revoked")
        versions = body["protocol_versions"]
        low, high = protocol_range(versions, "hello.protocol_versions")
        selected_version = highest_common((low, high), self.protocol_versions)
        if selected_version is None:
            self.store.node_update(ctx.node_key, incompatible=1)
            self.store.audit_add(
                ts=now,
                hub_id=self.hub_id,
                event="protocol_incompatible",
                node_key=ctx.node_key,
                credential_id=ctx.credential_id,
                detail={"peer_versions": [low, high]},
            )
            raise FederationError(
                "E_PROTOCOL_VERSION_MISMATCH",
                f"no common protocol version with peer range [{low}, {high}]",
            )
        if ctx.protocol_version != selected_version:
            raise FederationError(
                "E_PROTOCOL_VERSION_MISMATCH",
                "header version does not equal highest common negotiated version",
            )
        self._detect_rollback(ctx.node_key, ctx.credential_id, last_hub_seq, now, "hello")
        prior_active = len(self.store.sessions_active_for_credential(ctx.credential_id))
        self.store.session_deactivate_all(ctx.credential_id)
        session_id = secrets.token_hex(16)
        self.store.session_create(
            session_id=session_id,
            credential_id=ctx.credential_id,
            node_key=ctx.node_key,
            seq_last=1,
            now=now,
            protocol_version=selected_version,
        )
        self.store.node_update(
            ctx.node_key,
            hello_at=now,
            incompatible=0,
            pending_expired=0,
            hostname=str(body.get("hostname", ctx.node["hostname"]))[:200],
            home_rel=str(body.get("home_rel", ctx.node["home_rel"]))[:500],
        )
        if prior_active > 0:
            self.store.audit_add(
                ts=now,
                hub_id=self.hub_id,
                event="session_supersede",
                node_key=ctx.node_key,
                credential_id=ctx.credential_id,
                detail={"new_session_id": session_id, "superseded": prior_active},
            )
        node_caps = body.get("capabilities")
        caps = (
            [c for c in HUB_CAPABILITIES if c in node_caps] if isinstance(node_caps, list) else []
        )
        ack = {
            "type": "hello_ack",
            "protocol_version": selected_version,
            "hub_id": self.hub_id,
            "hub_public_key": self.hub_public_key,
            "hub_fingerprint": self.hub_fingerprint,
            "session_id": session_id,
            "limits": dict(ACK_LIMITS),
            "capabilities": caps,
        }
        if selected_version != "1.0":
            ack["protocol_versions"] = list(self.protocol_versions)
        return self._json_response(
            ack,
            request=request,
            node_key=ctx.node_key,
            session_id=session_id,
            protocol_version=selected_version,
        )

    # -- heartbeat -------------------------------------------------------
    def _handle_heartbeat(self, request: HttpRequest, now: int) -> HttpResponse:
        ctx = self._authenticate(request, now)
        body = self._parse_json_body(request)
        validate_message(body, direction="node_to_hub")
        if body["type"] != "heartbeat":
            raise FederationError("E_SCHEMA_MISMATCH", "expected heartbeat message")
        if ctx.node["revoked"]:
            raise FederationError("E_REVOKED", "node revoked")
        if body["session_id"] != ctx.session_id:
            raise FederationError("E_AUTH_DENIED", "heartbeat session_id does not match header")
        session = self._require_active_session(ctx, ctx.session_id, now)
        if ctx.seq <= int(session["seq_last"]):
            raise FederationError("E_REPLAY", "seq must be strictly greater than last accepted seq")
        last_hub_seq = body["last_hub_seq"]
        if not isinstance(last_hub_seq, int) or isinstance(last_hub_seq, bool):
            raise FederationError("E_SCHEMA_MISMATCH", "heartbeat.last_hub_seq must be an integer")
        # Heartbeat rate limit BEFORE any processing (no seq update, no rollback, no fsync).
        allowed, retry_after = self._rate_hit(
            "heartbeat", ctx.credential_id, now, HEARTBEAT_RATE_LIMIT
        )
        if not allowed:
            raise FederationError(
                "E_RATE_LIMITED",
                "heartbeat rate limit exceeded for credential",
                retry_after_s=retry_after,
            )
        self._accept_seq(session, ctx.seq)
        self._detect_rollback(ctx.node_key, ctx.credential_id, last_hub_seq, now, "heartbeat")
        last_revision = body["last_revision"]
        if not isinstance(last_revision, int) or isinstance(last_revision, bool):
            last_revision = int(ctx.node["last_revision"])
        state_summary = body["state_summary"]
        self.store.node_update(
            ctx.node_key,
            last_heartbeat_at=now,
            last_good_at=now,
            last_revision=last_revision,
            last_state=str(body.get("collector_role", ""))[:64],
            state_summary=json.dumps(state_summary if isinstance(state_summary, dict) else {}),
            pending_expired=0,
        )
        epoch = int(ctx.node["revocation_epoch"])
        ack = {
            "type": "heartbeat_ack",
            "hub_time": now,
            "revocation_epoch": epoch,
        }
        return self._json_response(
            ack,
            request=request,
            node_key=ctx.node_key,
            session_id=ctx.session_id,
        )

    # -- poll ------------------------------------------------------------
    def _handle_poll(self, request: HttpRequest, now: int) -> HttpResponse:
        parsed = urlsplit(request.path)
        query = parse_qs(parsed.query, keep_blank_values=True)
        wait_values = query.get("wait_s")
        if wait_values is None:
            wait_s = LONG_POLL_WAIT_S
        else:
            try:
                wait_s = int(wait_values[0])
            except (TypeError, ValueError) as exc:
                raise FederationError(
                    "E_SCHEMA_MISMATCH", "poll wait_s must be an integer"
                ) from exc
        if wait_s < 0:
            raise FederationError("E_SCHEMA_MISMATCH", "poll wait_s must be non-negative")
        wait_s = min(wait_s, LONG_POLL_WAIT_S)
        if request.body:
            raise FederationError("E_SCHEMA_MISMATCH", "poll is bodyless")
        ctx = self._authenticate(request, now, allow_revoked=True)
        current_cred = self.store.credential_get(ctx.credential_id)
        if ctx.node["revoked"]:
            # Deliver the signed revocation notice on the poll itself.
            notice = {
                "type": "revocation_notice",
                "target_kind": "node",
                "target_id": ctx.node_key,
                "revocation_epoch": int(ctx.node["revocation_epoch"]),
                "reason": "node revoked",
            }
            return self._json_response(
                notice, request=request, node_key=ctx.node_key, session_id=ctx.session_id
            )
        if current_cred is not None and current_cred["state"] == "revoked":
            notice = {
                "type": "revocation_notice",
                "target_kind": "credential",
                "target_id": ctx.credential_id,
                "revocation_epoch": int(ctx.node["revocation_epoch"]),
                "reason": "credential revoked",
            }
            return self._json_response(
                notice, request=request, node_key=ctx.node_key, session_id=ctx.session_id
            )
        session = self._require_active_session(ctx, ctx.session_id, now)
        if ctx.seq <= int(session["seq_last"]):
            raise FederationError("E_REPLAY", "seq must be strictly greater than last accepted seq")
        with self._poll_lock:
            if ctx.credential_id in self._inflight_polls:
                raise FederationError(
                    "E_RATE_LIMITED",
                    "concurrent in-flight poll for credential",
                    retry_after_s=1,
                )
            self._inflight_polls.add(ctx.credential_id)
        try:
            self._accept_seq(session, ctx.seq)
            delivered = self._poll_take_message(ctx, request, now)
            if delivered is not None:
                return delivered
            if self.poll_waiter is not None and wait_s > 0:
                self.poll_waiter(wait_s)
                now_after = self.now()
                # Deliver anything queued while we were parked.
                message = self._next_queued_message(ctx, now_after)
                if message is not None:
                    obj, session_id = message
                    return self._json_response(
                        obj,
                        request=request,
                        node_key=ctx.node_key,
                        session_id=session_id,
                    )
            return self._no_content_response(
                request=request, node_key=ctx.node_key, session_id=ctx.session_id
            )
        finally:
            with self._poll_lock:
                self._inflight_polls.discard(ctx.credential_id)

    def _poll_take_message(
        self, ctx: AuthContext, request: HttpRequest, now: int
    ) -> HttpResponse | None:
        message = self._next_queued_message(ctx, now)
        if message is None:
            return None
        obj, session_id = message
        return self._json_response(
            obj, request=request, node_key=ctx.node_key, session_id=session_id
        )

    def _next_queued_message(self, ctx: AuthContext, now: int) -> tuple[dict[str, Any], str] | None:
        cancels = self._cancels.get(ctx.node_key)
        if cancels:
            cancel = cancels.pop(0)
            return cancel, ctx.session_id
        self.store.pending_expire(now)
        pending = self.store.pending_next_undelivered(ctx.node_key, ctx.credential_id, now)
        if pending is not None:
            obj = {
                "type": "request",
                "request_id": pending["request_id"],
                "kind": pending["kind"],
                "params": json.loads(pending["params"]),
                "page": json.loads(pending["page"]),
                "budget_bytes": int(pending["budget_bytes"]),
                "deadline_s": max(1, int(pending["expires_at"]) - now),
            }
            self.store.audit_add(
                ts=now,
                hub_id=self.hub_id,
                event="request_delivered",
                node_key=ctx.node_key,
                credential_id=ctx.credential_id,
                detail={"request_id": pending["request_id"], "kind": pending["kind"]},
            )
            return obj, ctx.session_id
        notice = self._revocation_notice_for(ctx, now)
        if notice is not None:
            return notice, ctx.session_id
        return None

    def _revocation_notice_for(self, ctx: AuthContext, now: int) -> dict[str, Any] | None:
        del now
        cred = self.store.credential_get(ctx.credential_id)
        if cred is not None and cred["state"] == "revoked":
            node = self.store.node_get(ctx.node_key)
            epoch = int(node["revocation_epoch"]) if node else 0
            return {
                "type": "revocation_notice",
                "target_kind": "credential",
                "target_id": ctx.credential_id,
                "revocation_epoch": epoch,
                "reason": "credential revoked",
            }
        return None

    # -- messages --------------------------------------------------------
    def _handle_messages(self, request: HttpRequest, now: int) -> HttpResponse:
        ctx = self._authenticate(request, now)
        body = self._parse_json_body(request)
        validate_message(body, direction="node_to_hub")
        if ctx.node["revoked"]:
            raise FederationError("E_REVOKED", "node revoked")
        if "session_id" in body and body["session_id"] != ctx.session_id:
            raise FederationError(
                "E_AUTH_DENIED", "established-session body session_id does not match header"
            )
        session = self._require_active_session(ctx, ctx.session_id, now)
        if ctx.seq <= int(session["seq_last"]):
            raise FederationError("E_REPLAY", "seq must be strictly greater than last accepted seq")
        self._accept_seq(session, ctx.seq)
        mtype = body["type"]
        if mtype == "snapshot":
            return self._handle_snapshot_message(request, ctx, body, now)
        if mtype == "snapshot_delta":
            return self._handle_delta_message(request, ctx, body, now)
        if mtype == "response":
            return self._handle_response_message(request, ctx, body, now)
        if mtype == "error":
            self.store.audit_add(
                ts=now,
                hub_id=self.hub_id,
                event="node_error",
                node_key=ctx.node_key,
                credential_id=ctx.credential_id,
                detail={"code": str(body.get("code"))[:64], "request_id": body.get("request_id")},
            )
            return self._no_content_response(
                request=request, node_key=ctx.node_key, session_id=ctx.session_id
            )
        raise FederationError("E_SCHEMA_MISMATCH", f"unexpected node->hub type {mtype!r}")

    def _handle_snapshot_message(
        self, request: HttpRequest, ctx: AuthContext, body: dict[str, Any], now: int
    ) -> HttpResponse:
        if (
            len(request.body) > SNAPSHOT_MAX_BYTES
            or len(encode_json(body["sections"])) > SNAPSHOT_MAX_BYTES
        ):
            raise FederationError("E_BODY_TOO_LARGE", "snapshot exceeds 64 KiB")
        revision = body["revision"]
        if not isinstance(revision, int) or isinstance(revision, bool) or revision < 0:
            raise FederationError("E_SCHEMA_MISMATCH", "snapshot.revision must be non-negative")
        sections = body["sections"]
        self.store.snapshot_put(
            node_key=ctx.node_key,
            hub_id=self.hub_id,
            revision=revision,
            sections=sections,
            updated_at=int(body.get("read_at", now))
            if isinstance(body.get("read_at"), int)
            else now,
            received_at=now,
        )
        self.store.audit_add(
            ts=now,
            hub_id=self.hub_id,
            event="snapshot_received",
            node_key=ctx.node_key,
            credential_id=ctx.credential_id,
            detail={"revision": revision, "bytes": len(request.body)},
        )
        ack = {
            "type": "snapshot_ack",
            "revision": revision,
            "accepted": True,
            "request_full": False,
        }
        return self._json_response(
            ack, request=request, node_key=ctx.node_key, session_id=ctx.session_id
        )

    def _handle_delta_message(
        self, request: HttpRequest, ctx: AuthContext, body: dict[str, Any], now: int
    ) -> HttpResponse:
        revision = body["revision"]
        base_revision = body["base_revision"]
        if (
            not isinstance(revision, int)
            or isinstance(revision, bool)
            or not isinstance(base_revision, int)
            or isinstance(base_revision, bool)
        ):
            raise FederationError("E_SCHEMA_MISMATCH", "snapshot_delta revisions must be integers")
        stored = self.store.snapshot_get(ctx.node_key)
        current_revision = int(stored["revision"]) if stored is not None else None
        if (
            len(request.body) > SNAPSHOT_MAX_BYTES
            or len(encode_json(body["sections"])) > SNAPSHOT_MAX_BYTES
        ):
            accepted, request_full, reason = False, True, "delta_too_large"
        elif stored is None or base_revision != current_revision:
            accepted, request_full, reason = False, True, "base_revision_mismatch"
        else:
            sections = json.loads(stored["sections"])
            if not isinstance(sections, dict):
                sections = {}
            for key, value in body["sections"].items():
                sections[key] = value
            for key in body["removed"]:
                sections.pop(key, None)
            self.store.snapshot_put(
                node_key=ctx.node_key,
                hub_id=self.hub_id,
                revision=revision,
                sections=sections,
                updated_at=int(body.get("read_at", now))
                if isinstance(body.get("read_at"), int)
                else now,
                received_at=now,
            )
            accepted, request_full, reason = True, False, "applied"
        self.store.audit_add(
            ts=now,
            hub_id=self.hub_id,
            event="snapshot_delta_" + ("applied" if accepted else "rejected"),
            node_key=ctx.node_key,
            credential_id=ctx.credential_id,
            detail={
                "base_revision": base_revision,
                "revision": revision,
                "reason": reason,
                "bytes": len(request.body),
            },
        )
        ack = {
            "type": "snapshot_ack",
            "revision": revision
            if accepted
            else (current_revision if current_revision is not None else revision),
            "accepted": accepted,
            "request_full": request_full,
        }
        return self._json_response(
            ack, request=request, node_key=ctx.node_key, session_id=ctx.session_id
        )

    def _handle_response_message(
        self, request: HttpRequest, ctx: AuthContext, body: dict[str, Any], now: int
    ) -> HttpResponse:
        request_id = body["request_id"]
        pending = self.store.pending_get(request_id)
        if pending is None or pending["node_key"] != ctx.node_key:
            raise FederationError("E_REQUEST_UNKNOWN", "unknown request_id")
        state = pending["state"]
        if state == "answered":
            # Duplicate late response: deduplicate with a signed 204 no-op.
            return self._no_content_response(
                request=request, node_key=ctx.node_key, session_id=ctx.session_id
            )
        if state == "cancelled":
            raise FederationError("E_REQUEST_UNKNOWN", "request was cancelled")
        if state == "expired":
            raise FederationError("E_REQUEST_EXPIRED", "request expired before response")
        if int(pending["expires_at"]) <= now:
            raise FederationError("E_REQUEST_EXPIRED", "request expired before response")
        meta = {
            key: body.get(key)
            for key in (
                "state",
                "code",
                "reason",
                "read_at",
                "next_cursor",
                "has_more",
                "truncated",
                "redaction",
                "bytes",
                "worker_state",
                "stop_evidence",
            )
        }
        session = self.store.session_get(ctx.session_id)
        session_version = str(session.get("protocol_version") or "1.0") if session else "1.0"
        if body.get("state") == "stopped" or body.get("worker_state") == "stopped":
            if session_version != "1.1" or not isinstance(body.get("stop_evidence"), dict):
                raise FederationError(
                    "E_SCHEMA_MISMATCH",
                    "stopped state is not valid on this session or lacks evidence",
                )
        if not self.store.pending_mark_answered(request_id, meta, now):
            raise FederationError("E_REQUEST_UNKNOWN", "request no longer delivered")
        with self._response_lock:
            self._responses[request_id] = body
            self._response_order.append(request_id)
            while len(self._response_order) > PENDING_REQUEST_QUEUE_MAX * 4:
                old = self._response_order.pop(0)
                self._responses.pop(old, None)
                self._response_owner.pop(old, None)
        self.store.audit_add(
            ts=now,
            hub_id=self.hub_id,
            event="request_answered",
            node_key=ctx.node_key,
            credential_id=ctx.credential_id,
            detail={
                "request_id": request_id,
                "kind": pending["kind"],
                "state": body.get("state"),
                "code": body.get("code"),
                "bytes": body.get("bytes"),
            },
        )
        return self._no_content_response(
            request=request, node_key=ctx.node_key, session_id=ctx.session_id
        )

    # -- on-demand request queue ----------------------------------------
    def enqueue_request(
        self,
        node_key: str,
        kind: str,
        params: dict[str, Any],
        *,
        page: dict[str, Any] | None = None,
        budget_bytes: int | None = None,
        deadline_s: int = REQUEST_TTL_S,
        consumer_id: str | None = None,
    ) -> str:
        now = self.now()
        self.store.pending_expire(now)
        if kind not in REQUEST_KINDS:
            raise FederationError("E_REQUEST_UNKNOWN", f"unknown request kind {kind!r}")
        node = self.store.node_get(node_key)
        if node is None:
            raise FederationError("E_NOT_FOUND", "unknown node")
        if self.store.pending_count_open(node_key, now) >= PENDING_REQUEST_QUEUE_MAX:
            raise FederationError("E_QUEUE_FULL", "pending request queue is full")
        creds = [c for c in self.store.credentials_for_node(node_key) if c["state"] == "active"]
        if not creds:
            raise FederationError("E_AUTH_DENIED", "node has no active credential")
        credential_id = creds[-1]["credential_id"]
        sessions = self.store.sessions_active_for_credential(credential_id)
        session_id = sessions[-1]["session_id"] if sessions else None
        session_version = str(sessions[-1].get("protocol_version") or "1.0") if sessions else "1.0"
        if kind not in kinds_for_version(session_version):
            raise FederationError("E_REQUEST_UNKNOWN", f"unknown request kind {kind!r}")
        page_obj = dict(page or {})
        page_obj.setdefault("cursor", None)
        raw_limit = page_obj.get("limit", 50)
        if not isinstance(raw_limit, int) or isinstance(raw_limit, bool) or raw_limit < 1:
            raise FederationError("E_SCHEMA_MISMATCH", "page.limit must be a positive integer")
        page_obj["limit"] = min(raw_limit, PAGE_MAX_ITEMS)
        budget = PAGE_MAX_BYTES if budget_bytes is None else int(budget_bytes)
        if budget < 1 or budget > PAGE_MAX_BYTES:
            raise FederationError("E_BUDGET_EXCEEDED", "budget_bytes out of range")
        ttl = max(1, min(int(deadline_s), REQUEST_TTL_S))
        request_id = uuid.uuid4().hex
        self.store.pending_create(
            request_id=request_id,
            credential_id=credential_id,
            node_key=node_key,
            session_id=session_id,
            kind=kind,
            params=params,
            page=page_obj,
            budget_bytes=budget,
            deadline_s=ttl,
            created_at=now,
            expires_at=now + ttl,
        )
        if consumer_id is not None:
            with self._response_lock:
                self._response_owner[request_id] = consumer_id
        self.store.audit_add(
            ts=now,
            hub_id=self.hub_id,
            event="request_enqueued",
            node_key=node_key,
            credential_id=credential_id,
            detail={"request_id": request_id, "kind": kind, "budget_bytes": budget},
        )
        return request_id

    def cancel_request(self, request_id: str, reason: str = "cancelled") -> dict[str, Any]:
        now = self.now()
        pending = self.store.pending_get(request_id)
        if pending is None:
            raise FederationError("E_REQUEST_UNKNOWN", "unknown request_id")
        self.store.pending_mark_cancelled(request_id)
        message = {"type": "cancel", "request_id": request_id, "reason": reason}
        self._cancels.setdefault(pending["node_key"], []).append(message)
        self.store.audit_add(
            ts=now,
            hub_id=self.hub_id,
            event="request_cancelled",
            node_key=pending["node_key"],
            detail={"request_id": request_id, "reason": reason},
        )
        return message

    def get_response(self, request_id: str) -> dict[str, Any] | None:
        with self._response_lock:
            value = self._responses.get(request_id)
            return dict(value) if value is not None else None

    # -- consumer scopes (narrow-only) ----------------------------------
    def register_consumer(
        self,
        consumer_id: str,
        token: str,
        scopes: dict[str, Any],
        *,
        rate_limit_per_min: int = CONSUMER_RATE_LIMIT,
    ) -> None:
        token_hash = _sha256_hex(token.encode("utf-8"))
        self.store.consumer_put(
            consumer_id=consumer_id,
            token_hash=token_hash,
            scopes=scopes,
            rate_limit_per_min=rate_limit_per_min,
        )

    add_consumer = register_consumer

    def consumer_identity(self, token: str) -> str:
        return str(self._consumer_lookup(token)["consumer_id"])

    def consumer_id_for_audit(self, token: str) -> str | None:
        """Resolve consumer id for audit only; never raises and never reveals the token."""
        try:
            token_hash = _sha256_hex(token.encode("utf-8"))
            consumer = self.store.consumer_get_by_hash(token_hash)
        except Exception:
            return None
        if consumer is None:
            return None
        value = consumer.get("consumer_id")
        return str(value) if isinstance(value, str) else None

    def audit_query(
        self,
        *,
        token: str,
        node_key: str,
        kind: str,
        outcome: str,
        code: str | None,
        bytes_count: int,
    ) -> None:
        """Audit one Hub query: metadata only (never content bodies or tokens)."""
        consumer_id = self.consumer_id_for_audit(token)
        self.store.audit_add(
            ts=self.now(),
            hub_id=self.hub_id,
            event="hub_query",
            node_key=node_key or None,
            detail={
                "consumer_id": consumer_id if consumer_id is not None else "unknown",
                "node": node_key,
                "kind": kind,
                "outcome": outcome,
                "code": code,
                "bytes": max(0, int(bytes_count)),
            },
        )

    def revoke_consumer(self, consumer_id: str, reason: str = "revoked") -> int:
        """Revoke a consumer identity; its requests fail E_CONSUMER_REVOKED immediately."""
        now = self.now()
        changed = self.store.consumer_revoke(consumer_id)
        self.store.audit_add(
            ts=now,
            hub_id=self.hub_id,
            event="consumer_revoked",
            detail={"consumer_id": consumer_id, "reason": reason},
        )
        return changed

    def issue_cursor(
        self,
        consumer_id: str,
        *,
        node_key: str,
        kind: str,
        params: dict[str, Any],
        limit: int,
        node_cursor: str,
        profile: str | None = None,
        board: str | None = None,
        cad: int | None = None,
    ) -> str:
        return issue_cursor_token(
            self.cursor_keyring,
            consumer_id=consumer_id,
            node_key=node_key,
            kind=kind,
            params=params,
            limit=limit,
            profile=profile,
            board=board,
            node_cursor=node_cursor,
            now=self.now(),
            cad=cad,
        )

    def consume_cursor(
        self,
        consumer_id: str,
        token: str,
        *,
        node_key: str,
        kind: str,
        params: dict[str, Any],
        limit: int,
        profile: str | None = None,
        board: str | None = None,
    ) -> tuple[str, dict[str, Any]]:
        now = self.now()
        return verify_cursor_token(
            self.cursor_keyring,
            consumer_id=consumer_id,
            token=token,
            node_key=node_key,
            kind=kind,
            params=params,
            limit=limit,
            profile=profile,
            board=board,
            now=now,
            replay_consume=lambda jti, expires: self.store.cursor_jti_consume(
                consumer_id, jti, expires, now
            ),
        )

    def _consumer_lookup(self, token: str) -> dict[str, Any]:
        token_hash = _sha256_hex(token.encode("utf-8"))
        consumer = self.store.consumer_get_by_hash(token_hash)
        if consumer is None:
            raise FederationError("E_AUTH_DENIED", "unknown consumer token")
        if consumer.get("state", "active") != "active":
            raise FederationError("E_CONSUMER_REVOKED", "consumer revoked")
        return consumer

    def consumer_authorize(
        self,
        token: str,
        kind: str | None = None,
        params: dict[str, Any] | None = None,
        *,
        node_key: str | None = None,
        check_rate: bool = True,
    ) -> dict[str, Any]:
        now = self.now()
        consumer = self._consumer_lookup(token)
        if check_rate:
            limit = int(consumer.get("rate_limit_per_min", CONSUMER_RATE_LIMIT))
            allowed, retry_after = self._rate_hit("consumer", consumer["consumer_id"], now, limit)
            if not allowed:
                raise FederationError(
                    "E_RATE_LIMITED",
                    "consumer rate limit exceeded",
                    retry_after_s=retry_after,
                )
        scopes = consumer["scopes"]
        effective_kind = kind or "summary"
        kinds = scopes.get("kinds")
        denied = (
            isinstance(kinds, list) and effective_kind not in kinds and effective_kind != "summary"
        )
        max_detail = scopes.get("max_detail", "summary")
        allow_detail = max_detail in ("on-demand", "detail")
        if effective_kind != "summary" and not allow_detail:
            denied = True
        # v1.1 kinds canonicalise scope denial to the no-oracle E_NOT_FOUND answer.
        if denied:
            if effective_kind in (
                "boards_list",
                "tasks_list",
                "agents_list",
                "workers_list",
                "task_summary",
                "agent_summary",
                "session_detail",
            ):
                raise FederationError("E_NOT_FOUND", "not found")
            raise FederationError(
                "E_ALLOWLIST_DENIED", f"consumer scope does not permit {effective_kind}"
            )
        target_node = node_key or (params or {}).get("node_key")
        targets = scopes.get("nodes")
        if target_node is not None:
            if isinstance(targets, list) and target_node not in targets:
                raise FederationError("E_NOT_FOUND", "unknown node")
            if targets == []:
                raise FederationError("E_NOT_FOUND", "unknown node")
        if params:
            if "board" in params:
                boards = scopes.get("boards")
                if isinstance(boards, list) and params["board"] not in boards:
                    raise FederationError("E_NOT_FOUND", "unknown board")
            if "profile" in params:
                profiles = scopes.get("profiles")
                if isinstance(profiles, list) and params["profile"] not in profiles:
                    raise FederationError("E_NOT_FOUND", "unknown profile")
        return consumer

    def consumer_summary(self, token: str, node_key: str) -> dict[str, Any]:
        consumer = self.consumer_authorize(token, "summary", node_key=node_key)
        scopes = consumer["scopes"]
        snap = self.node_snapshot(node_key)
        sections = snap["sections"]
        if isinstance(sections, dict):
            filtered = dict(sections)
            kanban = filtered.get("kanban")
            boards = scopes.get("boards")
            if isinstance(kanban, dict) and isinstance(boards, list):
                value = kanban.get("value")
                if isinstance(value, dict) and isinstance(value.get("boards"), list):
                    kanban = dict(kanban)
                    value = dict(value)
                    value["boards"] = [
                        row
                        for row in value["boards"]
                        if not isinstance(row, dict) or row.get("board") in boards
                    ]
                    kanban["value"] = value
                    filtered["kanban"] = kanban
            agents = filtered.get("agents")
            profiles = scopes.get("profiles")
            if isinstance(agents, dict) and isinstance(profiles, list):
                value = agents.get("value")
                if isinstance(value, dict) and isinstance(value.get("profiles"), list):
                    agents = dict(agents)
                    value = dict(value)
                    value["profiles"] = [
                        row
                        for row in value["profiles"]
                        if not isinstance(row, dict) or row.get("profile") in profiles
                    ]
                    agents["value"] = value
                    filtered["agents"] = agents
            sections = filtered
        out = dict(snap)
        out["sections"] = sections
        out["scopes"] = scopes
        return out

    def consumer_request(
        self,
        token: str,
        node_key: str,
        kind: str,
        params: dict[str, Any],
        *,
        page: dict[str, Any] | None = None,
        budget_bytes: int | None = None,
    ) -> str:
        consumer = self.consumer_authorize(token, kind, params, node_key=node_key)
        scopes = consumer["scopes"]
        detail = scopes.get("max_detail")
        if isinstance(detail, int) and not isinstance(detail, bool):
            budget_bytes = detail if budget_bytes is None else min(budget_bytes, detail)
        return self.enqueue_request(
            node_key,
            kind,
            params,
            page=page,
            budget_bytes=budget_bytes,
            consumer_id=consumer["consumer_id"],
        )

    def consumer_get_response(self, token: str, request_id: str) -> dict[str, Any] | None:
        consumer = self.consumer_authorize(token, None, check_rate=False)
        with self._response_lock:
            owner = self._response_owner.get(request_id)
            if owner is not None and owner != consumer["consumer_id"]:
                raise FederationError("E_NOT_FOUND", "unknown request")
            value = self._responses.get(request_id)
            return dict(value) if value is not None else None

    def audit_events(self) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        for row in self.store.audit_list():
            event = dict(row)
            detail = event.get("detail")
            if isinstance(detail, str):
                try:
                    event["detail"] = json.loads(detail)
                except ValueError:
                    event["detail"] = {}
            events.append(event)
        return events


def _is_hex32(value: Any) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 32
        and all(ch in "0123456789abcdef" for ch in value)
    )


def _is_hex32_or_dash(value: Any) -> bool:
    return value == "-" or _is_hex32(value)


def _sha256_hex(data: bytes) -> str:
    import hashlib

    return hashlib.sha256(data).hexdigest()


__all__ = ["AuthContext", "HubCore"]
