"""Tool implementations for the hermes-fleetwatch MCP server (DESIGN §6.2/§6.3).

This module is the *whole* behaviour of the MCP surface, expressed as plain functions that
take a :class:`hermes_fleetwatch.core.config.Config` and return a §3.2 envelope as a dict.
It imports **nothing outside the standard library and ``hermes_fleetwatch.core``** so the
tool semantics can be tested without the ``mcp`` extra installed; only
:mod:`hermes_fleetwatch.mcp_server.server` touches the SDK.

Design notes:

* No subprocesses and no shell. ``fleet_snapshot``/``fleet_findings``/``fleet_status`` call
  the same core collectors the CLI calls (:func:`core.snapshot.collect_local`,
  :mod:`core.rules`), and the four session tools call :class:`core.sessions.SessionsApi`.
  There is exactly one implementation of each read.
* Everything returned is redacted again at this boundary. The session facade already
  redacts, but snapshot/findings text (log tails, config echoes, task titles) does not pass
  through it upstream, so the MCP layer must not be the place where a secret escapes.
* A coded envelope (``E_FORBIDDEN``, ``insufficient_evidence``, a firing verdict) is a
  **result**, not a transport failure: it is returned as data with ``isError`` false by
  the server. Only an unexpected internal exception becomes a protocol-level error.
"""

from __future__ import annotations

import functools
import hashlib
import json
import re
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any, Final

from hermes_fleetwatch.core import SCHEMA_VERSION, envelope, identity, is_platform_skip
from hermes_fleetwatch.core.config import Config
from hermes_fleetwatch.core.kanban_ro import (
    KANBAN_SIGNAL_BOARDS,
    KANBAN_SIGNAL_TASK_COMMENTS,
    KANBAN_SIGNAL_TASK_DETAIL,
    KANBAN_SIGNAL_TASK_EVENTS,
    KANBAN_SIGNAL_TASKS,
    KANBAN_SIGNAL_WORKERS,
    MAX_LIMIT,
    TASK_COMMENT_BODY_CHARS,
    TASK_DETAIL_BODY_CHARS,
    TASK_DETAIL_LINK_LIMIT,
    TASK_PAGE_BUDGET_BYTES,
    TASK_PAGE_LIMIT,
    WORKER_LIVENESS_CAVEAT,
    KanbanError,
    discover_boards,
    list_task_page,
    read_board_snapshot,
    read_task_comments,
    read_task_detail,
    read_task_events,
    read_workers,
)
from hermes_fleetwatch.core.nodes import mark_collisions, node_id, read_install_id
from hermes_fleetwatch.core.ops_view import build_ops_view
from hermes_fleetwatch.core.profile_scope import ProfileGate
from hermes_fleetwatch.core.providers import ProvidersApi
from hermes_fleetwatch.core.redact import REDACTED, redact_obj, redact_text
from hermes_fleetwatch.core.sessions import SessionsApi
from hermes_fleetwatch.core.snapshot import (
    LocalFleetSnapshot,
    NodeSnapshot,
    Snapshot,
    collect_local,
    iter_envelopes,
)
from hermes_fleetwatch.core.usage import UsageApi

__all__ = [
    "TOOL_NAMES",
    "guard_internal_errors",
    "findings_document",
    "fleet_info_document",
    "kanban_boards_document",
    "kanban_task_comments_document",
    "kanban_task_detail_document",
    "kanban_task_events_document",
    "kanban_tasks_document",
    "kanban_workers_document",
    "session_messages_document",
    "session_relations_document",
    "session_search_document",
    "sessions_list_document",
    "usage_document",
    "agents_document",
    "providers_document",
    "provider_limits_document",
    "snapshot_document",
    "status_document",
]

#: Tool names in registration order; ``tests/test_mcp_server.py`` asserts this equals the
#: advertised tool list *and* the schema files under ``hermes_fleetwatch/schema``.
TOOL_NAMES: Final[tuple[str, ...]] = (
    "fleet_snapshot",
    "fleet_findings",
    "fleet_status",
    "fleet_sessions",
    "fleet_session_messages",
    "fleet_session_search",
    "fleet_session_relations",
    "fleet_usage",
    "fleet_agents",
    "fleet_providers",
    "fleet_provider_limits",
    "fleet_boards",
    "fleet_tasks",
    "fleet_task_detail",
    "fleet_task_comments",
    "fleet_task_events",
    "fleet_workers",
    "fleet_info",
)

#: States that make a whole-document read "not clean" even when the document is returned.
_BAD_ORDER: Final[tuple[str, ...]] = ("unreachable", "unknown", "stale")

#: Response byte budget for ``fleet_boards``. Small in practice (one row per allowlisted
#: board), but bounded for the same reason as task pages: a document's size must not
#: depend on how the operator wrote the config.
_KANBAN_BOARDS_BUDGET_BYTES: Final = 65536

#: Response byte budget for one ``fleet_task_detail`` document. The body excerpt is
#: already capped at :data:`TASK_DETAIL_BODY_CHARS`; this is the outer guard for the whole
#: row, and the body is dropped (not silently clipped again) when the row alone exceeds it.
_KANBAN_DETAIL_BUDGET_BYTES: Final = 65536

#: Response byte budget for one ``fleet_task_comments``/``fleet_task_events`` document.
#: Same 65,536-byte ceiling as task pages and task detail: bodies (comments) are withheld
#: first, then the oldest rows, until the delivered envelope fits.
_KANBAN_CHILD_BUDGET_BYTES: Final = 65536


def _now(read_at: int | None = None) -> int:
    """Epoch seconds for the envelope, injectable so tests are not clock-dependent."""
    return int(time.time()) if read_at is None else int(read_at)


# --- redaction ---------------------------------------------------------------------


class _BoundaryRedactor:
    """Built-in redaction, path scrubbing, and ``redaction.extra_patterns``.

    Q1b C4: every string a tool emits also passes :meth:`ProfileGate.scrub_paths`, so a
    ``profiles/<denied>/`` segment becomes ``profiles/<redacted>/`` no matter which
    collector produced it (findings evidence, worktree rows, error text, …).  One hook at
    the serialization boundary is what makes the sweep 17-tools-wide instead of per-field.
    """

    def __init__(self, patterns: Sequence[str] = (), denied: Iterable[str] = ()) -> None:
        compiled: list[re.Pattern[str]] = []
        for pattern in patterns:
            try:
                compiled.append(re.compile(pattern))
            except re.error:
                # Bad patterns are a config defect; they must never disable the built-ins.
                continue
        self._patterns = compiled
        self._gate = ProfileGate()
        self._denied = tuple(name for name in denied if isinstance(name, str) and name)

    def __call__(self, obj: Any) -> Any:
        out = redact_obj(obj)
        if self._denied:
            out = self._scrub(out)
        if not self._patterns:
            return out
        return _apply(out, self._patterns)

    def _scrub(self, obj: Any) -> Any:
        if isinstance(obj, str):
            return self._gate.scrub_paths(obj, self._denied)
        if isinstance(obj, dict):
            return {key: self._scrub(value) for key, value in obj.items()}
        if isinstance(obj, (list, tuple)):
            return [self._scrub(item) for item in obj]
        return obj


def _apply(obj: Any, patterns: Sequence[re.Pattern[str]]) -> Any:
    if isinstance(obj, str):
        text = redact_text(obj)
        for pattern in patterns:
            text = pattern.sub(REDACTED, text)
        return text
    if isinstance(obj, dict):
        return {key: _apply(value, patterns) for key, value in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_apply(item, patterns) for item in obj]
    return obj


def _redactor(cfg: Config) -> _BoundaryRedactor:
    return _BoundaryRedactor(cfg.redaction.extra_patterns, _denied_profiles(cfg))


def _denied_profiles(cfg: Config) -> frozenset[str]:
    """Profile names present under a configured home that ``sessions.allow_profiles`` denies."""
    gate = ProfileGate.from_config(cfg)
    denied: set[str] = set()
    for home in cfg.homes:
        denied |= gate.denied_in(home)
    return frozenset(denied)


def _board_value(cfg: Config, value: Any) -> Any:
    """Redact a board payload and null-collapse identity columns naming hidden profiles.

    QA-001: ``assignee``/``actor``/``author``/``trigger`` columns can name a profile the
    allowlist hides. Such a cell becomes ``None`` — the same shape an unassigned task or an
    anonymous event already uses — so the column cannot be read as an existence oracle.

    The top-level ``filters`` block is exempt: it mirrors the caller's own arguments
    verbatim, so echoing a hidden name there tells the caller nothing it did not send.  It
    must stay byte-for-byte the same for a *denied* and a *never-existing* filter, which is
    what makes the two answers indistinguishable (F1).
    """
    gate = ProfileGate.from_config(cfg)
    denied = _denied_profiles(cfg)
    collapsed = gate.collapse_board_fields(value, denied)
    if isinstance(collapsed, dict) and isinstance(value, dict) and "filters" in value:
        collapsed["filters"] = value["filters"]
    return _BoundaryRedactor(cfg.redaction.extra_patterns, denied)(collapsed)


def guard_internal_errors(fn: Callable[..., Any], cfg: Config) -> Callable[..., Any]:
    """Redact an unexpected exception before the SDK turns it into ``isError`` text (M3b-m2).

    Every normal result already passes through :func:`_redactor`; the raised-exception path
    did not, so ``str(exc)`` — a driver message, a path, a DSN — reached the client verbatim.
    The re-raised ``RuntimeError`` carries the redacted, length-bounded text; the original is
    dropped (``from None``) so it cannot reappear in a chained traceback on the wire.
    """
    redactor = _redactor(cfg)

    @functools.wraps(fn)
    def guarded(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001 - the boundary must convert everything
            masked = redactor(str(exc))
            text = masked if isinstance(masked, str) else str(masked)
            message = text.replace("\n", " ")[:400]
            raise RuntimeError(f"internal error in {fn.__name__}: {message}") from None

    return guarded


# --- snapshot / findings / status ---------------------------------------------------


def _nodes(snapshot: Snapshot) -> list[NodeSnapshot]:
    if isinstance(snapshot, LocalFleetSnapshot):
        return list(snapshot.nodes)
    return [snapshot]


def _source_label(snapshot: Snapshot) -> str:
    nodes = _nodes(snapshot)
    if len(nodes) == 1:
        return str(nodes[0].home)
    return f"{len(nodes)} homes"


def _aggregate(snapshot: Snapshot) -> tuple[str, str | None, str | None]:
    """Collapse per-signal states into one envelope state/code/reason."""
    envs = list(iter_envelopes(snapshot))
    if not envs:
        return "empty", None, ""
    #: FM-31f (review M1): one health aggregate everywhere. By-design platform skips
    #: (macOS ps-env gaps etc.) are not-applicable readings, so they vote in neither
    #: this envelope state nor the per-node row state below — ``host_state`` and the
    #: row ``state`` stay consistent instead of one masking the other.
    envs = [item for item in envs if not is_platform_skip(item)]
    if not envs:
        return "empty", None, ""
    states = {str(item.get("state")) for item in envs}
    for bad in _BAD_ORDER:
        if bad in states:
            count = sum(1 for item in envs if item.get("state") == bad)
            return bad, "E_PARTIAL_NODE", f"{count} of {len(envs)} signals are {bad}"
    return "ok", None, None


def _collect(cfg: Config, *, tmp_root: Path | None, now: int | None) -> Snapshot:
    return collect_local(cfg, tmp_root=tmp_root, now=now)


def snapshot_document(
    cfg: Config,
    *,
    all_findings: bool = False,
    node: str | None = None,
    tmp_root: Path | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """Whole-fleet snapshot document wrapped in an envelope (``fleet_snapshot``)."""
    scoped, reason = _scope_home(cfg, node)
    if scoped is None:
        return _refused("fleet.snapshot", reason or "no home selected")
    snapshot = _collect(scoped, tmp_root=tmp_root, now=now)
    state, code, why = _aggregate(snapshot)
    # One document shape regardless of how many homes are configured: a single-home run is
    # wrapped in ``homes`` so a client never has to branch on the top-level keys.
    if isinstance(snapshot, LocalFleetSnapshot):
        payload = snapshot.to_dict(all_findings=all_findings)
    else:
        payload = LocalFleetSnapshot(
            nodes=[snapshot], config_echo=snapshot.config_echo, read_at=snapshot.read_at
        ).to_dict(all_findings=all_findings)
    return envelope(
        "fleet.snapshot",
        value=_redactor(cfg)(payload),
        state=state,
        code=code,
        reason=why or "",
        source=_source_label(snapshot),
        read_at=int(payload.get("read_at", 0)) or None,
    )


def findings_document(
    cfg: Config,
    *,
    all_findings: bool = False,
    node: str | None = None,
    limit: int | None = None,
    tmp_root: Path | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """M2a rule verdicts as an envelope, separated by lifecycle status (M3.1c).

    Every row is returned, ordered ``ongoing`` → ``indeterminate`` → ``resolved``. The three
    statuses are three different reasons to look: ``ongoing`` is a live problem,
    ``indeterminate`` is a blind spot (the rule evaluated ``ok``, or errored, while at least
    one feeding signal was unreadable or had to exclude a source — e.g. ``worker_stalled``
    with ``boards.tasks`` unreachable, or a ``state.db`` excluded from an otherwise ``ok``
    goals read — so "nothing visible" is not "nothing wrong"), and ``resolved`` is evidence
    that the anomaly happened and has since been cleared. Dropping any of them would hide
    either a problem or the evidence it existed, so the default view is the full view and
    ``all_findings`` is kept for wire compatibility without changing the row set.
    (``snapshot_document`` still follows its older rule and hides ``state == "ok"`` rows
    unless ``all_findings`` is set, reporting the suppressed count in ``findings_ok_count``.)

    Rows are ordered so a ``limit`` cap truncates cleared history first. That is an ordering
    guarantee, not a promise that no live row is ever left out: when ongoing + indeterminate
    rows alone exceed ``limit`` the response is a prefix. The cut is never silent — ``counts``
    tallies every row (per ``state`` and per ``status``) before the cap, ``truncated`` is true,
    and ``total`` is returned so ``counts.ongoing + counts.indeterminate > total`` reveals it.
    This tool does not page.
    """
    scoped, reason = _scope_home(cfg, node)
    if scoped is None:
        return _refused("fleet.findings", reason or "no home selected")
    snapshot = _collect(scoped, tmp_root=tmp_root, now=now)
    records: list[dict[str, Any]] = []
    identity_blocks: list[dict[str, Any]] = []
    for item in _nodes(snapshot):
        # Keep every lifecycle status: ``ongoing`` is a live problem, ``indeterminate`` is a
        # blind spot (an ``ok`` verdict computed over partial coverage), ``resolved`` is
        # evidence that was cleared. Dropping any of them would hide a signal, so
        # ``all_findings`` is a compatibility echo rather than a filter.
        # FM-39: each row carries the same identity block as ``value.node`` in snapshot.
        identity = _identity_block(item.node.get("value") if isinstance(item.node, dict) else None)
        identity_blocks.append(identity)
        for finding in item.findings:
            record = dict(finding)
            record["identity"] = identity
            records.append(record)
    mark_collisions(identity_blocks)
    # Live problems first, cleared history last: a ``limit`` cap reaches resolved rows first,
    # and a cap smaller than the live rows is visible as counts > total plus ``truncated``.
    order = {"ongoing": 0, "indeterminate": 1, "resolved": 2}
    records.sort(key=lambda record: order.get(str(record.get("status")), 1))
    counts = {"firing": 0, "insufficient_evidence": 0, "ok": 0}
    lifecycle = {"ongoing": 0, "resolved": 0, "indeterminate": 0}
    for record in records:
        key = str(record.get("state", "ok"))
        counts[key] = counts.get(key, 0) + 1
        status = str(record.get("status", "indeterminate"))
        lifecycle[status] = lifecycle.get(status, 0) + 1
    counts.update(lifecycle)
    truncated = False
    if limit is not None and 0 < int(limit) < len(records):
        records = records[: int(limit)]
        truncated = True
    state, code, why = _aggregate(snapshot)
    read_at = int(snapshot.read_at)
    return envelope(
        "fleet.findings",
        value=_redactor(cfg)(
            {
                "findings": records,
                "counts": counts,
                "total": len(records),
                "truncated": truncated,
                "all_findings": all_findings,
            }
        ),
        state=state,
        code=code,
        reason=why or "",
        source=_source_label(snapshot),
        read_at=read_at,
    )


def status_document(
    cfg: Config,
    *,
    node: str | None = None,
    board: str | None = None,
    limit: int | None = None,
    tmp_root: Path | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """Per-node topology/verdict summary (``fleet_status``, DESIGN §6.3).

    ``board`` narrows each row's inventory to that slug and ``limit`` caps the rows; both are
    echoed in ``value.filters``. There is deliberately no ``since`` here: status reads the
    present, so a time window is meaningless — history belongs to ``fleet_findings`` and the
    session tools, and a freshness floor would need an error code DESIGN §3.2 never defines.

    A ``board`` filter that does not match ``boards.include`` is never echoed (RV-M1 R-B4-1,
    m3s-M1): reflecting an out-of-scope slug back would confirm the caller's guess about a
    board this scope may not read, so ``value.filters.board`` is null in that case — exactly
    how :func:`core.snapshot._safe_config` suppresses an out-of-scope current-board pointer.
    ``value.filters_note == "board_out_of_scope"`` keeps the two "no board filter" states
    distinguishable: a requested filter that was denied is not the same as no filter at all.
    """
    scoped, reason = _scope_home(cfg, node)
    if scoped is None:
        return _refused("fleet.status", reason or "no home selected")
    # Whether the caller asked for a board the scope cannot surface. Decided here (before the
    # rows are built) so both the row inventory and the echo use the same answer.
    board_denied = board is not None and not cfg.boards.matches(board)
    snapshot = _collect(scoped, tmp_root=tmp_root, now=now)
    rows: list[dict[str, Any]] = []
    for item in _nodes(snapshot):
        envs = list(iter_envelopes(item))
        states = [str(env.get("state")) for env in envs if not is_platform_skip(env)]
        node_id = str(item.node.get("value", {}).get("node_id") or item.home)
        row: dict[str, Any] = {
            "node": node_id,
            # FM-39: the same identity block snapshot publishes at ``value.node``.
            "identity": _identity_block(item.node.get("value")),
            "home": item.home,
            "state": _worst(states),
            "signals": len(states),
            "unreachable": states.count("unreachable"),
            "unknown": states.count("unknown"),
            "stale": states.count("stale"),
            "boards": sorted(slug for slug in item.boards if board is None or slug == board),
            # m31a: the published section is ``{"profiles": envelope}`` and its rows live at
            # ``envelope.value.profiles`` (core.profiles.collect_profiles) — there is no
            # ``items`` key, so the pre-m31 builder only ever produced ``[]``. The state
            # field is emitted alongside so an empty list is never mistaken for a
            # verified-empty inventory: ``ok``/``empty`` mean the list is the collector's
            # answer, anything else means the section could not be read. (``boards`` is not
            # analogous: its slugs come from directory enumeration, so its inventory stays
            # populated even when a board's envelopes are unreachable — the unknown there is
            # carried by the row's ``state``/``unreachable`` counters, not by an empty list.)
            "profiles": _profile_names(item.profiles),
            "profiles_state": _section_state(item.profiles, "profiles"),
            "verdicts": {
                "firing": sum(1 for f in item.findings if f.get("state") == "firing"),
                "insufficient_evidence": sum(
                    1 for f in item.findings if f.get("state") == "insufficient_evidence"
                ),
                "ok": sum(1 for f in item.findings if f.get("state") == "ok"),
            },
        }
        # M3.1b (§6.5): additive operational view derived from the collectors already in
        # the snapshot — no new probe runs here. ``host`` is the M4 hook: a remote node's
        # rows carry the same shape, only ``name`` differs.
        ops = build_ops_view(item, cfg, now=int(item.read_at), tmp_root=tmp_root)
        row["host"] = ops["host"]["name"]
        row["host_state"] = ops["host"]["host_state"]
        row["host_reason"] = ops["host"]["health"]
        row["gateway_verdict"] = ops["gateway"]
        row["profile_activity"] = ops["profile_activity"]
        row["agents"] = ops["agents"]
        row["agents_total"] = ops["agents_total"]
        row["agents_shown"] = ops["agents_shown"]
        row["agents_state"] = ops["agents_state"]
        row["agents_truncated"] = ops["agents_truncated"]
        row["agents_truncated_reason"] = ops["agents_truncated_reason"]
        row["agents_next_action"] = ops["agents_next_action"]
        rows.append(row)
    effective_limit = max(1, min(int(limit), 1000)) if limit is not None else None
    truncated = effective_limit is not None and len(rows) > effective_limit
    if effective_limit is not None:
        rows = rows[:effective_limit]
    state, code, why = _aggregate(snapshot)
    value: dict[str, Any] = {
        "nodes": rows,
        "count": len(rows),
        "filters": {
            "node": node,
            # An out-of-scope board is not echoed back (see the docstring); the marker below
            # lets a caller tell "no filter" apart from "filter denied".
            "board": None if board_denied else board,
            "limit": effective_limit,
            "truncated": truncated,
        },
    }
    if board_denied:
        value["filters_note"] = "board_out_of_scope"
    return envelope(
        "fleet.status",
        value=_redactor(cfg)(value),
        state=state,
        code=code,
        reason=why or "",
        source=_source_label(snapshot),
        read_at=int(snapshot.read_at),
    )


# --- self-identity (FM-35) -----------------------------------------------------------

#: Byte ceiling for one ``fleet_info`` document; identity is a handful of scalars and must
#: never grow with the fleet. The guard below trims only the free-text reason.
_FLEET_INFO_BUDGET_BYTES: Final = 2048

_FLEET_INFO_REASON_CHARS: Final = 160


def _clip_reason(reason: str) -> str:
    """Trim free text to the budget at a word boundary, never mid-word (round-2 review)."""
    if len(reason) <= _FLEET_INFO_REASON_CHARS:
        return reason
    clipped = reason[:_FLEET_INFO_REASON_CHARS]
    cut = clipped.rfind(" ")
    return clipped if cut <= 0 else clipped[:cut]


def _tools_fingerprint() -> dict[str, Any]:
    """``tool_count`` plus a SHA-256 over the sorted advertised names (no schemas)."""
    names = sorted(TOOL_NAMES)
    return {
        "tool_count": len(names),
        "tools_sha256": hashlib.sha256("\n".join(names).encode("utf-8")).hexdigest(),
        "tools_schema_version": SCHEMA_VERSION,
    }


def fleet_info_document(cfg: Config, *, read_at: int | None = None) -> dict[str, Any]:
    """The running FleetWatch process's own version, build commit and start instant (FM-35).

    Deliberately **not** a projection of ``fleet_status``: the Hermes gateway version/commit
    there comes from ``gateway_state.json`` and describes the thing being monitored. This is
    the observer's identity — the FleetWatch distribution version, the commit the *running*
    package was imported from (captured once at import, never re-read per call), and the
    process start instant. Merging the two would make a drifted monitor look like a drifted
    gateway.

    Every unobservable fact is ``None`` with a short path-free ``build_reason``; a non-git
    tree never gets a plausible SHA, and no absolute path, user, profile, board or credential
    is included. The value is re-redacted at the boundary like every other tool.
    """
    ident = identity.identity()
    fingerprint = _tools_fingerprint()
    value: dict[str, Any] = {
        "fleetwatch_version": ident.version,
        "version_source": ident.version_source,
        "build_kind": ident.build_kind,
        "commit_sha": ident.commit_sha,
        "dirty": ident.dirty,
        "build_reason": _clip_reason(ident.reason),
        "started_at_epoch": ident.started_at_epoch,
        "started_at_iso": identity.started_at_iso(ident.started_at_epoch),
        **fingerprint,
    }
    state = "ok"
    code: str | None = None
    reason = ""
    if ident.version is None or ident.build_kind == "unknown":
        state = "unknown"
        code = "E_VERSION_UNAVAILABLE"
        reason = _clip_reason(ident.reason) or "self-identity is unavailable"
    document = envelope(
        "fleetwatch.info",
        value=_redactor(cfg)(value),
        state=state,
        code=code,
        reason=reason,
        source="process",
        read_at=read_at,
    )
    # Defensive: the payload is fixed-size, but a pathological extra redaction pattern must
    # not push the document over budget. Trim only the free-text reason; never a fact.
    while len(json.dumps(document, ensure_ascii=False)) > _FLEET_INFO_BUDGET_BYTES:
        if not document["value"]["build_reason"]:
            break
        document["value"]["build_reason"] = document["value"]["build_reason"][:-40]
    return document


def _value_of(section: Any, key: str, default: Any) -> Any:
    if isinstance(section, dict):
        value = section.get("value", section)
        if isinstance(value, dict):
            return value.get(key, default)
    return default


def _section_envelope(section: Any, key: str) -> dict[str, Any] | None:
    """Envelope dict of a published ``{key: envelope}`` section, or ``None``.

    The snapshot keeps the section wrapper (``{"profiles": envelope}``); an already-unwrapped
    envelope — or a bare ``value`` dict, whose ``key`` is the row list — is accepted too, so
    the adapter never depends on one wrapper depth. Non-dicts read as ``None``.
    """
    if not isinstance(section, dict):
        return None
    candidate = section.get(key)
    return candidate if isinstance(candidate, dict) else section


def _section_state(section: Any, key: str) -> str:
    """Envelope state of a published ``{key: envelope}`` section (``unknown`` when absent)."""
    env = _section_envelope(section, key)
    if env is None:
        return "unknown"
    state = env.get("state")
    return state if isinstance(state, str) else "unknown"


def _profile_names(section: Any) -> list[str]:
    """Sorted profile names from the profiles section, or ``[]`` when unreadable/absent.

    ``core.profiles.collect_profiles`` publishes ``{"profiles": envelope}`` whose rows are
    ``envelope.value.profiles`` (dicts with ``name``); there is no ``items`` key. ``[]`` is
    the only honest list for a missing/unreadable section — :func:`_section_state` carries
    the distinction and no name is ever invented.
    """
    rows = _value_of(_section_envelope(section, "profiles"), "profiles", [])
    if not isinstance(rows, list):
        return []
    names: list[str] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = row.get("name")
        if isinstance(name, str) and name:
            names.append(name)
    return sorted(names)


def _worst(states: Sequence[str]) -> str:
    for bad in _BAD_ORDER:
        if bad in states:
            return bad
    return "ok" if states else "empty"


def _scope_home(cfg: Config, node: str | None) -> tuple[Config | None, str | None]:
    """Resolve the node filter to a single-home config, or explain why we cannot.

    Matching keeps the legacy order: configured node name, then home basename. FM-39
    adds a durable ``node_key`` (install id) *prefix* match; provisional identities are
    excluded, an empty or whitespace-only filter matches nothing (legacy unknown-node
    behavior preserved), and a prefix that resolves to more than one home fails closed
    rather than picking one (coded ``unknown``, like every other unresolvable ``node``
    filter).
    """
    homes = list(cfg.homes)
    if node is not None:
        wanted = node.strip()
        for configured in cfg.nodes:
            if configured.name != wanted:
                continue
            if not configured.enabled:
                return None, f"node {wanted!r} is disabled in config"
            if len(homes) == 1:
                return cfg, None
            return None, f"node {wanted!r} names a remote node; only local homes are readable"
        if wanted in {path.expanduser().name for path in homes}:
            return cfg, None
        matches = _homes_matching_node_key(homes, wanted) if wanted else []
        if len(matches) == 1:
            return replace(cfg, homes=(matches[0],)), None
        if len(matches) > 1:
            return None, f"node {wanted!r} names more than one node_key; refusing to guess"
        return None, f"unknown node {wanted!r}; local homes are {sorted(p.name for p in homes)}"
    return cfg, None


def _homes_matching_node_key(homes: Sequence[Path], wanted: str) -> list[Path]:
    """Local homes whose durable install id starts with ``wanted`` (FM-39 §4)."""
    matches: list[Path] = []
    seen: set[Path] = set()
    for home in homes:
        root = Path(home).expanduser()
        install_id = read_install_id(root)
        if install_id is None or not install_id.startswith(wanted):
            continue
        resolved = root.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        matches.append(root)
    return matches


def _identity_block(identity: object) -> dict[str, Any]:
    """The shared FM-39 identity block, with every additive field explicitly present.

    §3 mandates ``node_key: null`` when the install id is absent (and the provisional id
    never joins), so keys are emitted rather than omitted. ``node_id`` and friends are the
    legacy components, copied byte-for-byte; this helper only adds fields.
    """
    source = identity if isinstance(identity, dict) else {}
    return {
        "install_id": source.get("install_id"),
        "hostname": source.get("hostname"),
        "version": source.get("version"),
        "node_id": source.get("node_id"),
        "durable": bool(source.get("durable")),
        "reason": source.get("reason"),
        "node_key": source.get("node_key"),
        "node_key_scope": source.get("node_key_scope"),
        "home_rel": source.get("home_rel"),
        "version_segment": source.get("version_segment"),
        "provisional": bool(source.get("provisional")),
        "ambiguous": bool(source.get("ambiguous")),
    }


def _refused(signal: str, reason: str) -> dict[str, Any]:
    """``insufficient_evidence`` for a request the server cannot honour at all."""
    return envelope(
        signal,
        value={"items": [], "reason": reason},
        state="unknown",
        code="E_SCHEMA_MISMATCH",
        reason=reason,
        source="",
    )


#: Signal names for Hub-routed calls; identical to the local tool signal names so a
#: consumer does not branch on Hub vs local.  M5c keeps the 18-tool inventory; routing is
#: selected by the additive optional ``node_key`` parameter.
_HUB_TOOL_SIGNALS: Final[dict[str, str]] = {
    "fleet_task_detail": KANBAN_SIGNAL_TASK_DETAIL,
    "fleet_task_comments": KANBAN_SIGNAL_TASK_COMMENTS,
    "fleet_task_events": KANBAN_SIGNAL_TASK_EVENTS,
    "fleet_sessions": "sessions.list",
    "fleet_session_messages": "sessions.messages",
    "fleet_session_search": "sessions.search",
    "fleet_session_relations": "sessions.relations",
    "fleet_boards": "kanban.boards",
    "fleet_tasks": "kanban.tasks",
    "fleet_agents": "agents.list",
    "fleet_workers": "kanban.workers",
    "fleet_task_summary": "kanban.task.summary",
    "fleet_agent_summary": "agents.summary",
    "fleet_session_detail": "sessions.detail",
}


def _hub_query_document(
    cfg: Config,
    provider: Any,
    tool: str,
    node_key: str,
    args: Mapping[str, Any],
) -> dict[str, Any]:
    """Route one read through an injected Hub query provider (federation optional).

    Default-off: with no provider configured a call carrying ``node_key`` is refused with
    a coded envelope and never falls back to a local read.  The provider is duck-typed so
    this module never imports ``federation`` (and therefore never ``cryptography``).
    """
    signal = _HUB_TOOL_SIGNALS.get(tool, "hub.query")
    if provider is None:
        return {
            "schema_version": SCHEMA_VERSION,
            "signal": signal,
            "value": None,
            "state": "unknown",
            "code": "E_FEDERATION_DISABLED",
            "reason": "federation hub query is disabled (default off)",
            "source": f"hub/{node_key}",
            "read_at": _now(),
            "node_key": node_key,
            "via": "hub",
        }
    try:
        result = provider.query(tool, node_key, dict(args))
    except Exception:
        result = None
    if not isinstance(result, dict):
        return {
            "schema_version": SCHEMA_VERSION,
            "signal": signal,
            "value": None,
            "state": "unknown",
            "code": "E_INTERNAL",
            "reason": "hub query failed",
            "source": f"hub/{node_key}",
            "read_at": _now(),
            "node_key": node_key,
            "via": "hub",
        }
    redacted = _redactor(cfg)(result)
    return redacted if isinstance(redacted, dict) else result


# --- session tools ------------------------------------------------------------------


def _sessions_api(cfg: Config, node: str | None = None) -> tuple[SessionsApi | None, str | None]:
    """The session surface reads exactly one home; anything else is refused explicitly.

    ``node`` (DESIGN §6.3) narrows to that node's home. Session reads need a local home, so
    a remote or unknown node name is a coded refusal rather than an empty page.
    """
    scoped, reason = _scope_home(cfg, node)
    if scoped is None:
        return None, reason
    homes = list(scoped.homes)
    if len(homes) != 1:
        return None, (
            "session tools read exactly one HERMES_HOME; this server is configured with "
            f"{len(homes)}. Use a single-home config."
        )
    return SessionsApi(homes[0].expanduser(), cfg.sessions, redaction=cfg.redaction), None


def sessions_list_document(
    cfg: Config,
    profile: str,
    *,
    node: str | None = None,
    limit: int | None = None,
    cursor: str | None = None,
    order: str = "desc",
    since: str | None = None,
    until: str | None = None,
    include_archived: bool = False,
    node_key: str | None = None,
    hub_query: Any = None,
) -> dict[str, Any]:
    if node_key:
        return _hub_query_document(
            cfg,
            hub_query,
            "fleet_sessions",
            node_key,
            {
                "profile": profile,
                "limit": limit,
                "cursor": cursor,
                "order": order,
                "since": since,
                "until": until,
                "include_archived": include_archived,
            },
        )
    api, reason = _sessions_api(cfg, node)
    if api is None:
        return _refused("fleet.sessions", reason or "no home")
    # C4 runs at the tool boundary for *every* session-shaped payload — the builders hand
    # back ``api.*()`` envelopes unredacted otherwise, so a denied ``profiles/<name>/``
    # path inside an allowed profile's title/message would leak verbatim.
    return _redactor(cfg)(
        api.list(
            profile,
            limit=limit,
            cursor=cursor,
            order=order,
            since=since,
            until=until,
            include_archived=include_archived,
        )
    )


def session_messages_document(
    cfg: Config,
    profile: str,
    session: str,
    *,
    limit: int | None = None,
    cursor: str | None = None,
    order: str = "asc",
    role: str | None = None,
    since: str | None = None,
    until: str | None = None,
    tools: str | None = None,
    max_chars: int | None = None,
    include_inactive: bool = False,
    message: int | None = None,
    content_offset: int | None = None,
    content_limit: int | None = None,
    content_token: str | None = None,
    node_key: str | None = None,
    hub_query: Any = None,
) -> dict[str, Any]:
    if node_key:
        return _hub_query_document(
            cfg,
            hub_query,
            "fleet_session_messages",
            node_key,
            {
                "profile": profile,
                "session": session,
                "limit": limit,
                "cursor": cursor,
                "order": order,
                "role": role,
                "since": since,
                "until": until,
                "tools": tools,
                "max_chars": max_chars,
                "include_inactive": include_inactive,
                "message": message,
                "content_offset": content_offset,
                "content_limit": content_limit,
                "content_token": content_token,
            },
        )
    api, reason = _sessions_api(cfg)
    if api is None:
        return _refused("fleet.session.messages", reason or "no home")
    return _redactor(cfg)(
        api.messages(
            profile,
            session,
            limit=limit,
            cursor=cursor,
            order=order,
            role=role,
            since=since,
            until=until,
            tools=tools,
            max_chars=max_chars,
            include_inactive=include_inactive,
            message=message,
            content_offset=content_offset,
            content_limit=content_limit,
            content_token=content_token,
        )
    )


def session_search_document(
    cfg: Config,
    profile: str,
    query: str,
    *,
    limit: int | None = None,
    cursor: str | None = None,
    order: str = "desc",
    session: str | None = None,
    role: str | None = None,
    since: str | None = None,
    until: str | None = None,
    node: str | None = None,
    tools: str | None = None,
    max_chars: int | None = None,
    include_inactive: bool = False,
    node_key: str | None = None,
    hub_query: Any = None,
) -> dict[str, Any]:
    if node_key:
        return _hub_query_document(
            cfg,
            hub_query,
            "fleet_session_search",
            node_key,
            {
                "profile": profile,
                "query": query,
                "limit": limit,
                "cursor": cursor,
                "order": order,
                "session": session,
                "role": role,
                "since": since,
                "until": until,
                "tools": tools,
                "max_chars": max_chars,
                "include_inactive": include_inactive,
            },
        )
    api, reason = _sessions_api(cfg, node)
    if api is None:
        return _refused("fleet.session.search", reason or "no home")
    return _redactor(cfg)(
        api.search(
            profile,
            query,
            limit=limit,
            cursor=cursor,
            order=order,
            session=session,
            role=role,
            since=since,
            until=until,
            tools=tools,
            max_chars=max_chars,
            include_inactive=include_inactive,
        )
    )


def session_relations_document(
    cfg: Config,
    profile: str,
    session: str,
    *,
    node_key: str | None = None,
    hub_query: Any = None,
) -> dict[str, Any]:
    if node_key:
        return _hub_query_document(
            cfg,
            hub_query,
            "fleet_session_detail",
            node_key,
            {"profile": profile, "session_id": session},
        )
    api, reason = _sessions_api(cfg)
    if api is None:
        return _refused("fleet.session.relations", reason or "no home")
    return _redactor(cfg)(api.relations(profile, session))


# --- usage / agent inventory ---------------------------------------------------------


def _usage_api(cfg: Config, node: str | None = None) -> tuple[UsageApi | None, str | None]:
    """Usage reads aggregate over profile DBs of exactly one local home.

    The profile *scope* is resolved inside the core collector from
    ``sessions.allow_profiles`` (default-deny); this helper only refuses a node that does not
    name the one local home the server watches.
    """
    scoped, reason = _scope_home(cfg, node)
    if scoped is None:
        return None, reason
    homes = list(scoped.homes)
    if len(homes) != 1:
        return None, (
            "usage tools read exactly one HERMES_HOME; this server is configured with "
            f"{len(homes)}. Use a single-home config."
        )
    return (
        UsageApi(
            homes[0].expanduser(),
            cfg.sessions,
            redaction=cfg.redaction,
        ),
        None,
    )


def _providers_api(cfg: Config, node: str | None = None) -> tuple[ProvidersApi | None, str | None]:
    """Configured-provider reads never leave the one local home the server watches."""
    api, reason = _usage_api(cfg, node)
    if api is None:
        return None, reason
    return (
        ProvidersApi(
            api.home,
            api.cfg,
            redaction=api.redaction,
            tmp_root=api.tmp_root,
        ),
        None,
    )


def providers_document(
    cfg: Config,
    *,
    node: str | None = None,
    profile: str | None = None,
    profiles: Sequence[str] | None = None,
    include_routes: bool = True,
    provider: str | None = None,
    limit: int | None = None,
    cursor: str | None = None,
) -> dict[str, Any]:
    """Configured provider and role-route inventory read from local config only.

    Endpoints are reduced to ``host[:port]``; credential and auth facts are always null with
    ``NA_AUTH_NOT_OBSERVABLE`` / ``NA_CRED_NOT_OBSERVABLE``; an unobserved provider carries
    ``observed: null`` plus ``NA_USAGE_NOT_COLLECTED`` rather than zeroed counters.
    """
    api, reason = _providers_api(cfg, node)
    if api is None:
        return _refused("fleet.providers", reason or "no home")
    return api.providers(
        profile=profile,
        profiles=profiles,
        include_routes=include_routes,
        provider=provider,
        limit=limit,
        cursor=cursor,
    )


def provider_limits_document(
    cfg: Config,
    *,
    node: str | None = None,
    profile: str | None = None,
    profiles: Sequence[str] | None = None,
    provider: str | None = None,
    limit: int | None = None,
    cursor: str | None = None,
) -> dict[str, Any]:
    """Declared-unavailable limits: every field null with a closed ``NA_*`` reason.

    Hermes persists no quota source, so the envelope is ``unknown`` with
    ``E_LIMITS_NOT_OBSERVABLE``. This tool never calls an external quota API and never derives
    a limit from a config entry.
    """
    api, reason = _providers_api(cfg, node)
    if api is None:
        return _refused("fleet.provider_limits", reason or "no home")
    return api.limits(
        profile=profile,
        profiles=profiles,
        provider=provider,
        limit=limit,
        cursor=cursor,
    )


def usage_document(
    cfg: Config,
    *,
    node: str | None = None,
    profile: str | None = None,
    profiles: Sequence[str] | None = None,
    period: str | None = None,
    since: str | None = None,
    until: str | None = None,
    group_by: str | None = None,
    host: str | None = None,
    provider: str | None = None,
    model: str | None = None,
    billing_mode: str | None = None,
    task_scope: str | None = None,
    include_sessions: bool = False,
    order: str = "asc",
    limit: int | None = None,
    cursor: str | None = None,
) -> dict[str, Any]:
    """Fleet-wide ``session_model_usage`` aggregation over permitted profiles.

    Measured counters and estimated/actual cost stay in distinct fields; an unmeasured field
    is null with an ``NA_*`` reason in the row's ``why`` map, never 0. The response always
    discloses its aggregation window, coverage ratio and skipped (unreadable) profiles.
    """
    api, reason = _usage_api(cfg, node)
    if api is None:
        return _refused("fleet.usage", reason or "no home")
    return api.usage(
        profile=profile,
        profiles=profiles,
        period=period,
        since=since,
        until=until,
        group_by=group_by,
        host=host,
        provider=provider,
        model=model,
        billing_mode=billing_mode,
        task_scope=task_scope,
        include_sessions=include_sessions,
        order=order,
        limit=limit,
        cursor=cursor,
    )


def agents_document(
    cfg: Config,
    *,
    node: str | None = None,
    profile: str | None = None,
    profiles: Sequence[str] | None = None,
    since: str | None = None,
    until: str | None = None,
    state: Sequence[str] | None = None,
    provider: str | None = None,
    model: str | None = None,
    source: str | None = None,
    include_usage: bool = True,
    include_delegation_rows: bool = False,
    order: str = "desc",
    limit: int | None = None,
    cursor: str | None = None,
    node_key: str | None = None,
    hub_query: Any = None,
) -> dict[str, Any]:
    """Historical agent inventory from the permitted ``sessions`` tables.

    This is a durable-columns read, not a liveness probe: ``live_state`` is always null with
    ``NA_NOT_EVALUATED``, and a session whose end was never recorded reads ``lifecycle:
    unknown`` rather than being guessed open or ended.
    """
    if node_key:
        return _hub_query_document(
            cfg,
            hub_query,
            "fleet_agents",
            node_key,
            {
                "profile": profile,
                "since": since,
                "until": until,
                "state": list(state) if state is not None else None,
                "provider": provider,
                "model": model,
                "source": source,
                "include_usage": include_usage,
                "order": order,
                "limit": limit,
                "cursor": cursor,
            },
        )
    api, reason = _usage_api(cfg, node)
    if api is None:
        return _refused("fleet.agents", reason or "no home")
    return api.agents(
        profile=profile,
        profiles=profiles,
        since=since,
        until=until,
        state=list(state) if state is not None else None,
        provider=provider,
        model=model,
        source=source,
        include_usage=include_usage,
        include_delegation_rows=include_delegation_rows,
        order=order,
        limit=limit,
        cursor=cursor,
    )


# --- kanban tools (FM-32a.4.1) -------------------------------------------------------
#
# ``fleet_boards`` and ``fleet_tasks`` are the first two tools of the dedicated kanban
# read API (DESIGN §6.7). Both are thin envelopes over :mod:`core.kanban_ro`: the copy-tier
# snapshot, the allowlist resolution and the redaction already live there, and this layer
# only decides what a *client* sees — including the two things the core must not decide:
# how a non-allowlisted board is refused, and how a page is bounded in bytes.


def kanban_boards_document(
    cfg: Config,
    *,
    tmp_root: str | Path | None = None,
    read_at: int | None = None,
    node_key: str | None = None,
    hub_query: Any = None,
) -> dict[str, Any]:
    """``fleet_boards``: one row per board named in ``boards.include``.

    The list is the allowlist. A board that cannot be read keeps its row with
    ``state="unreachable"`` and a code; the envelope then carries the worst state and the
    matching code. An unreachable fleet therefore never serializes as ``boards: []`` —
    absence is only ever proven by a successful read (missing ≠ empty).

    A row whose read did not succeed carries ``task_count``/``counts_by_status``/
    ``last_activity_at`` as ``null``, never as ``0``/``{}``: an unread board's inventory is
    unknown, and a zero would be indistinguishable from a board that was read and is
    genuinely empty. Counts exist exactly when the snapshot produced a value.

    A board slug that resolves under more than one included home is listed **once**, under
    the first home in ``cfg.homes`` order that holds it, with ``duplicate_homes: true``.
    ``fleet_tasks`` refuses the same case with ``E_KANBAN_SCOPE_AMBIGUOUS`` instead of
    guessing; the inventory must not hide a board just because its scope is ambiguous, so
    the two policies are complementary rather than contradictory.
    """
    if node_key:
        return _hub_query_document(cfg, hub_query, "fleet_boards", node_key, {})
    if not cfg.kanban.enabled:
        return envelope(
            KANBAN_SIGNAL_BOARDS,
            value={"boards": [], "count": 0, "allowlist": []},
            state="unknown",
            code="E_KANBAN_DISABLED",
            reason="kanban tools are disabled (kanban.enabled=false); no board was read",
            source="",
        )

    refs = discover_boards(cfg)
    stamp = _now(read_at)
    # Duplicate homes (F6): one slug can resolve under several included homes. Keep the
    # first resolved home — the first entry of ``cfg.homes`` that holds the board — flag
    # the row, and never emit the same board twice.
    homes_per_slug: dict[str, int] = {}
    for ref in refs:
        homes_per_slug[ref.slug] = homes_per_slug.get(ref.slug, 0) + 1
    rows: list[dict[str, Any]] = []
    seen_slugs: set[str] = set()
    for ref in refs:
        if ref.slug in seen_slugs:
            continue
        seen_slugs.add(ref.slug)
        snapshot = read_board_snapshot(ref, cfg, tmp_root=tmp_root, read_at=stamp, prefer="copy")
        value = snapshot.get("value")
        # A row's counts exist exactly when the snapshot produced a value. An unreadable
        # board (E_NOT_FOUND/E_UNAVAILABLE/E_SCHEMA_MISMATCH…) has no counts at all, so
        # they stay ``null``: "not read" must never serialize as a genuine zero.
        payload = value if isinstance(value, dict) else None
        counts_by_status = payload.get("counts_by_status") if payload is not None else None
        task_count = (payload.get("counts") or {}).get("tasks") if payload is not None else None
        last_activity_at = payload.get("last_activity_at") if payload is not None else None
        tier = payload.get("tier") if payload is not None else None
        identity = node_id(ref.home).get("value") or {}
        row_code = snapshot.get("code")
        row_reason = snapshot.get("reason") or None
        if snapshot.get("state") == "unreachable" and ref.db_present:
            # The database is there but the reader could not open or prove it: that is
            # "unavailable", not "not found" — the two must not collapse into one answer.
            row_code = "E_UNAVAILABLE"
        rows.append(
            {
                "host": _identity_block(identity),
                "home": ref.home,
                "profile": Path(ref.home).name,
                "board": ref.slug,
                "workspace": str(ref.path),
                "db_present": ref.db_present,
                "state": snapshot.get("state"),
                "code": row_code,
                "reason": row_reason,
                "counts_by_status": counts_by_status,
                "task_count": task_count,
                "last_activity_at": last_activity_at,
                "duplicate_homes": homes_per_slug.get(ref.slug, 1) > 1,
                "tier": tier,
            }
        )

    # FM-39 §3: mark every row of a colliding node_key group before the byte budget can
    # hide one of the partners.
    mark_collisions([row["host"] for row in rows])
    kept, dropped = _budget_rows(rows, _KANBAN_BOARDS_BUDGET_BYTES)
    states = [str(row.get("state")) for row in kept]
    state = _worst_state(states)
    code = None
    reason = ""
    if state in _BAD_ORDER:
        worst = next(row for row in kept if row.get("state") == state)
        code = worst.get("code")
        reason = str(worst.get("reason") or "")
    elif state == "empty" and refs:
        # A non-empty allowlist whose boards were all read and are all empty: the
        # reads happened, so the envelope reports that fact and each row keeps its
        # own ``state="empty"``. Only a genuinely empty allowlist is "no board read".
        state = "ok"
    elif state == "empty":
        reason = (
            "boards.include names no board, so no board was read "
            "(an empty allowlist is a successful read, not a failure)"
        )
    if dropped:
        if state not in _BAD_ORDER:
            code = "E_KANBAN_LIMIT_TRUNCATED"
            reason = f"{dropped} board row(s) dropped by the response byte budget"

    value = {
        "boards": kept,
        "count": len(kept),
        "allowlist": list(dict.fromkeys(ref.slug for ref in refs)),
        "truncated": dropped > 0,
        "dropped": dropped,
    }
    return envelope(
        KANBAN_SIGNAL_BOARDS,
        value=_board_value(cfg, value),
        state=state,
        code=code,
        reason=reason,
        source=",".join(str(home) for home in cfg.homes),
        read_at=stamp,
    )


def kanban_tasks_document(
    cfg: Config,
    board: str,
    *,
    status: str | None = None,
    assignee: str | None = None,
    limit: int | None = None,
    offset: int = 0,
    tmp_root: str | Path | None = None,
    read_at: int | None = None,
    node_key: str | None = None,
    cursor: str | None = None,
    order: str | None = None,
    hub_query: Any = None,
) -> dict[str, Any]:
    """``fleet_tasks``: one offset-addressed page of task rows for one allowed board.

    Scope is decided *before* any SQL runs. A board outside ``boards.include`` is refused
    with the same ``E_FORBIDDEN`` text whether or not a directory of that name exists, so
    the tool cannot be used to probe the filesystem; an allowed board whose database is
    absent is ``E_NOT_FOUND``. Rows carry redacted, capped titles and are bounded by
    :data:`TASK_PAGE_BUDGET_BYTES`; a budget stop is reported as ``truncated``/``dropped``
    plus ``E_KANBAN_LIMIT_TRUNCATED``, never as an error.
    """
    if node_key:
        return _hub_query_document(
            cfg,
            hub_query,
            "fleet_tasks",
            node_key,
            {
                "board": board,
                "status": status,
                "assignee": assignee,
                "limit": limit,
                "cursor": cursor,
                "order": order,
            },
        )
    slug = board.strip()
    if not cfg.kanban.enabled:
        return envelope(
            KANBAN_SIGNAL_TASKS,
            value={"board": None, "tasks": [], "count": 0},
            state="unknown",
            code="E_KANBAN_DISABLED",
            reason="kanban tools are disabled (kanban.enabled=false); no board was read",
            source="",
        )

    refs = [ref for ref in discover_boards(cfg) if ref.slug == slug]
    if not refs:
        return _kanban_forbidden(slug)
    if len(refs) > 1:
        return envelope(
            KANBAN_SIGNAL_TASKS,
            value={"board": None, "tasks": [], "count": 0},
            state="unknown",
            code="E_KANBAN_SCOPE_AMBIGUOUS",
            reason=(
                f"board {slug!r} is allowlisted under more than one home; "
                "the task read cannot choose one for the caller"
            ),
            source="",
        )
    ref = refs[0]
    if not ref.db_present:
        return envelope(
            KANBAN_SIGNAL_TASKS,
            value={"board": slug, "home": ref.home, "tasks": [], "count": 0},
            state="unreachable",
            code="E_NOT_FOUND",
            reason=f"board {slug!r} has no kanban.db under {ref.home}",
            source=str(ref.db_path),
        )

    requested = TASK_PAGE_LIMIT if limit is None else limit
    clamped = requested > MAX_LIMIT
    effective = min(requested, MAX_LIMIT)
    # QA-001: filtering by a profile outside ``sessions.allow_profiles`` must be
    # indistinguishable from filtering by a name that matches nothing.  ``list_task_page``
    # applies the filter as a never-match clause (no name reaches the SQL), so the caller
    # gets the ordinary empty page — same shape, same reason — and the only thing that
    # differs between two denied spellings is the caller's own literal echoed back.
    assignee_denied = bool(assignee) and ProfileGate.from_config(cfg).hides(
        assignee or "", cfg.homes
    )
    try:
        page = list_task_page(
            ref,
            status=status,
            assignee=assignee,
            assignee_denied=assignee_denied,
            limit=effective,
            offset=offset,
            cfg=cfg,
            tmp_root=tmp_root,
            read_at=read_at,
            prefer="copy",
        )
    except ValueError as exc:  # a caller-supplied argument the page cannot honour
        return envelope(
            KANBAN_SIGNAL_TASKS,
            value={"board": slug, "home": ref.home, "tasks": [], "count": 0},
            state="unknown",
            code="E_PARSE",
            reason=str(exc),
            source=str(ref.db_path),
        )
    except KanbanError as exc:
        code = "E_UNAVAILABLE" if exc.state == "unreachable" and ref.db_present else exc.code
        return envelope(
            KANBAN_SIGNAL_TASKS,
            value={"board": slug, "home": ref.home, "tasks": [], "count": 0},
            state=exc.state,
            code=code,
            reason=exc.reason,
            source=str(ref.db_path),
        )

    value: dict[str, Any] = {
        "board": slug,
        "home": ref.home,
        "path": str(ref.db_path),
        "filters": {"status": status, "assignee": assignee},
        "limit": page.limit,
        "limit_requested": requested,
        "limit_clamped": clamped,
        "offset": page.offset,
        "count": len(page.rows),
        "has_more": page.has_more,
        "next_offset": page.next_offset,
        "truncated": page.dropped > 0 or clamped,
        "dropped": page.dropped,
        "revision": page.revision,
        "tier": page.tier,
        "tasks": page.rows,
    }
    final_code: str | None
    if page.dropped:
        final_state, final_code = "ok", "E_KANBAN_LIMIT_TRUNCATED"
        final_reason = (
            f"{page.dropped} row(s) dropped by the {TASK_PAGE_BUDGET_BYTES}-byte "
            "response budget; continue at next_offset"
        )
    elif page.rows:
        final_state, final_code, final_reason = "ok", None, ""
    else:
        final_state, final_code = "empty", None
        final_reason = "the board was read successfully and no task matched this page or filter"
    return envelope(
        KANBAN_SIGNAL_TASKS,
        value=_board_value(cfg, value),
        state=final_state,
        code=final_code,
        reason=final_reason,
        source=str(ref.db_path),
        read_at=page.read_at,
    )


def kanban_task_detail_document(
    cfg: Config,
    board: str,
    task_id: str,
    *,
    tmp_root: str | Path | None = None,
    read_at: int | None = None,
    node_key: str | None = None,
    hub_query: Any = None,
) -> dict[str, Any]:
    """``fleet_task_detail``: one task's row, body *excerpt*, counts and links.

    The board gate is ``fleet_tasks``' gate, word for word: an out-of-policy slug is
    ``E_FORBIDDEN`` with the one policy sentence (it never confirms whether the board
    exists), a slug that resolves under two homes is ``E_KANBAN_SCOPE_AMBIGUOUS``, and an
    allowed board whose ``kanban.db`` is missing is ``E_NOT_FOUND``. A named task id that
    is not on a readable board is ``E_NOT_FOUND`` too, with a task-not-found reason: an
    explicit id answered with an empty success would claim the row was read when it was
    not.

    The body is an *excerpt*: redacted first, then clipped to
    :data:`TASK_DETAIL_BODY_CHARS`, with ``body_chars`` (post-redaction length) and
    ``body_truncated``. ``parents``/``children`` are capped at
    :data:`TASK_DETAIL_LINK_LIMIT` ids per direction (``parents_total``/``children_total``
    report the full counts, ``*_truncated``/``*_dropped`` what was withheld); if the capped
    document still exceeds the 65,536-byte guard the body excerpt is withheld first and
    then link ids are trimmed, so the delivered document never exceeds the guard. Comment
    bodies and event payloads are not read at all — only their counts (``None``, never
    ``0``, when the board has no such table).
    """
    if node_key:
        return _hub_query_document(
            cfg,
            hub_query,
            "fleet_task_summary",
            node_key,
            {"board": board, "task_id": task_id},
        )
    stamp = _now(read_at)
    empty_value: dict[str, Any] = {"board": None, "task_id": task_id, "task": None}
    if not cfg.kanban.enabled:
        return envelope(
            KANBAN_SIGNAL_TASK_DETAIL,
            value=empty_value,
            state="unknown",
            code="E_KANBAN_DISABLED",
            reason="kanban tools are disabled (kanban.enabled=false); no board was read",
            source="",
            read_at=stamp,
        )
    if not isinstance(task_id, str) or not task_id.strip():
        return envelope(
            KANBAN_SIGNAL_TASK_DETAIL,
            value=empty_value,
            state="unknown",
            code="E_PARSE",
            reason="task_id must be a non-empty string",
            source="",
            read_at=stamp,
        )

    slug = board.strip()
    refs = [ref for ref in discover_boards(cfg) if ref.slug == slug]
    if not refs:
        return _kanban_forbidden(
            slug, signal=KANBAN_SIGNAL_TASK_DETAIL, value=empty_value, read_at=stamp
        )
    if len(refs) > 1:
        return envelope(
            KANBAN_SIGNAL_TASK_DETAIL,
            value=empty_value,
            state="unknown",
            code="E_KANBAN_SCOPE_AMBIGUOUS",
            reason=(
                f"board {slug!r} is allowlisted under more than one home; "
                "the task read cannot choose one for the caller"
            ),
            source="",
            read_at=stamp,
        )
    ref = refs[0]
    if not ref.db_present:
        return envelope(
            KANBAN_SIGNAL_TASK_DETAIL,
            value={**empty_value, "board": slug, "home": ref.home},
            state="unreachable",
            code="E_NOT_FOUND",
            reason=f"board {slug!r} has no kanban.db under {ref.home}",
            source=str(ref.db_path),
            read_at=stamp,
        )

    try:
        detail = read_task_detail(
            ref, task_id, cfg=cfg, tmp_root=tmp_root, read_at=stamp, prefer="copy"
        )
    except ValueError as exc:
        return envelope(
            KANBAN_SIGNAL_TASK_DETAIL,
            value={**empty_value, "board": slug, "home": ref.home},
            state="unknown",
            code="E_PARSE",
            reason=str(exc),
            source=str(ref.db_path),
            read_at=stamp,
        )
    except KanbanError as exc:
        code = "E_UNAVAILABLE" if exc.state == "unreachable" and ref.db_present else exc.code
        return envelope(
            KANBAN_SIGNAL_TASK_DETAIL,
            value={**empty_value, "board": slug, "home": ref.home},
            state=exc.state,
            code=code,
            reason=exc.reason,
            source=str(ref.db_path),
            read_at=stamp,
        )

    if detail is None:
        return envelope(
            KANBAN_SIGNAL_TASK_DETAIL,
            value={**empty_value, "board": slug, "home": ref.home},
            state="unreachable",
            code="E_NOT_FOUND",
            reason=f"task {task_id!r} does not exist on board {slug!r}",
            source=str(ref.db_path),
            read_at=stamp,
        )

    row = dict(detail.row)
    parents = list(detail.parents)
    children = list(detail.children)
    value: dict[str, Any] = {
        "board": slug,
        "home": ref.home,
        "path": str(ref.db_path),
        "task_id": task_id,
        "task": row,
        "parents": parents,
        "children": children,
        "links_available": detail.links_available,
        "links_limit": TASK_DETAIL_LINK_LIMIT,
        "comment_count": detail.comment_count,
        "event_count": detail.event_count,
        "body_budget_chars": TASK_DETAIL_BODY_CHARS,
        "revision": detail.revision,
        "tier": detail.tier,
    }

    body_omitted = False

    def _withholding_reason() -> str:
        parts: list[str] = []
        if body_omitted:
            parts.append(
                f"the task row exceeds the {_KANBAN_DETAIL_BUDGET_BYTES}-byte response budget; "
                "the body excerpt was withheld"
            )
        if value["links_truncated"]:
            parts.append(
                f"parents/children are bounded to {TASK_DETAIL_LINK_LIMIT} ids per direction and "
                f"the {_KANBAN_DETAIL_BUDGET_BYTES}-byte document budget; "
                f"{value['parents_dropped']} parent(s) and {value['children_dropped']} child(s) "
                "withheld (parents_total/children_total carry the full counts)"
            )
        return "; ".join(parts)

    def _document(reason: str, code: str | None) -> dict[str, Any]:
        return envelope(
            KANBAN_SIGNAL_TASK_DETAIL,
            value=_board_value(cfg, value),
            state="ok",
            code=code,
            reason=reason,
            source=str(ref.db_path),
            read_at=stamp,
        )

    def _size() -> int:
        """Bytes of the response the caller would receive with the value as it stands now.

        Measured over the whole envelope (``reason`` and ``source`` are part of the document
        the docs bound, not free bytes) and at the truncation code, the longest one; the
        reason is recomputed from the current flags so the measurement never understates it.
        """
        return len(
            json.dumps(
                _document(_withholding_reason(), "E_KANBAN_LIMIT_TRUNCATED"),
                separators=(",", ":"),
                default=str,
            ).encode("utf-8")
        )

    def _withhold_body() -> bool:
        """Drop the excerpt rather than re-clip it; the id, status and counts stay answerable."""
        nonlocal body_omitted
        if row.get("body") is None:
            return False  # no excerpt to withhold: the guard falls through to the link list
        row["body"] = None
        row["body_omitted"] = True
        row["body_truncated"] = True
        value["body_omitted"] = True
        body_omitted = True
        return True

    def _link_flags() -> None:
        """Restate each direction's cap flags after the list or the byte guard changed it.

        ``*_total`` is the exact distinct count ``read_task_detail`` saw, so ``*_dropped``
        stays truthful whether the cap or the document budget withheld the ids.
        """
        withheld = {
            "parents": detail.parents_total - len(parents),
            "children": detail.children_total - len(children),
        }
        value["parents_total"] = detail.parents_total
        value["children_total"] = detail.children_total
        for name, count in withheld.items():
            value[f"{name}_dropped"] = count
            value[f"{name}_truncated"] = count > 0
        value["links_truncated"] = any(count > 0 for count in withheld.values())

    _link_flags()
    if _size() > _KANBAN_DETAIL_BUDGET_BYTES:
        _withhold_body()
    # The per-direction cap is a count, not a byte bound: 500 ids of pathological length can
    # still overshoot. Trim tail-first (longer side first) until the document fits, so the
    # budget is true by construction and not by luck of the ids the board happens to hold.
    while parents or children:
        if _size() <= _KANBAN_DETAIL_BUDGET_BYTES:
            break
        (parents if len(parents) >= len(children) else children).pop()
        _link_flags()
    final_reason = _withholding_reason()
    final_code = "E_KANBAN_LIMIT_TRUNCATED" if final_reason else None
    return _document(final_reason, final_code)


def _kanban_child_board_gate(
    cfg: Config,
    board: str,
    *,
    signal: str,
    value: dict[str, Any],
    read_at: int,
) -> tuple[Any, dict[str, Any]] | dict[str, Any]:
    """Shared allowlist gate for the part-3 tools: return ``(ref, scoped_value)`` or an envelope.

    Wording is ``fleet_task_detail``'s, word for word: an out-of-policy slug is
    ``E_FORBIDDEN`` (never confirming existence), a slug under two homes is
    ``E_KANBAN_SCOPE_AMBIGUOUS``, and an allowlisted board with no ``kanban.db`` is
    ``E_NOT_FOUND``.
    """
    slug = board.strip()
    refs = [ref for ref in discover_boards(cfg) if ref.slug == slug]
    if not refs:
        return _kanban_forbidden(slug, signal=signal, value=value, read_at=read_at)
    if len(refs) > 1:
        return envelope(
            signal,
            value=value,
            state="unknown",
            code="E_KANBAN_SCOPE_AMBIGUOUS",
            reason=(
                f"board {slug!r} is allowlisted under more than one home; "
                "the task read cannot choose one for the caller"
            ),
            source="",
            read_at=read_at,
        )
    ref = refs[0]
    scoped = {**value, "board": slug, "home": ref.home}
    if not ref.db_present:
        return envelope(
            signal,
            value=scoped,
            state="unreachable",
            code="E_NOT_FOUND",
            reason=f"board {slug!r} has no kanban.db under {ref.home}",
            source=str(ref.db_path),
            read_at=read_at,
        )
    return ref, scoped


def _kanban_child_parse_error(
    signal: str,
    value: dict[str, Any],
    reason: str,
    *,
    source: str,
    read_at: int,
) -> dict[str, Any]:
    return envelope(
        signal,
        value=value,
        state="unknown",
        code="E_PARSE",
        reason=reason,
        source=source,
        read_at=read_at,
    )


def _kanban_child_read_error(
    signal: str,
    *,
    exc: Exception,
    value: dict[str, Any],
    ref: Any,
    read_at: int,
) -> dict[str, Any]:
    """Map a core read failure exactly as ``fleet_task_detail`` does."""
    if isinstance(exc, ValueError):
        return _kanban_child_parse_error(
            signal, value, str(exc), source=str(ref.db_path), read_at=read_at
        )
    assert isinstance(exc, KanbanError)  # noqa: S101 - the caller only passes read errors
    code = "E_UNAVAILABLE" if exc.state == "unreachable" and ref.db_present else exc.code
    return envelope(
        signal,
        value=value,
        state=exc.state,
        code=code,
        reason=exc.reason,
        source=str(ref.db_path),
        read_at=read_at,
    )


def _kanban_since_or_error(
    signal: str,
    since: int | None,
    *,
    value: dict[str, Any],
    source: str,
    read_at: int,
) -> dict[str, Any] | None:
    if since is None:
        return None
    if isinstance(since, bool) or not isinstance(since, int):
        return _kanban_child_parse_error(
            signal,
            value,
            "since must be an integer unix timestamp (seconds)",
            source=source,
            read_at=read_at,
        )
    if since < 0:
        return _kanban_child_parse_error(
            signal,
            value,
            "since must be a non-negative unix timestamp (seconds)",
            source=source,
            read_at=read_at,
        )
    return None


def kanban_task_comments_document(
    cfg: Config,
    board: str,
    task_id: str,
    since: int | None = None,
    limit: int | None = None,
    include_body: bool = False,
    offset: int = 0,
    *,
    tmp_root: str | Path | None = None,
    read_at: int | None = None,
    node_key: str | None = None,
    cursor: str | None = None,
    hub_query: Any = None,
) -> dict[str, Any]:
    """``fleet_task_comments``: one task's comments, newest first, bodies opt-in.

    Privacy default: ``include_body`` is ``False``, so no comment text is emitted at all —
    only ``id``/``author``/``created_at``/``chars``/``has_body``. Opted-in bodies are
    redacted, capped at :data:`TASK_COMMENT_BODY_CHARS` per row, and the whole document is
    held under the 65,536-byte guard by withholding bodies first and then the oldest rows
    (``bodies_withheld``/``dropped``/``total`` say what was withheld).

    ``offset`` is the same plain-integer cursor ``fleet_tasks`` publishes: ``has_more`` and
    ``next_offset`` continue the history past the ``limit`` cap *and* past rows the byte
    guard could not fit, so 1,200 comments are reachable page by page. The terminal page
    carries ``next_offset: null``, ``has_more: false`` and no truncation code. A row that
    *alone* exceeds the guard can never be delivered at any offset: it is skipped and
    reported (``oversized_skipped`` count, ``skipped`` ids) so every walk advances and ends.

    A task id that is not on a readable board is ``E_NOT_FOUND``; a readable board whose
    task genuinely has no comments is ``state="empty"`` with a reason naming the task.
    """
    if node_key:
        return _hub_query_document(
            cfg,
            hub_query,
            "fleet_task_comments",
            node_key,
            {
                "board": board,
                "task_id": task_id,
                "since": since,
                "limit": limit,
                "include_body": include_body,
                "offset": offset,
                "cursor": cursor,
            },
        )
    stamp = _now(read_at)
    empty_value: dict[str, Any] = {
        "board": None,
        "task_id": task_id,
        "comments": [],
        "count": 0,
        "offset": 0,
        "has_more": False,
        "next_offset": None,
    }
    if not cfg.kanban.enabled:
        return envelope(
            KANBAN_SIGNAL_TASK_COMMENTS,
            value=empty_value,
            state="unknown",
            code="E_KANBAN_DISABLED",
            reason="kanban tools are disabled (kanban.enabled=false); no board was read",
            source="",
            read_at=stamp,
        )
    if not isinstance(task_id, str) or not task_id.strip():
        return _kanban_child_parse_error(
            KANBAN_SIGNAL_TASK_COMMENTS,
            empty_value,
            "task_id must be a non-empty string",
            source="",
            read_at=stamp,
        )

    gated = _kanban_child_board_gate(
        cfg, board, signal=KANBAN_SIGNAL_TASK_COMMENTS, value=empty_value, read_at=stamp
    )
    if isinstance(gated, dict):
        return gated
    ref, scoped = gated

    bad_since = _kanban_since_or_error(
        KANBAN_SIGNAL_TASK_COMMENTS,
        since,
        value=scoped,
        source=str(ref.db_path),
        read_at=stamp,
    )
    if bad_since is not None:
        return bad_since
    if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 1):
        return _kanban_child_parse_error(
            KANBAN_SIGNAL_TASK_COMMENTS,
            scoped,
            "limit must be a positive integer",
            source=str(ref.db_path),
            read_at=stamp,
        )
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        return _kanban_child_parse_error(
            KANBAN_SIGNAL_TASK_COMMENTS,
            scoped,
            "offset must be a non-negative integer",
            source=str(ref.db_path),
            read_at=stamp,
        )
    if not isinstance(include_body, bool):
        return _kanban_child_parse_error(
            KANBAN_SIGNAL_TASK_COMMENTS,
            scoped,
            "include_body must be a boolean",
            source=str(ref.db_path),
            read_at=stamp,
        )
    requested = TASK_PAGE_LIMIT if limit is None else limit
    clamped = requested > MAX_LIMIT
    effective = min(requested, MAX_LIMIT)

    try:
        read = read_task_comments(
            ref,
            task_id,
            since=since,
            limit=effective,
            offset=offset,
            include_body=include_body,
            cfg=cfg,
            tmp_root=tmp_root,
            read_at=stamp,
            prefer="copy",
        )
    except (KanbanError, ValueError) as exc:
        return _kanban_child_read_error(
            KANBAN_SIGNAL_TASK_COMMENTS,
            exc=exc,
            value=scoped,
            ref=ref,
            read_at=stamp,
        )

    if read is None:
        return envelope(
            KANBAN_SIGNAL_TASK_COMMENTS,
            value=scoped,
            state="unreachable",
            code="E_NOT_FOUND",
            reason=f"task {task_id!r} does not exist on board {ref.slug!r}",
            source=str(ref.db_path),
            read_at=stamp,
        )

    rows = [dict(row) for row in read.rows]
    fetched = len(rows)
    value: dict[str, Any] = {
        **scoped,
        "path": str(ref.db_path),
        "since": since,
        "limit": effective,
        "limit_clamped": clamped,
        "offset": read.offset,
        "include_body": include_body,
        "comments": rows,
        "count": len(rows),
        "total": read.total,
        "has_more": read.has_more,
        "next_offset": read.next_offset,
        "truncated": False,
        "dropped": 0,
        "oversized_skipped": 0,
        "skipped": [],
        "bodies_withheld": False,
        "body_budget_chars": TASK_COMMENT_BODY_CHARS,
        "revision": read.revision,
        "tier": read.tier,
    }
    if not rows:
        reason = (
            f"comments on board {ref.slug!r} were read successfully and task {task_id!r} has none"
        )
        if since is not None:
            reason += f" since {since}"
        if offset:
            reason += f" at offset {offset}"
        return envelope(
            KANBAN_SIGNAL_TASK_COMMENTS,
            value=value,
            state="empty",
            code=None,
            reason=reason,
            source=str(ref.db_path),
            read_at=stamp,
        )

    budget_hit = False
    skipped: list[dict[str, Any]] = []

    def _flags() -> None:
        delivered = len(rows)
        # ``dropped`` is what the byte guard withheld from *this* page, not from the
        # history: the withheld rows stay reachable at ``next_offset``, so the only rows a
        # caller loses are the ones it chooses not to page to. ``oversized_skipped`` is the
        # one exception: a row that *alone* exceeds the guard can never be delivered at any
        # offset, so it is skipped (and reported by id) instead of stalling the walk.
        #
        # ``count`` is the number of *visible* rows.  A hidden-authored comment keeps a
        # placeholder row (``chars is None``) only so the cursor advances; counting it would
        # publish how many hidden rows share this page, so ``count <= total`` holds.
        value["count"] = sum(1 for row in rows if row.get("chars") is not None)
        value["oversized_skipped"] = len(skipped)
        value["skipped"] = skipped
        value["dropped"] = fetched - delivered - len(skipped)
        more = read.has_more or (delivered + len(skipped)) < fetched
        value["has_more"] = more
        value["next_offset"] = (read.offset + delivered + len(skipped)) if more else None
        value["truncated"] = value["dropped"] > 0 or bool(skipped) or budget_hit

    def _reason() -> str:
        parts: list[str] = []
        if value["bodies_withheld"]:
            parts.append(
                f"the comment document exceeds the {_KANBAN_CHILD_BUDGET_BYTES}-byte response "
                "budget; body excerpts were withheld"
            )
        if value["dropped"]:
            parts.append(
                f"{value['dropped']} comment(s) withheld from this page by the "
                f"{_KANBAN_CHILD_BUDGET_BYTES}-byte response budget; continue at "
                f"next_offset {value['next_offset']}"
            )
        if value["oversized_skipped"]:
            ids = ", ".join(str(item["id"]) for item in value["skipped"])
            text = (
                f"{value['oversized_skipped']} comment(s) skipped at this offset: each alone "
                f"exceeds the {_KANBAN_CHILD_BUDGET_BYTES}-byte response budget and cannot be "
                f"delivered at any offset (id {ids})"
            )
            if value["has_more"]:
                text += f"; the walk continues at next_offset {value['next_offset']}"
            parts.append(text)
        return "; ".join(parts)

    def _document() -> dict[str, Any]:
        reason = _reason()
        return envelope(
            KANBAN_SIGNAL_TASK_COMMENTS,
            value=_board_value(cfg, value),
            state="ok",
            code="E_KANBAN_LIMIT_TRUNCATED" if reason else None,
            reason=reason,
            source=str(ref.db_path),
            read_at=stamp,
        )

    def _size() -> int:
        return len(json.dumps(_document(), separators=(",", ":"), default=str).encode("utf-8"))

    def _withhold_bodies() -> bool:
        if not include_body or not any("body" in row for row in rows):
            return False
        for row in rows:
            row["body"] = None
            row["body_omitted"] = True
        value["bodies_withheld"] = True
        return True

    _flags()
    if _size() > _KANBAN_CHILD_BUDGET_BYTES:
        budget_hit = _withhold_bodies()
    # Newest rows are the useful ones: drop oldest-first until the delivered envelope fits.
    while rows and _size() > _KANBAN_CHILD_BUDGET_BYTES:
        if len(rows) == 1:
            # The newest remaining row is itself over the guard: no offset can ever deliver
            # it, so skip it (reported by id) and let next_offset advance past it instead of
            # returning count:0 at the same offset, which would stall a naive walk forever.
            oversized = rows.pop(0)
            skipped.append({"id": oversized.get("id"), "created_at": oversized.get("created_at")})
            continue
        rows.pop()
        _flags()
    _flags()
    return _document()


def _event_skipped_identity(row: dict[str, Any]) -> dict[str, Any]:
    """Report a skipped event by identity only, small enough to never re-blow the guard.

    ``type`` is clipped because it is the one unbounded field an event row carries: echoing a
    70 KB kind back inside ``skipped`` would put the page back over the byte budget it just
    failed.
    """
    kind = row.get("type")
    if isinstance(kind, str) and len(kind) > 64:
        kind = kind[:64] + "…"
    return {"id": row.get("id"), "created_at": row.get("created_at"), "type": kind}


def kanban_task_events_document(
    cfg: Config,
    board: str,
    task_id: str | None = None,
    since: int | None = None,
    limit: int | None = None,
    *,
    offset: int = 0,
    tmp_root: str | Path | None = None,
    read_at: int | None = None,
    node_key: str | None = None,
    cursor: str | None = None,
    hub_query: Any = None,
) -> dict[str, Any]:
    """``fleet_task_events``: one board's event log (optionally one task), newest first.

    The raw ``payload`` blob is never returned: rows carry ``type`` (the board's ``kind``),
    ``actor``, ``created_at``, ``task_id``, ``run_id`` and only allowlisted payload scalars
    (``payload_omitted`` counts keys withheld, ``payload_truncated`` flags clipped text).
    Same board/task/limit semantics as :func:`kanban_task_comments_document`, including the
    ``offset``/``has_more``/``next_offset`` continuation cursor — a 1,201-event task is
    reachable page by page even when the byte guard fits only a fraction of a 500-row ask.
    The byte guard trims the oldest rows tail-first and ``next_offset`` resumes at the first
    withheld row, so no row is dropped unless the caller stops — except a row that alone
    exceeds the guard, which no offset can deliver: it is skipped and reported
    (``oversized_skipped`` count, ``skipped`` ids) so every walk advances and ends.
    """
    if node_key:
        return _hub_query_document(
            cfg,
            hub_query,
            "fleet_task_events",
            node_key,
            {
                "board": board,
                "task_id": task_id,
                "since": since,
                "limit": limit,
                "offset": offset,
                "cursor": cursor,
            },
        )
    stamp = _now(read_at)
    empty_value: dict[str, Any] = {
        "board": None,
        "task_id": task_id,
        "events": [],
        "count": 0,
        "offset": 0,
        "has_more": False,
        "next_offset": None,
    }
    if not cfg.kanban.enabled:
        return envelope(
            KANBAN_SIGNAL_TASK_EVENTS,
            value=empty_value,
            state="unknown",
            code="E_KANBAN_DISABLED",
            reason="kanban tools are disabled (kanban.enabled=false); no board was read",
            source="",
            read_at=stamp,
        )
    if task_id is not None and (not isinstance(task_id, str) or not task_id.strip()):
        return _kanban_child_parse_error(
            KANBAN_SIGNAL_TASK_EVENTS,
            empty_value,
            "task_id must be a non-empty string when given",
            source="",
            read_at=stamp,
        )

    gated = _kanban_child_board_gate(
        cfg, board, signal=KANBAN_SIGNAL_TASK_EVENTS, value=empty_value, read_at=stamp
    )
    if isinstance(gated, dict):
        return gated
    ref, scoped = gated

    bad_since = _kanban_since_or_error(
        KANBAN_SIGNAL_TASK_EVENTS,
        since,
        value=scoped,
        source=str(ref.db_path),
        read_at=stamp,
    )
    if bad_since is not None:
        return bad_since
    if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 1):
        return _kanban_child_parse_error(
            KANBAN_SIGNAL_TASK_EVENTS,
            scoped,
            "limit must be a positive integer",
            source=str(ref.db_path),
            read_at=stamp,
        )
    requested = TASK_PAGE_LIMIT if limit is None else limit
    clamped = requested > MAX_LIMIT
    effective = min(requested, MAX_LIMIT)
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        return _kanban_child_parse_error(
            KANBAN_SIGNAL_TASK_EVENTS,
            scoped,
            "offset must be a non-negative integer",
            source=str(ref.db_path),
            read_at=stamp,
        )

    try:
        read = read_task_events(
            ref,
            task_id,
            since=since,
            limit=effective,
            offset=offset,
            cfg=cfg,
            tmp_root=tmp_root,
            read_at=stamp,
            prefer="copy",
        )
    except (KanbanError, ValueError) as exc:
        return _kanban_child_read_error(
            KANBAN_SIGNAL_TASK_EVENTS,
            exc=exc,
            value=scoped,
            ref=ref,
            read_at=stamp,
        )

    if read is None:
        return envelope(
            KANBAN_SIGNAL_TASK_EVENTS,
            value=scoped,
            state="unreachable",
            code="E_NOT_FOUND",
            reason=f"task {task_id!r} does not exist on board {ref.slug!r}",
            source=str(ref.db_path),
            read_at=stamp,
        )

    rows = [dict(row) for row in read.rows]
    fetched = len(rows)
    value: dict[str, Any] = {
        **scoped,
        "path": str(ref.db_path),
        "since": since,
        "limit": effective,
        "limit_clamped": clamped,
        "offset": read.offset,
        "events": rows,
        "count": len(rows),
        "total": read.total,
        "has_more": read.has_more,
        "next_offset": read.next_offset,
        "truncated": False,
        "dropped": 0,
        "oversized_skipped": 0,
        "skipped": [],
        "revision": read.revision,
        "tier": read.tier,
    }
    if not rows:
        if task_id is None:
            reason = f"board {ref.slug!r} was read successfully and records no events"
        else:
            reason = (
                f"events on board {ref.slug!r} were read successfully and task {task_id!r} has none"
            )
        if since is not None:
            reason += f" since {since}"
        if offset:
            reason += f" at offset {offset}"
        return envelope(
            KANBAN_SIGNAL_TASK_EVENTS,
            value=value,
            state="empty",
            code=None,
            reason=reason,
            source=str(ref.db_path),
            read_at=stamp,
        )

    budget_hit = False
    skipped: list[dict[str, Any]] = []

    def _flags() -> None:
        delivered = len(rows)
        # ``dropped`` counts only rows the byte guard could not fit on this page; they stay
        # reachable at ``next_offset``, so continuation is the fix and the counter is
        # information, not a silent loss. A row too big to *ever* fit is skipped instead
        # (``oversized_skipped``) so the walk advances rather than repeating its offset.
        value["count"] = delivered
        value["oversized_skipped"] = len(skipped)
        value["skipped"] = skipped
        value["dropped"] = fetched - delivered - len(skipped)
        more = read.has_more or (delivered + len(skipped)) < fetched
        value["has_more"] = more
        value["next_offset"] = (read.offset + delivered + len(skipped)) if more else None
        value["truncated"] = value["dropped"] > 0 or bool(skipped) or budget_hit

    def _reason() -> str:
        parts: list[str] = []
        if value["dropped"]:
            parts.append(
                f"{value['dropped']} event(s) withheld from this page by the "
                f"{_KANBAN_CHILD_BUDGET_BYTES}-byte response budget; continue at "
                f"next_offset {value['next_offset']}"
            )
        if value["oversized_skipped"]:
            ids = ", ".join(str(item["id"]) for item in value["skipped"])
            text = (
                f"{value['oversized_skipped']} event(s) skipped at this offset: each alone "
                f"exceeds the {_KANBAN_CHILD_BUDGET_BYTES}-byte response budget and cannot be "
                f"delivered at any offset (id {ids})"
            )
            if value["has_more"]:
                text += f"; the walk continues at next_offset {value['next_offset']}"
            parts.append(text)
        return "; ".join(parts)

    def _document() -> dict[str, Any]:
        reason = _reason()
        return envelope(
            KANBAN_SIGNAL_TASK_EVENTS,
            value=_board_value(cfg, value),
            state="ok",
            code="E_KANBAN_LIMIT_TRUNCATED" if reason else None,
            reason=reason,
            source=str(ref.db_path),
            read_at=stamp,
        )

    def _size() -> int:
        return len(json.dumps(_document(), separators=(",", ":"), default=str).encode("utf-8"))

    _flags()
    while rows and _size() > _KANBAN_CHILD_BUDGET_BYTES:
        if len(rows) == 1:
            # The newest remaining row is itself over the guard: no offset can ever deliver
            # it, so skip it (reported by id) and let next_offset advance past it instead of
            # returning count:0 at the same offset, which would stall a naive walk forever.
            oversized = rows.pop(0)
            skipped.append(_event_skipped_identity(oversized))
            continue
        rows.pop()
        budget_hit = True
        _flags()
    _flags()
    return _document()


def kanban_workers_document(
    cfg: Config,
    board: str | None = None,
    profile: str | None = None,
    limit: int | None = None,
    *,
    tmp_root: str | Path | None = None,
    read_at: int | None = None,
    node_key: str | None = None,
    hub_query: Any = None,
) -> dict[str, Any]:
    """``fleet_workers``: open task claims, one entry per board/home, per-run rows.

    Scope is the same allowlist as the other kanban tools, but every board is read
    separately and every row carries its own ``host``/``home``/``board`` identity, so a
    claim is never silently merged across homes or boards. Duplicate homes are listed
    per home (with ``duplicate_homes: true`) because a claim belongs to the board copy
    that recorded it.

    Two answers that must not collapse: a board whose data cannot be read produces a
    board entry with ``state="unreachable"`` and its code (and the envelope carries the
    worst state), while a board that **was** read and has no open claim produces an empty
    list plus a reason that says so, the run history it was derived from and — when a
    ``profile`` filter was actually applied — the profile it matched. Liveness is
    never invented: rows carry ``liveness: "claim_open"``, ``liveness_proven: false``,
    claim/heartbeat ages and a document-level caveat.
    """
    if node_key:
        return _hub_query_document(
            cfg,
            hub_query,
            "fleet_workers",
            node_key,
            {"board": board, "profile": profile, "limit": limit},
        )
    stamp = _now(read_at)
    if not cfg.kanban.enabled:
        return envelope(
            KANBAN_SIGNAL_WORKERS,
            value={"boards": [], "claims": [], "count": 0},
            state="unknown",
            code="E_KANBAN_DISABLED",
            reason="kanban tools are disabled (kanban.enabled=false); no board was read",
            source="",
            read_at=stamp,
        )

    refs = discover_boards(cfg)
    slug: str | None = None
    if board is not None:
        slug = board.strip()
        refs = [ref for ref in refs if ref.slug == slug]
        if not refs:
            return _kanban_forbidden(
                slug,
                signal=KANBAN_SIGNAL_WORKERS,
                value={"board": None, "boards": [], "claims": [], "count": 0},
                read_at=stamp,
            )

    requested = TASK_PAGE_LIMIT if limit is None else limit
    if isinstance(requested, bool) or not isinstance(requested, int) or requested < 1:
        return envelope(
            KANBAN_SIGNAL_WORKERS,
            value={"board": slug, "boards": [], "claims": [], "count": 0},
            state="unknown",
            code="E_PARSE",
            reason="limit must be a positive integer",
            source="",
            read_at=stamp,
        )
    clamped = requested > MAX_LIMIT
    effective = min(requested, MAX_LIMIT)
    # QA-001: a ``profile`` filter resolves only against an allowlisted name.  Anything
    # else — a hidden profile, a misspelling, a profile that never existed — is answered
    # with the ordinary empty page: no row can satisfy it, the name never reaches the SQL,
    # and neither ``filters.profile`` nor the board's ``profile_filter`` echoes it.  A
    # denied name and an absent name therefore produce byte-for-byte the same answer.
    profile_denied = bool(profile) and not ProfileGate.from_config(cfg).allows(
        (profile or "").strip()
    )

    homes_per_slug: dict[str, int] = {}
    for ref in refs:
        homes_per_slug[ref.slug] = homes_per_slug.get(ref.slug, 0) + 1

    entries: list[dict[str, Any]] = []
    claims: list[dict[str, Any]] = []
    for ref in refs:
        identity = node_id(ref.home).get("value") or {}
        host = _identity_block(identity)
        entry: dict[str, Any] = {
            "host": host,
            "home": ref.home,
            "profile": Path(ref.home).name,
            "board": ref.slug,
            "workspace": str(ref.path),
            "db_present": ref.db_present,
            "duplicate_homes": homes_per_slug.get(ref.slug, 1) > 1,
            "state": "unreachable",
            "code": None,
            "reason": "",
            "claims": 0,
            "runs_total": None,
            "runs_by_status": None,
            "last_claim_at": None,
            "last_claim_age_s": None,
            "claim_basis": None,
            "profile_filter": None,
            "tier": None,
            "truncated": False,
            "dropped": 0,
        }
        if not ref.db_present:
            entry["code"] = "E_NOT_FOUND"
            entry["reason"] = f"board {ref.slug!r} has no kanban.db under {ref.home}"
            entries.append(entry)
            continue
        try:
            read = read_workers(
                ref,
                profile=profile,
                profile_denied=profile_denied,
                limit=effective,
                cfg=cfg,
                tmp_root=tmp_root,
                read_at=stamp,
                prefer="copy",
            )
        except ValueError as exc:
            entry["state"] = "unknown"
            entry["code"] = "E_PARSE"
            entry["reason"] = str(exc)
            entries.append(entry)
            continue
        except KanbanError as exc:
            entry["state"] = exc.state
            entry["code"] = (
                "E_UNAVAILABLE" if exc.state == "unreachable" and ref.db_present else exc.code
            )
            entry["reason"] = exc.reason
            entries.append(entry)
            continue

        entry["state"] = "ok" if read.rows else "empty"
        entry["claims"] = len(read.rows)
        entry["runs_total"] = read.runs_total
        entry["runs_by_status"] = read.runs_by_status
        entry["last_claim_at"] = read.last_claim_at
        entry["last_claim_age_s"] = (
            None if read.last_claim_at is None else max(0, stamp - read.last_claim_at)
        )
        entry["claim_basis"] = read.basis
        # The profile the rows were really filtered by; ``None`` when none was asked for or
        # the board's ``task_runs`` has no profile column. The empty reason below must not
        # name a filter the read could not apply.
        entry["profile_filter"] = read.profile_filter
        entry["tier"] = read.tier
        entry["truncated"] = read.truncated
        entry["dropped"] = read.dropped
        for row in read.rows:
            claim_row: dict[str, Any] = {
                "host": host,
                "home": ref.home,
                "home_profile": Path(ref.home).name,
                "board": ref.slug,
                "duplicate_homes": entry["duplicate_homes"],
                "tier": read.tier,
                **row,
            }
            # QA-001: a claim whose assignee/run profile is outside the allowlist reads
            # exactly like an unowned run — identity columns null, ``profile_known`` false.
            claim_row = _board_value(cfg, claim_row)
            if claim_row.get("profile") is None:
                claim_row["profile_known"] = False
            claims.append(claim_row)
        entries.append(entry)

    # FM-39 §3: entries and the claim rows that share their identity are marked together,
    # so a claim can never look like a clean join while its board entry is ambiguous.
    mark_collisions(
        [entry["host"] for entry in entries]
        + [claim["host"] for claim in claims if isinstance(claim.get("host"), dict)]
    )
    states = [str(entry.get("state")) for entry in entries]
    state = _worst_state(states)
    code: str | None = None
    reason = ""
    if state in _BAD_ORDER:
        worst = next(entry for entry in entries if entry.get("state") == state)
        code = worst.get("code")
        reason = str(worst.get("reason") or "")
    elif state == "empty":
        if not entries:
            reason = (
                "boards.include names no board, so no board was read "
                "(an empty allowlist is a successful read, not a failure)"
            )
        else:
            reasons = []
            for entry in entries:
                if entry.get("claim_basis") and "no task_runs" in str(entry["claim_basis"]):
                    reasons.append(
                        f"{entry['board']} has no task_runs table, so it records no run claims"
                    )
                else:
                    matched = (
                        f" matching profile={entry['profile_filter']!r}"
                        if entry.get("profile_filter") is not None
                        else ""
                    )
                    reasons.append(
                        f"{entry['board']} was read successfully with 0 open claims{matched} "
                        f"({entry.get('runs_total')} run(s) on record; basis: "
                        f"{entry.get('claim_basis')})"
                    )
            reason = "; ".join(reasons)

    dropped = sum(int(entry.get("dropped") or 0) for entry in entries)
    truncated = clamped or any(bool(entry.get("truncated")) for entry in entries)
    if clamped and not reason:
        reason = (
            f"limit {requested} clamped to the {MAX_LIMIT}-row cap; "
            "narrow with board/profile instead of paging past the cap"
        )

    value: dict[str, Any] = {
        "filters": {"board": slug, "profile": None if profile_denied else profile},
        "boards": entries,
        "claims": claims,
        "count": len(claims),
        "runs_total": sum(int(entry.get("runs_total") or 0) for entry in entries),
        "runs_by_status": _merge_status_counts(entries),
        "last_claim_at": _max_stamp(entries),
        "last_claim_age_s": _last_claim_age(entries, stamp),
        "limit": effective,
        "limit_requested": requested,
        "limit_clamped": clamped,
        "truncated": bool(truncated),
        "dropped": dropped,
        "staleness": {
            "heartbeat_stale_s": cfg.thresholds.heartbeat_stale_s,
            "claim_stale_s": cfg.thresholds.claim_stale_s,
        },
        "liveness_caveat": WORKER_LIVENESS_CAVEAT,
        "tier": next((entry["tier"] for entry in entries if entry.get("tier")), None),
    }
    return envelope(
        KANBAN_SIGNAL_WORKERS,
        value=_board_value(cfg, value),
        state=state,
        code=code,
        reason=reason,
        source=",".join(str(home) for home in cfg.homes),
        read_at=stamp,
    )


def _merge_status_counts(entries: list[dict[str, Any]]) -> dict[str, int]:
    """Sum per-board ``runs_by_status`` maps; a board that could not be read adds nothing."""
    merged: dict[str, int] = {}
    for entry in entries:
        counts = entry.get("runs_by_status")
        if not isinstance(counts, dict):
            continue
        for key, value in counts.items():
            merged[str(key)] = merged.get(str(key), 0) + int(value)
    return dict(sorted(merged.items()))


def _max_stamp(entries: list[dict[str, Any]]) -> int | None:
    """Newest ``last_claim_at`` across readable boards; ``None`` when none recorded one."""
    stamps = [
        int(entry["last_claim_at"])
        for entry in entries
        if isinstance(entry.get("last_claim_at"), int)
    ]
    return max(stamps) if stamps else None


def _last_claim_age(entries: list[dict[str, Any]], now: int) -> int | None:
    newest = _max_stamp(entries)
    return None if newest is None else max(0, now - newest)


def _kanban_forbidden(
    slug: str,
    *,
    signal: str = KANBAN_SIGNAL_TASKS,
    value: dict[str, Any] | None = None,
    read_at: int | None = None,
) -> dict[str, Any]:
    """Refuse a board that board policy does not allow, without confirming it exists.

    One wording covers "never named", "subtracted by ``boards.exclude``" and "there is
    a directory of that name you may not see": the caller learns the scope rule, not
    the filesystem and not which list did the subtraction.
    """
    return envelope(
        signal,
        value=({"board": None, "tasks": [], "count": 0} if value is None else dict(value)),
        state="unreachable",
        code="E_FORBIDDEN",
        reason=(
            f"board {slug!r} is not allowed by board policy; only allowlisted boards are readable"
        ),
        source="",
        read_at=read_at,
    )


def _budget_rows(rows: list[dict[str, Any]], budget: int) -> tuple[list[dict[str, Any]], int]:
    """Keep rows newest-first until the next one would exceed ``budget`` serialized bytes.

    The first row is always kept so a caller can make progress even when one row alone is
    larger than the budget (the same rule the FM-32a.3 comment budget uses).
    """
    kept: list[dict[str, Any]] = []
    used = 0
    for row in rows:
        size = len(json.dumps(row, separators=(",", ":"), default=str).encode("utf-8"))
        if kept and used + size > budget:
            break
        kept.append(row)
        used += size
    return kept, len(rows) - len(kept)


def _worst_state(states: Sequence[str]) -> str:
    """The envelope state for a document built from several rows."""
    for bad in _BAD_ORDER:
        if bad in states:
            return bad
    if "ok" in states:
        return "ok"
    return "empty"
