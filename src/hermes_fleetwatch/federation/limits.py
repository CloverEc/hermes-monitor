"""Provisional numeric limits from M5 contract v1.0 §6.

All values are provisional and need owner approval before a real-host install.
"""

from __future__ import annotations

from typing import Final

PROTOCOL_VERSION: Final = "1.1"
SUPPORTED_PROTOCOL_VERSIONS: Final = ("1.0", "1.1")
VALID_PROTOCOL_VERSIONS: Final = ("1.0", "1.1")

# Transport / cadence
LONG_POLL_WAIT_S: Final = 25
CONNECT_TIMEOUT_S: Final = 10
READ_TIMEOUT_S: Final = 35
HEARTBEAT_INTERVAL_S: Final = 30
HEARTBEAT_RATE_LIMIT: Final = 2  # per rolling 60s per credential
HELLO_RATE_LIMIT: Final = 2  # authenticated hellos per rolling 60s per credential
JOIN_RATE_LIMIT: Final = 5  # attempts per rolling 60s per source identity
CONSUMER_RATE_LIMIT: Final = 30  # requests per rolling 60s per consumer
RATE_WINDOW_S: Final = 60

# State machine
STALE_AFTER_S: Final = 90
UNREACHABLE_AFTER_S: Final = 180
ENROLLING_TIMEOUT_S: Final = 900
SUSPECT_HELLO_WINDOW_S: Final = 300
SUSPECT_ROLLBACK_WINDOW_S: Final = 600
SUSPECT_CLEAR_S: Final = 600
SUSPECT_THRESHOLD: Final = 3

# Replay / clocks
CLOCK_SKEW_S: Final = 30  # v1.1 RC-1: replay-store expiry is cad + CLOCK_SKEW_S
NONCE_CACHE_S: Final = 600  # 10 min > 2 * CLOCK_SKEW_S

# v1.1 continuation tokens (fwq2)
CURSOR_TTL_S: Final = 900
CURSOR_MAX_CHAIN_S: Final = 3600
CURSOR_ROTATION_OVERLAP_S: Final = 1200
CURSOR_MAX_TOKEN_LEN: Final = 4096
CURSOR_MAX_NODE_CHARS: Final = 2048

# v1.1 content caps
TASK_PAGE_BUDGET_BYTES: Final = 65536
NEW_VALUE_BUDGET_BYTES: Final = 65536
MAX_TITLE_CHARS: Final = 250
MAX_SESSION_TITLE_CHARS: Final = 200
MAX_LABEL_ENTRIES: Final = 16
MAX_LABEL_CHARS: Final = 64
MAX_AGENT_LIST_ENTRIES: Final = 16
MAX_AGENT_LIST_KEY_CHARS: Final = 32
MAX_AGENT_LIST_VALUE_CHARS: Final = 128
MAX_WHY_ENTRIES: Final = 8
MAX_WHY_CHARS: Final = 80
MAX_REDACTION_ENTRIES: Final = 8
MAX_REDACTION_CHARS: Final = 200

# Enrollment / credentials
INVITE_TTL_S: Final = 900
ROTATION_PERIOD_DAYS: Final = 90
ROTATION_OVERLAP_S: Final = 86400
AUTH_FAILURE_BACKOFF_S: Final = 300

# Backoff
BACKOFF_BASE_S: Final = 1
BACKOFF_CAP_S: Final = 60

# Sizes / queues / retention
MAX_REQUEST_BODY_BYTES: Final = 256 * 1024
SNAPSHOT_MAX_BYTES: Final = 64 * 1024
PAGE_MAX_BYTES: Final = 256 * 1024
PAGE_MAX_ITEMS: Final = 200
PENDING_REQUEST_QUEUE_MAX: Final = 64
REQUEST_TTL_S: Final = 20
SNAPSHOT_TTL_S: Final = 86400
AUDIT_RETENTION_S: Final = 30 * 86400
MAX_NODES: Final = 16
HUB_SEQ_BLOCK: Final = 1000
DEFAULT_BUDGET_BYTES: Final = PAGE_MAX_BYTES

#: Capability set advertised by this Hub implementation.
HUB_CAPABILITIES: Final = (
    "snapshot_delta",
    "on_demand_detail",
    "continuation",
    "session_search",
    "session_relations",
    "v11_kinds",
    "stopped_state",
)

#: Limits table returned in hello_ack/join_ack.
ACK_LIMITS: Final[dict[str, int]] = {
    "heartbeat_interval_s": HEARTBEAT_INTERVAL_S,
    "stale_after_s": STALE_AFTER_S,
    "unreachable_after_s": UNREACHABLE_AFTER_S,
    "poll_wait_s": LONG_POLL_WAIT_S,
    "snapshot_max_bytes": SNAPSHOT_MAX_BYTES,
    "page_max_bytes": PAGE_MAX_BYTES,
    "page_max_items": PAGE_MAX_ITEMS,
    "request_ttl_s": REQUEST_TTL_S,
    "pending_queue_max": PENDING_REQUEST_QUEUE_MAX,
    "snapshot_ttl_s": SNAPSHOT_TTL_S,
    "audit_retention_s": AUDIT_RETENTION_S,
    "max_nodes": MAX_NODES,
    "consumer_rate_limit_per_min": CONSUMER_RATE_LIMIT,
    "hub_seq_block": HUB_SEQ_BLOCK,
}
