"""Message schemas and validation for wire protocol v1.0 (contract §3/§7)."""

from __future__ import annotations

from typing import Any, Final

from .errors import FederationError
from .limits import PAGE_MAX_ITEMS

NODE_TO_HUB_TYPES: Final = frozenset(
    {"join", "hello", "heartbeat", "snapshot", "snapshot_delta", "response", "error"}
)
HUB_TO_NODE_TYPES: Final = frozenset(
    {
        "join_ack",
        "hello_ack",
        "heartbeat_ack",
        "snapshot_ack",
        "request",
        "cancel",
        "revocation_notice",
        "error",
    }
)
ALL_TYPES: Final = NODE_TO_HUB_TYPES | HUB_TO_NODE_TYPES

V10_REQUEST_KINDS: Final = frozenset(
    {
        "task_detail",
        "task_comments",
        "task_events",
        "sessions_list",
        "session_messages",
        "session_search",
        "session_relations",
    }
)
V11_REQUEST_KINDS: Final = frozenset(
    {
        "boards_list",
        "tasks_list",
        "agents_list",
        "workers_list",
        "task_summary",
        "agent_summary",
        "session_detail",
    }
)
REQUEST_KINDS: Final = V10_REQUEST_KINDS | V11_REQUEST_KINDS
#: v1.1 kinds that page under a consumer `fwq2` continuation token.
V11_LISTING_KINDS: Final = frozenset({"boards_list", "tasks_list", "agents_list", "workers_list"})

RESPONSE_STATES: Final = frozenset({"ok", "stale", "unreachable", "empty", "unknown", "stopped"})
V10_RESPONSE_STATES: Final = frozenset({"ok", "stale", "unreachable", "empty", "unknown"})

VALID_PROTOCOL_VERSIONS: Final = ("1.0", "1.1")


def protocol_range(value: Any, field: str = "protocol_versions") -> tuple[str, str]:
    """Validate a contiguous v1.0-wire ``[min, max]`` version range."""
    if not (isinstance(value, list) and len(value) == 2 and all(isinstance(v, str) for v in value)):
        raise FederationError("E_SCHEMA_MISMATCH", f"{field} must be [min, max]")
    low, high = value[0], value[1]
    if low not in VALID_PROTOCOL_VERSIONS or high not in VALID_PROTOCOL_VERSIONS:
        raise FederationError("E_SCHEMA_MISMATCH", f"{field} contains an unknown version")
    if VALID_PROTOCOL_VERSIONS.index(low) > VALID_PROTOCOL_VERSIONS.index(high):
        raise FederationError("E_SCHEMA_MISMATCH", f"{field} must be ascending")
    return low, high


def highest_common(peer_range: tuple[str, str], local_range: tuple[str, str]) -> str | None:
    """Highest protocol version present in both contiguous ranges."""
    peer = set(
        VALID_PROTOCOL_VERSIONS[
            VALID_PROTOCOL_VERSIONS.index(peer_range[0]) : VALID_PROTOCOL_VERSIONS.index(
                peer_range[1]
            )
            + 1
        ]
    )
    local = set(
        VALID_PROTOCOL_VERSIONS[
            VALID_PROTOCOL_VERSIONS.index(local_range[0]) : VALID_PROTOCOL_VERSIONS.index(
                local_range[1]
            )
            + 1
        ]
    )
    common = peer & local
    if not common:
        return None
    return max(common, key=VALID_PROTOCOL_VERSIONS.index)


def kinds_for_version(version: str) -> frozenset[str]:
    return V10_REQUEST_KINDS if version == "1.0" else REQUEST_KINDS


def states_for_version(version: str) -> frozenset[str]:
    return V10_RESPONSE_STATES if version == "1.0" else RESPONSE_STATES


_REQUIRED: Final[dict[str, tuple[str, ...]]] = {
    "join": (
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
    ),
    "hello": (
        "type",
        "protocol_versions",
        "schema_version",
        "node_key",
        "node_key_scope",
        "home_rel",
        "hostname",
        "hermes_version",
        "fleetwatch_version",
        "capabilities",
        "last_hub_seq",
    ),
    "heartbeat": (
        "type",
        "session_id",
        "node_time",
        "last_revision",
        "collector_role",
        "state_summary",
        "last_hub_seq",
    ),
    "snapshot": ("type", "session_id", "revision", "read_at", "sections"),
    "snapshot_delta": ("type", "session_id", "base_revision", "revision", "sections", "removed"),
    "response": (
        "type",
        "request_id",
        "state",
        "code",
        "reason",
        "value",
        "read_at",
        "next_cursor",
        "has_more",
        "truncated",
        "redaction",
        "bytes",
    ),
    "cancel": ("type", "request_id", "reason"),
    "revocation_notice": ("type", "target_kind", "target_id", "revocation_epoch", "reason"),
    "request": ("type", "request_id", "kind", "params", "page", "budget_bytes", "deadline_s"),
    "error": ("type", "code", "reason", "request_id", "retryable"),
    "hello_ack": (
        "type",
        "protocol_version",
        "hub_id",
        "hub_public_key",
        "hub_fingerprint",
        "session_id",
        "limits",
        "capabilities",
    ),
    "heartbeat_ack": ("type", "hub_time", "revocation_epoch"),
    "snapshot_ack": ("type", "revision", "accepted", "request_full"),
    "join_ack": (
        "type",
        "credential_id",
        "hub_id",
        "hub_public_key",
        "hub_fingerprint",
        "protocol_version",
        "limits",
    ),
}


def validate_message(obj: Any, *, direction: str | None = None) -> dict[str, Any]:
    """Validate the envelope and required fields of one wire message.

    Unknown extra fields are ignored for forward compatibility; unknown types,
    unknown request kinds and missing required fields are rejected with coded errors.
    """
    if not isinstance(obj, dict):
        raise FederationError("E_SCHEMA_MISMATCH", "message must be a JSON object")
    mtype = obj.get("type")
    if not isinstance(mtype, str) or not mtype:
        raise FederationError("E_SCHEMA_MISMATCH", "message.type is required")
    if direction == "node_to_hub" and mtype not in NODE_TO_HUB_TYPES:
        raise FederationError("E_SCHEMA_MISMATCH", f"message type {mtype!r} is not valid node->hub")
    if direction == "hub_to_node" and mtype not in HUB_TO_NODE_TYPES:
        raise FederationError("E_SCHEMA_MISMATCH", f"message type {mtype!r} is not valid hub->node")
    if mtype not in ALL_TYPES:
        raise FederationError("E_SCHEMA_MISMATCH", f"unknown message type {mtype!r}")
    for field in _REQUIRED.get(mtype, ("type",)):
        if field not in obj:
            raise FederationError("E_SCHEMA_MISMATCH", f"{mtype}.{field} is required")
    if mtype == "request":
        kind = obj.get("kind")
        if not isinstance(kind, str) or kind not in REQUEST_KINDS:
            raise FederationError("E_REQUEST_UNKNOWN", f"unknown request kind {kind!r}")
        page = obj.get("page")
        if not isinstance(page, dict):
            raise FederationError("E_SCHEMA_MISMATCH", "request.page must be an object")
        limit = page.get("limit", 50)
        if (
            not isinstance(limit, int)
            or isinstance(limit, bool)
            or not 1 <= limit <= PAGE_MAX_ITEMS
        ):
            raise FederationError(
                "E_SCHEMA_MISMATCH", f"request.page.limit must be an integer 1..{PAGE_MAX_ITEMS}"
            )
        budget = obj.get("budget_bytes")
        if not isinstance(budget, int) or isinstance(budget, bool) or budget < 1:
            raise FederationError("E_SCHEMA_MISMATCH", "request.budget_bytes must be positive")
    if mtype == "response":
        state = obj.get("state")
        if state not in RESPONSE_STATES:
            raise FederationError("E_SCHEMA_MISMATCH", f"unknown response state {state!r}")
        if not isinstance(obj.get("request_id"), str) or not obj["request_id"]:
            raise FederationError(
                "E_SCHEMA_MISMATCH", "response.request_id must be a non-empty string"
            )
    if mtype == "error":
        code = obj.get("code")
        if not isinstance(code, str) or not code.startswith("E_"):
            raise FederationError("E_SCHEMA_MISMATCH", "error.code must be an E_* string")
    if mtype == "snapshot":
        if not isinstance(obj.get("sections"), dict):
            raise FederationError("E_SCHEMA_MISMATCH", "snapshot.sections must be an object")
        if contains_full_text(obj["sections"]):
            raise FederationError(
                "E_SCHEMA_MISMATCH", "snapshot sections must not contain full-text fields"
            )
    if mtype == "snapshot_delta":
        if not isinstance(obj.get("sections"), dict):
            raise FederationError("E_SCHEMA_MISMATCH", "snapshot_delta.sections must be an object")
        if contains_full_text(obj["sections"]):
            raise FederationError(
                "E_SCHEMA_MISMATCH", "snapshot_delta sections must not contain full-text fields"
            )
        removed = obj.get("removed")
        if not isinstance(removed, list) or any(not isinstance(x, str) for x in removed):
            raise FederationError(
                "E_SCHEMA_MISMATCH", "snapshot_delta.removed must be a list of strings"
            )
    if mtype == "hello":
        protocol_range(obj.get("protocol_versions"), "hello.protocol_versions")
    if mtype == "join" and "protocol_versions" in obj:
        protocol_range(obj.get("protocol_versions"), "join.protocol_versions")
    if mtype == "response":
        worker_state = obj.get("worker_state")
        if worker_state is not None and worker_state not in (
            "active_claim",
            "stopped",
            "unknown",
            "unavailable",
        ):
            raise FederationError("E_SCHEMA_MISMATCH", "unknown worker_state")
        if obj.get("state") == "stopped" or worker_state == "stopped":
            evidence = obj.get("stop_evidence")
            if not isinstance(evidence, dict) or not evidence:
                raise FederationError("E_SCHEMA_MISMATCH", "stopped requires durable stop_evidence")
    return obj


_FULL_TEXT_KEYS = frozenset(
    {
        "body",
        "bodies",
        "comment",
        "comments",
        "comment_body",
        "events",
        "message",
        "messages",
        "message_body",
        "transcript",
        "transcripts",
        "search_results",
        "tool_calls",
        "tool_results",
    }
)


def contains_full_text(value: Any) -> bool:
    """True when a nested payload carries fields reserved for full-text detail."""
    if isinstance(value, dict):
        for key, child in value.items():
            if isinstance(key, str) and key.lower() in _FULL_TEXT_KEYS:
                return True
            if contains_full_text(child):
                return True
    elif isinstance(value, list):
        return any(contains_full_text(item) for item in value)
    return False


def strip_full_text(value: Any) -> Any:
    """Remove full-text fields from summary payloads before redaction/storage."""
    if isinstance(value, dict):
        return {
            key: strip_full_text(child)
            for key, child in value.items()
            if not (isinstance(key, str) and key.lower() in _FULL_TEXT_KEYS)
        }
    if isinstance(value, list):
        return [strip_full_text(item) for item in value]
    return value


def encode_json(obj: Any) -> bytes:
    """Compact UTF-8 JSON used for all signed bodies."""
    import json

    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False, sort_keys=True).encode(
        "utf-8"
    )
