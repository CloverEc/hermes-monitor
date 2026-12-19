"""Federation error taxonomy (M5 contract v1.0, §4).

Every wire failure is a coded ``E_*`` error.  Exceptions carry the code, the HTTP
status the Hub must return, and whether a retry is sensible.  Only
``E_RATE_LIMITED`` carries ``retry_after_s`` on the wire.
"""

from __future__ import annotations

from typing import Final

#: code -> (HTTP status, retryable)
ERROR_CODES: Final[dict[str, tuple[int, bool]]] = {
    "E_FEDERATION_DISABLED": (503, True),
    "E_AUTH_DENIED": (401, False),
    "E_REVOKED": (403, False),
    "E_INVITE_INVALID": (400, False),
    "E_INVITE_USED": (409, False),
    "E_INVITE_EXPIRED": (410, False),
    "E_PROTOCOL_UNSUPPORTED": (400, False),
    "E_PROTOCOL_VERSION_MISMATCH": (400, False),
    "E_CONSUMER_REVOKED": (401, False),
    "E_CURSOR_INVALID": (400, False),
    "E_AUTH_CONFIG_INVALID": (400, False),
    "E_VERSION_UNSUPPORTED": (426, False),
    "E_SCHEMA_MISMATCH": (422, False),
    "E_REPLAY": (401, False),
    "E_RATE_LIMITED": (429, True),
    "E_REQUEST_UNKNOWN": (404, False),
    "E_REQUEST_EXPIRED": (410, False),
    "E_NOT_FOUND": (404, False),
    "E_ALLOWLIST_DENIED": (403, False),
    "E_BODY_TOO_LARGE": (413, False),
    "E_BUDGET_EXCEEDED": (413, False),
    "E_QUEUE_FULL": (503, True),
    "E_POLICY_UNAVAILABLE": (503, True),
    "E_QUEUE_DEPTH_EXCEEDED": (413, False),
    "E_SESSION_UNKNOWN": (409, False),
    "E_NODE_KEY_COLLISION": (409, False),
    "E_HUB_FINGERPRINT_MISMATCH": (400, False),
    "E_TRANSPORT_TIMEOUT": (504, True),
    "E_TRANSPORT_REFUSED": (503, True),
    "E_TRANSPORT_UNAVAILABLE": (503, True),
    "E_STALE_BUDGET": (200, True),
    "E_PARTIAL_NODE": (200, True),
    "E_INTERNAL": (500, True),
}


class FederationError(Exception):
    """A coded federation failure."""

    def __init__(
        self,
        code: str,
        reason: str = "",
        *,
        retry_after_s: int | None = None,
        status: int | None = None,
    ) -> None:
        if code not in ERROR_CODES:
            raise ValueError(f"unknown federation error code {code!r}")
        default_status, retryable = ERROR_CODES[code]
        self.code = code
        self.reason = reason or code
        self.retryable = retryable
        self.retry_after_s = retry_after_s
        self.status = default_status if status is None else status
        super().__init__(f"{code}: {self.reason}")


def error_payload(
    code: str, reason: str, *, retry_after_s: int | None = None, request_id: str | None = None
) -> dict[str, object]:
    """Build the wire ``error`` message body (P3-NEW-R3-3 keeps retry_after_s optional)."""
    if code not in ERROR_CODES:
        code = "E_INTERNAL"
    _, retryable = ERROR_CODES[code]
    body: dict[str, object] = {
        "type": "error",
        "request_id": request_id,
        "code": code,
        "reason": reason or code,
        "retryable": retryable,
    }
    if code == "E_RATE_LIMITED":
        body["retry_after_s"] = retry_after_s
    return body
