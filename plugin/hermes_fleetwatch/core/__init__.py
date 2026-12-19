"""Core primitives shared by every hermes-fleetwatch surface (stdlib only).

M0 ships the envelope contract from the design document: every signal is wrapped in a
dict that states *what was read*, *when*, and *whether the read can be trusted* — never a
bare value. ``empty`` therefore means "read succeeded, zero rows"; anything unreadable is
``unreachable`` (DESIGN §3.2).

The §3.3 taxonomy is enforced here rather than documented only, because a legality matrix
is the cheapest way to keep every collector honest (RV-M1 R-B2-2):

* every non-``ok``/non-``empty`` envelope carries exactly one :data:`ERROR_CODES` member
  plus a human ``reason``;
* ``empty`` carries ``code: null`` (a successful zero-row read is not an error);
* a code may only appear on the states DESIGN §3.3 assigns to it (``E_FAIL``-style drift
  raises :class:`ValueError` at construction time).

Collectors (snapshot, sqlite_ro, rules, redact, schema, resources, worktrees) land in M1.
"""

from __future__ import annotations

import time
from typing import Any, Final

__all__ = [
    "ENVELOPE_STATES",
    "PLATFORM_SKIP_SIGNALS",
    "is_platform_skip",
    "FleetwatchError",
    "ERROR_CODES",
    "ERROR_STATES",
    "SCHEMA_VERSION",
    "envelope",
    "legal_states",
]


class FleetwatchError(Exception):
    """A guard rail fired: the requested operation is outside the read-only contract.

    Raised by :func:`hermes_fleetwatch.core.proc.run_argv` for any command outside the
    runtime argv allowlist, so an audit sees a refusal instead of a spawn.
    """


SCHEMA_VERSION: Final = 1

#: FM-31f: signals whose ``unknown`` state can mean "the OS has no such channel"
#: rather than "the host is degraded" — the macOS ``ps`` environment gap behind the
#: dispatch guard, and a platform without ``getloadavg`` behind the cpu probe.
#: These are *not-applicable* readings: host-level aggregates
#: (:func:`hermes_fleetwatch.core.ops_view._host_block`, the fleet row ``state`` and
#: the tool envelope :func:`hermes_fleetwatch.mcp_server.tools._aggregate`) must skip
#: them, while per-section envelopes keep showing them. The code alone is not enough —
#: an emitter must not free itself from health voting by reusing the code — so the
#: signal name has to match too (defense in depth; the resources per-pid *failure*
#: branch therefore reports ``E_PARTIAL_NODE`` instead).
PLATFORM_SKIP_SIGNALS: Final = frozenset({"dispatch_guard.worker_env", "resources.cpu"})


def is_platform_skip(env: object) -> bool:
    """True when an envelope is a by-design missing OS probe channel, not a defect."""
    return (
        isinstance(env, dict)
        and env.get("code") == "E_PLATFORM_UNSUPPORTED"
        and str(env.get("signal")) in PLATFORM_SKIP_SIGNALS
    )


#: Legal values for ``envelope()["state"]``. ``empty`` is legal only after a successful
#: read returning zero rows; ``unreachable`` is never an alias for ``empty``.
ENVELOPE_STATES: Final[tuple[str, ...]] = ("ok", "stale", "unreachable", "empty", "unknown")

#: States that must carry a code: anything that is neither a clean read nor a clean
#: empty read is reporting a defect and has to say which one (§3.3 rule).
CODED_STATES: Final[frozenset[str]] = frozenset({"stale", "unreachable", "unknown"})

#: Error taxonomy, verbatim from DESIGN §3.3 (code -> the states it may annotate):
#: ``E_NOT_FOUND`` is a missing/not-regular/bad-header *path*, never a parse fault;
#: ``E_PLATFORM_UNSUPPORTED`` is a missing OS probe channel (macOS ``ps`` env), never
#: "no hits"; ``E_PARTIAL_NODE`` is the "mixed" row — per-signal states stay independent.
#: ``E_NOT_FOUND`` is unreachable for a scanned input, but DESIGN §3.1 mandates
#: ``unknown`` for a missing ``install_id`` (the node exists, its durable id does not),
#: so the code is legal on both states.
ERROR_STATES: Final[dict[str, tuple[str, ...]]] = {
    "E_TRANSPORT_TIMEOUT": ("unreachable",),
    "E_TRANSPORT_REFUSED": ("unreachable",),
    "E_AUTH_DENIED": ("unreachable",),
    "E_SCHEMA_MISMATCH": ("unknown",),
    "E_LOCK_ABSENT_RO_FAIL": ("unreachable",),
    "E_PARSE": ("unknown",),
    "E_NOT_FOUND": ("unreachable", "unknown"),
    # FM-32a.4.1: an allowlisted board whose database exists but could not be read (open
    # failure, corrupt file, schema the reader cannot prove). Distinct from ``E_NOT_FOUND``,
    # which is a board with no database at all: "there is nothing there" and "there is
    # something there I could not read" are different answers and must not collapse.
    "E_UNAVAILABLE": ("unreachable",),
    "E_PLATFORM_UNSUPPORTED": ("unknown",),
    "E_PID_REUSED": ("unknown",),
    "E_STALE_BUDGET": ("stale",),
    "E_JOURNAL_FULL": ("ok",),
    "E_PARTIAL_NODE": ENVELOPE_STATES,
    # M3a session surface (§5.9 rules 1-2): client-side refusals, added to the §3.3
    # vocabulary because §5.9 names them normatively. QA-001 (FM-34a) unified *profile*
    # denials onto ``E_NOT_FOUND`` so a hidden profile is indistinguishable from an absent
    # one; ``E_FORBIDDEN`` now only marks non-profile scope refusals (a board outside
    # ``boards.include``) and an unreadable cron directory. ``E_CURSOR_INVALID`` is an
    # untrustworthy pagination anchor (undecodable, wrong kind/scope/filter fingerprint,
    # or its anchor row is gone). Neither has a "clean read" reading, so they are coded
    # states, not ``empty``.
    "E_FORBIDDEN": ("unreachable",),
    "E_CURSOR_INVALID": ("unknown",),
    # FM-44 (DESIGN §5.9 rule 7): content continuation for one stored message. A stale
    # token is a defect of the caller's snapshot (restart from offset 0), and a withheld
    # tool body is a successful read that deliberately releases no body — the same
    # "more exists / nothing releasable here" disclosure as ``E_AGENT_LIMIT_TRUNCATED``.
    # ``E_CONTENT_BUDGET_TRUNCATED`` is the analogous budget annotation: the row exists and
    # the read succeeded, but its metadata alone fills ``response_budget_bytes``, so no
    # chunk can be served at this offset. It is deliberately distinct from stale, withheld,
    # denied and complete so a client stops instead of re-requesting the same offset (F1).
    "E_CONTENT_STALE": ("stale",),
    "E_CONTENT_WITHHELD": ("ok",),
    "E_CONTENT_BUDGET_TRUNCATED": ("ok",),
    # M3.1b (DESIGN §6.5.4): codes the derived host/gateway/agent layer can attach to a
    # signal. Row-only verdict codes (e.g. ``E_WAIT_UNBACKED`` on a ``stalled`` row) are
    # not envelope codes and live in ``core.ops_view.AGENT_REASON_CODES`` instead.
    "E_HOST_UNREACHABLE": ("unreachable",),
    "E_GATEWAY_UNKNOWN": ("unknown",),
    "E_GATEWAY_PID_AMBIGUOUS": ("unknown",),
    "E_VERSION_UNAVAILABLE": ("unknown",),
    "E_VERSION_STALE": ("stale",),
    "E_ACTIVITY_UNAVAILABLE": ("unknown",),
    "E_LAST_ACTIVITY_UNAVAILABLE": ("unknown",),
    "E_GOAL_CLOCK_MISSING": ("unknown",),
    "E_LOOP_CLOCK_MISSING": ("unknown",),
    "E_GOAL_SECTION_UNREADABLE": ("unknown", "stale"),
    "E_LOOP_SECTION_UNREADABLE": ("unknown", "stale"),
    "E_TASK_INDEX_UNREADABLE": ("unknown", "stale"),
    "E_AGENT_EVIDENCE_INSUFFICIENT": ("unknown",),
    # M3.4 (DESIGN §6.6.8): the agent inventory enforces a hard row limit per page. The
    # read itself succeeded and the returned rows are real, so this annotates ``ok`` —
    # it is a scope disclosure ("more exists"), not a defect.
    "E_AGENT_LIMIT_TRUNCATED": ("ok",),
    # M3.4 / FM-34b (DESIGN §6.6.8): no durable quota, credit or plan store exists anywhere
    # in local state, so ``fleet_provider_limits`` cannot observe a limit at all. The read
    # itself succeeded — it proved absence of a source — hence ``unknown``, not a defect.
    "E_LIMITS_NOT_OBSERVABLE": ("unknown",),
    # M3.2 (DESIGN §6.7.4): the three codes the kanban read API adds. The family is gated by
    # ``kanban.enabled``; disabled is a contract state, not a missing capability, so the
    # tools stay advertised and every call answers ``unknown``/``E_KANBAN_DISABLED``.
    "E_KANBAN_DISABLED": ("unknown",),
    #: A page trimmed by the response byte budget. The read succeeded and the rows are real,
    #: so — like ``E_AGENT_LIMIT_TRUNCATED`` — this annotates ``ok``: it discloses that more
    #: exists, it is not a defect.
    "E_KANBAN_LIMIT_TRUNCATED": ("ok",),
    #: A board slug resolved in more than one included home while the caller omitted ``home``.
    #: Refusing to guess is an ``unknown`` state, never a silent pick.
    "E_KANBAN_SCOPE_AMBIGUOUS": ("unknown",),
}

#: Closed vocabulary of codes, derived from the matrix so the two can never drift.
ERROR_CODES: Final[tuple[str, ...]] = tuple(ERROR_STATES)


def legal_states(code: str | None) -> tuple[str, ...]:
    """Return the states DESIGN §3.3 allows for ``code`` (all states for ``None``)."""
    if code is None:
        return ENVELOPE_STATES
    return ERROR_STATES[code]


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
    excluded_sources: int = 0,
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
        excluded_sources: How many inputs the collector had to skip while still returning
            a partial value (M3.1c F4). ``0`` omits the key entirely. This is *not* a
            state: the envelope vocabulary stays ``ok``/``empty``/``stale``/
            ``unreachable``/``unknown``. It exists so a consumer can tell a
            complete ``ok`` read from an ``ok`` read over a subset — absence proved on a
            subset does not prove absence overall (issue #11).

    Raises:
        ValueError: If ``state`` is unknown, ``code`` is not part of the published
            vocabulary, the ``(state, code)`` pair is not legal per DESIGN §3.3, a
            defect state is missing its code, or ``empty`` carries one.
    """
    if state not in ENVELOPE_STATES:
        raise ValueError(f"unknown envelope state {state!r}; expected one of {ENVELOPE_STATES}")
    if code is not None and code not in ERROR_STATES:
        raise ValueError(f"unknown error code {code!r}; expected one of {ERROR_CODES}")
    if code is not None and state not in ERROR_STATES[code]:
        raise ValueError(
            f"illegal (state, code) pair ({state!r}, {code!r}); "
            f"DESIGN §3.3 allows {ERROR_STATES[code]} for {code}"
        )
    if code is None and state in CODED_STATES:
        raise ValueError(
            f"state {state!r} must carry a code; DESIGN §3.3 requires exactly one "
            f"of {ERROR_CODES} on every non-ok, non-empty envelope"
        )
    if state == "empty" and code is not None:
        raise ValueError(
            f"state 'empty' must carry code None (successful zero-row read); got {code!r}"
        )

    built: dict[str, Any] = {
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
    if excluded_sources:
        # Additive, omission-default: an envelope that skipped inputs says so, and one that
        # read everything keeps the shape it always had.
        built["excluded_sources"] = int(excluded_sources)
    return built
