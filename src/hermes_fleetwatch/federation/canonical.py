"""Canonical signing strings and authentication headers (M5 contract v1.0 §2).

Three domain-separated canonical strings exist:

* ``FLEETWATCH-ED25519-V1``   — node -> Hub requests
* ``FLEETWATCH-HUB-ED25519-V1`` — Hub -> node signed responses
* ``FLEETWATCH-JOIN-V1``      — unauthenticated join proof of possession

Values in the Authorization / Hub-Sig headers are restricted to ASCII alnum, ``-``,
``_``, ``.`` or base64url, with fixed field order and no spaces.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final

__all__ = [
    "AUTH_HEADER",
    "BODY_HASH_HEADER",
    "HUB_SIG_HEADER",
    "PROTOCOL_HEADER",
    "NodeAuth",
    "HubSig",
    "body_sha256_hex",
    "build_auth_header",
    "build_hub_sig_header",
    "canonical_hub_string",
    "canonical_join_string",
    "canonical_node_string",
    "parse_auth_header",
    "parse_hub_sig_header",
    "protocol_header",
]

AUTH_HEADER: Final = "Authorization"
BODY_HASH_HEADER: Final = "X-FleetWatch-Body-SHA256"
PROTOCOL_HEADER: Final = "X-FleetWatch-Protocol"
HUB_SIG_HEADER: Final = "X-FleetWatch-Hub-Sig"
CONTENT_TYPE: Final = "application/json; charset=utf-8"

_SAFE: Final = r"[A-Za-z0-9._\-]+"
_B64URL: Final = r"[A-Za-z0-9_\-]+"
_HEX32 = r"[0-9a-f]{32}"
_HEX32_OR_DASH = r"(?:-|[0-9a-f]{32})"
_DEC = r"[0-9]+"

_NODE_AUTH_RE = re.compile(
    r'^FleetWatch-Ed25519 credential_id="(?P<credential_id>' + _SAFE + r')",'
    r'node_key="(?P<node_key>' + _HEX32 + r')",'
    r'session_id="(?P<session_id>' + _HEX32_OR_DASH + r')",'
    r'ts="(?P<ts>' + _DEC + r')",'
    r'nonce="(?P<nonce>' + _HEX32 + r')",'
    r'seq="(?P<seq>' + _DEC + r')",'
    r'sig="(?P<sig>' + _B64URL + r')"$'
)

_HUB_SIG_RE = re.compile(
    r'^hub_id="(?P<hub_id>' + _SAFE + r')",'
    r'node_key="(?P<node_key>' + _HEX32 + r')",'
    r'session_id="(?P<session_id>' + _HEX32_OR_DASH + r')",'
    r'hub_seq="(?P<hub_seq>' + _DEC + r')",'
    r'sig="(?P<sig>' + _B64URL + r')"$'
)


def body_sha256_hex(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True)
class NodeAuth:
    credential_id: str
    node_key: str
    session_id: str
    ts: int
    nonce: str
    seq: int
    sig: str

    def header(self) -> str:
        return build_auth_header(
            credential_id=self.credential_id,
            node_key=self.node_key,
            session_id=self.session_id,
            ts=self.ts,
            nonce=self.nonce,
            seq=self.seq,
            sig=self.sig,
        )


@dataclass(frozen=True)
class HubSig:
    hub_id: str
    node_key: str
    session_id: str
    hub_seq: int
    sig: str

    def header(self) -> str:
        return build_hub_sig_header(
            hub_id=self.hub_id,
            node_key=self.node_key,
            session_id=self.session_id,
            hub_seq=self.hub_seq,
            sig=self.sig,
        )


def build_auth_header(
    *,
    credential_id: str,
    node_key: str,
    session_id: str,
    ts: int,
    nonce: str,
    seq: int,
    sig: str,
) -> str:
    return (
        'FleetWatch-Ed25519 credential_id="' + credential_id + '",'
        'node_key="' + node_key + '",'
        'session_id="' + session_id + '",'
        'ts="' + str(int(ts)) + '",'
        'nonce="' + nonce + '",'
        'seq="' + str(int(seq)) + '",'
        'sig="' + sig + '"'
    )


def parse_auth_header(value: str | None) -> NodeAuth | None:
    if not isinstance(value, str):
        return None
    match = _NODE_AUTH_RE.match(value)
    if match is None:
        return None
    if " " in value.replace("FleetWatch-Ed25519 ", "", 1):
        return None
    try:
        sig = match.group("sig")
        credential_id = match.group("credential_id")
        node_key = match.group("node_key")
        session_id = match.group("session_id")
        if len(sig) != 86:  # 64-byte Ed25519 signature in unpadded base64url
            return None
        # Base64url of 64 bytes is exactly 86 chars without padding.
        if "=" in sig:
            return None
        return NodeAuth(
            credential_id=credential_id,
            node_key=node_key,
            session_id=session_id,
            ts=int(match.group("ts")),
            nonce=match.group("nonce"),
            seq=int(match.group("seq")),
            sig=sig,
        )
    except (TypeError, ValueError):
        return None


def build_hub_sig_header(
    *, hub_id: str, node_key: str, session_id: str, hub_seq: int, sig: str
) -> str:
    return (
        'hub_id="' + hub_id + '",'
        'node_key="' + node_key + '",'
        'session_id="' + session_id + '",'
        'hub_seq="' + str(int(hub_seq)) + '",'
        'sig="' + sig + '"'
    )


def parse_hub_sig_header(value: str | None) -> HubSig | None:
    if not isinstance(value, str):
        return None
    match = _HUB_SIG_RE.match(value)
    if match is None:
        return None
    if " " in value:
        return None
    sig = match.group("sig")
    if "=" in sig or len(sig) != 86:
        return None
    try:
        return HubSig(
            hub_id=match.group("hub_id"),
            node_key=match.group("node_key"),
            session_id=match.group("session_id"),
            hub_seq=int(match.group("hub_seq")),
            sig=sig,
        )
    except ValueError:
        return None


def canonical_node_string(
    *,
    method: str,
    path: str,
    ts: int,
    nonce: str,
    body_sha256: str,
    node_key: str,
    key_id: str,
    session_id: str,
    seq: int,
) -> bytes:
    """Exactly 10 LF-separated lines, no trailing newline (contract v1.0 §2)."""
    lines = [
        "FLEETWATCH-ED25519-V1",
        method.upper(),
        path,
        str(int(ts)),
        nonce,
        body_sha256,
        node_key,
        key_id,
        session_id,
        str(int(seq)),
    ]
    return "\n".join(lines).encode("utf-8")


def canonical_hub_string(
    *,
    status: int,
    method: str,
    path: str,
    node_key: str,
    session_id: str,
    protocol_version: str,
    hub_seq: int,
    body_sha256: str,
    hub_id: str,
) -> bytes:
    """Exactly 10 LF-separated lines, no trailing newline (contract v1.0 §2)."""
    lines = [
        "FLEETWATCH-HUB-ED25519-V1",
        str(int(status)),
        method.upper(),
        path,
        node_key,
        session_id,
        protocol_version,
        str(int(hub_seq)),
        body_sha256,
        hub_id,
    ]
    return "\n".join(lines).encode("utf-8")


def canonical_join_string(
    *,
    invite_token_hash: str,
    hub_fingerprint: str,
    node_key: str,
    home_rel: str,
    public_key: str,
    ts: int,
    nonce: str,
    last_hub_seq: int,
) -> bytes:
    lines = [
        "FLEETWATCH-JOIN-V1",
        invite_token_hash,
        hub_fingerprint,
        node_key,
        home_rel,
        public_key,
        str(int(ts)),
        nonce,
        str(int(last_hub_seq)),
    ]
    return "\n".join(lines).encode("utf-8")


def protocol_header(value: str = "1.0") -> str:
    return value


def header_get(headers: Mapping[str, str], name: str) -> str | None:
    """Case-insensitive header lookup over plain mappings."""
    lowered = name.lower()
    for key, val in headers.items():
        if key.lower() == lowered:
            return val
    return None
