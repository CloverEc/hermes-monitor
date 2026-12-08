"""Core primitives shared by every hermes-fleetwatch surface (stdlib only).

M0 ships the envelope contract from the design document: every signal is wrapped in a
dict that states *what was read*, *when*, and *whether the read can be trusted* — never a
bare value. ``empty`` therefore means "read succeeded, zero rows"; anything unreadable is
``unreachable`` (DESIGN §3.2), and every non-``ok`` envelope carries exactly one
``ERROR_CODES`` member plus a human ``reason`` (§3.3).

Collectors (snapshot, sqlite_ro, rules, redact, schema, resources, worktrees) land in M1.
"""

from __future__ import annotations

import time
from typing import Any, Final

__all__ = ["ENVELOPE_STATES", "ERROR_CODES", "SCHEMA_VERSION", "envelope"]

SCHEMA_VERSION: Final = 1

#: Legal values for ``envelope()["state"]``. ``empty`` is legal only after a successful
#: read returning zero rows; ``unreachable`` is never an alias for ``empty``.
ENVELOPE_STATES: Final[tuple[str, ...]] = ("ok", "stale", "unreachable", "empty", "unknown")

#: Error taxonomy, verbatim from DESIGN §3.3 (code -> intended state):
#: E_TRANSPORT_TIMEOUT/E_TRANSPORT_REFUSED/E_AUTH_DENIED/E_LOCK_ABSENT_RO_FAIL ->
#: unreachable; E_SCHEMA_MISMATCH/E_PARSE -> unknown; E_STALE_BUDGET -> stale;
#: E_JOURNAL_FULL -> ok (degraded); E_PARTIAL_NODE -> mixed (per-signal states kept).
ERROR_CODES: Final[tuple[str, ...]] = (
    "E_TRANSPORT_TIMEOUT",
    "E_TRANSPORT_REFUSED",
    "E_AUTH_DENIED",
    "E_SCHEMA_MISMATCH",
    "E_LOCK_ABSENT_RO_FAIL",
    "E_PARSE",
    "E_STALE_BUDGET",
    "E_JOURNAL_FULL",
    "E_PARTIAL_NODE",
)


def envelope(
    signal: str,
    value: Any = None,
    state: str = "unknown",
    source: str = "",
    reason: str = "",
    code: str | None = None,
    schema_version: int = SCHEMA_VERSION,
    read_at: int | None = None,
    staleness_s: int = 0,
) -> dict[str, Any]:
    """Build a DESIGN §3.2 envelope.

    Args:
        signal: Stable signal name (e.g. ``"kanban.boards"``).
        value: Payload; ``None`` means "no value" — never use ``[]`` to signal failure.
        state: One of :data:`ENVELOPE_STATES`.
        source: Path or URL the value was read from.
        reason: Human explanation, required for non-``ok`` states.
        code: One of :data:`ERROR_CODES`, or ``None``.
        schema_version: Envelope schema version.
        read_at: Epoch seconds of the read; defaults to now (injectable for tests).
        staleness_s: Age of the underlying data in seconds.

    Raises:
        ValueError: If ``state`` or ``code`` is not part of the published vocabulary.
    """
    if state not in ENVELOPE_STATES:
        raise ValueError(f"unknown envelope state {state!r}; expected one of {ENVELOPE_STATES}")
    if code is not None and code not in ERROR_CODES:
        raise ValueError(f"unknown error code {code!r}; expected one of {ERROR_CODES}")

    return {
        "signal": signal,
        "value": value,
        "source": source,
        "read_at": int(time.time()) if read_at is None else int(read_at),
        "staleness_s": int(staleness_s),
        "schema_version": int(schema_version),
        "state": state,
        "reason": reason,
        "code": code,
    }
