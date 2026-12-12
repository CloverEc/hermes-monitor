"""Fleet-wide usage aggregation and historical agent inventory (DESIGN §6.6).

FM-34a implements slices S0-S3 and S6: the published ``fleet_usage`` / ``fleet_agents``
contract, the collector over **permitted** profile databases, the two MCP tools, and the
redaction/consistency proofs. The provider-limits stub (``fleet_providers``) is FM-34b and
is deliberately absent.

Two rules shape every field here:

* **Measured, estimated and included are different quantities.** ``estimated_cost_usd``
  and ``actual_cost_usd`` are never blended, subscription-included calls are counted but
  never converted into API dollars, and a row that carries both an included billing mode
  and an estimate is counted in ``cost_inconsistent_rows`` instead of being summed.
* **A missing measurement is ``null`` plus a closed-vocabulary reason**, never ``0`` or
  an empty string. The reason codes are listed in :data:`NA_CODES`.

Nothing in this module writes. Every database is opened through the §3.4 read-only ladder
(:func:`hermes_fleetwatch.core.sessions._open_state`) and every profile name is checked
against ``sessions.allow_profiles`` *before* a path is resolved (§5.9 rule 4).
"""

from __future__ import annotations

import json
import math
import os
import platform
import re
import sqlite3
import time
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any, Final

from . import envelope
from .config import SessionsCfg
from .sessions import (
    _CURSOR_KEYS,
    CURSOR_VERSION,
    _b64d,
    _b64e,
    _BadRequest,
    _extra_patterns,
    _fingerprint,
    _iso,
    _missing_columns,
    _open_state,
    _parse_bound,
    _payload_size,
    _profile_allowed,
    _profile_db,
    _raw_bound,
    _Redactor,
    _sessions_revision,
)
from .sqlite_ro import columns_of

__all__ = [
    "AGENT_DEFAULT_PERIOD",
    "AGENT_DEFAULT_LIMIT",
    "AGENT_MAX_LIMIT",
    "AGENT_STATES",
    "DEFAULT_PERIOD",
    "GROUP_BY",
    "MAX_PROFILES",
    "NA_CODES",
    "PERIODS",
    "USAGE_DEFAULT_LIMIT",
    "USAGE_MAX_LIMIT",
    "UsageApi",
]

#: Envelope signal names. Kept in one place so tests can assert the published names.
SIGNALS: Final[dict[str, str]] = {
    "usage": "fleet.usage",
    "agents": "fleet.agents",
}

#: Resolved-period labels (§6.6.2). ``all`` means "no lower bound".
PERIODS: Final[tuple[str, ...]] = ("today", "7d", "30d", "month", "all")

#: The default is a code constant, not a config key: the owner has not approved new
#: configuration surface yet (FM-34a gate). See the PR's pending-approval list.
DEFAULT_PERIOD: Final = "30d"

#: ``fleet_agents`` defaults to the same 30-day effective-activity window (§6.6.3).
AGENT_DEFAULT_PERIOD: Final = "30d"

#: Grouping dimensions, exactly the closed set in §6.6.2.
GROUP_BY: Final[tuple[str, ...]] = (
    "profile",
    "host",
    "provider",
    "model",
    "day",
    "task",
    "billing_mode",
)

#: Explicit delegation rows are capped per agent (§6.6.4) so a busy parent cannot flood
#: a page; the roll-up counters stay complete.
DELEGATION_ROW_LIMIT: Final = 50

#: ``end_reason`` is taken verbatim (§6.6.3) but bounded so a corrupt/oversized column value
#: cannot bloat the response; truncation is disclosed with ``end_reason_truncated: true``.
END_REASON_LIMIT: Final = 256

#: Lifecycle labels for historical agents (§6.6.3).
AGENT_STATES: Final[tuple[str, ...]] = ("open", "ended", "reaped", "archived", "unknown")

#: Page sizes from the approved contract. Not exposed as config keys yet.
USAGE_DEFAULT_LIMIT: Final = 50
USAGE_MAX_LIMIT: Final = 500
AGENT_DEFAULT_LIMIT: Final = 100
AGENT_MAX_LIMIT: Final = 500
MAX_PROFILES: Final = 16

#: "Recently active" boundary used for ``open`` when the caller's window is wider.
ACTIVITY_WINDOW_S: Final = 900

#: Closed vocabulary of field-level missing reasons (§6.6.2 rule 4). These are values of
#: a ``why`` object, never envelope codes; the only envelope code this module can add is
#: ``E_AGENT_LIMIT_TRUNCATED`` (§6.6.8), defined in DESIGN §6.5.4 and first registered in
#: the runtime taxonomy by this change (M3.4a).
NA_CODES: Final[tuple[str, ...]] = (
    "NA_PROVIDER_UNATTRIBUTED",
    "NA_MODEL_UNRECORDED",
    "NA_BILLING_MODE_UNRECORDED",
    "NA_COST_UNPRICED",
    "NA_CACHE_NOT_REPORTED",
    "NA_REASONING_NOT_REPORTED",
    "NA_ERRORS_NOT_RECORDED",
    "NA_USAGE_NOT_COLLECTED",
    "NA_ROLE_UNLINKED",
    "NA_DELEGATION_SESSION_UNLINKED",
    "NA_COST_INCLUDED_NO_INVOICE",
    "NA_NOT_EVALUATED",
    "NA_END_REASON_UNRECORDED",
)

#: Columns the collector names in ``session_model_usage``. Order matters for row unpacking.
USAGE_TABLE_COLUMNS: Final[tuple[str, ...]] = (
    "session_id",
    "model",
    "billing_provider",
    "billing_mode",
    "task",
    "api_call_count",
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "reasoning_tokens",
    "estimated_cost_usd",
    "actual_cost_usd",
    "cost_status",
    "cost_source",
    "first_seen",
)

#: Columns the inventory reads from ``sessions``. Titles, prompts, ``*_json`` blobs and
#: every other free-text column are absent by construction.
AGENT_SESSION_COLUMNS: Final[tuple[str, ...]] = (
    "id",
    "parent_session_id",
    "profile_name",
    "started_at",
    "ended_at",
    "end_reason",
    "archived",
    "last_activity_at",
    "model",
    "source",
    "billing_provider",
    "billing_mode",
    "message_count",
    "tool_call_count",
    "api_call_count",
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "reasoning_tokens",
    "pricing_version",
)

_USAGE_SQL: Final = "SELECT " + ", ".join(USAGE_TABLE_COLUMNS) + " FROM session_model_usage"
_SESSION_SQL: Final = "SELECT " + ", ".join(AGENT_SESSION_COLUMNS) + " FROM sessions"

_INCLUDED_MODE: Final = "subscription_included"
_TOKEN_FIELDS: Final[tuple[str, ...]] = (
    "input_tokens",
    "output_tokens",
    "cache_read",
    "cache_write",
    "reasoning",
)
_ORPHAN_REAP: Final = re.compile(r"orphan[_-]?reap", re.IGNORECASE)
_BUDGET_FLOOR: Final = 4096
_BUDGET_CEILING: Final = 262_144


@dataclass(frozen=True)
class UsageApi:
    """Facade bound to one HERMES home, mirroring :class:`SessionsApi`.

    The MCP layer resolves the node to exactly one local home and constructs this facade;
    :meth:`usage` and :meth:`agents` are then plain, testable calls.
    """

    home: Path
    cfg: SessionsCfg
    redaction: Any = None
    tmp_root: Path | None = None

    def usage(self, **kwargs: Any) -> dict[str, Any]:
        return fleet_usage(
            self.home,
            cfg=self.cfg,
            redaction=self.redaction,
            tmp_root=self.tmp_root,
            **kwargs,
        )

    def agents(self, **kwargs: Any) -> dict[str, Any]:
        return fleet_agents(
            self.home,
            cfg=self.cfg,
            redaction=self.redaction,
            tmp_root=self.tmp_root,
            **kwargs,
        )


# --- request parsing ------------------------------------------------------------------


def _scope_profiles(cfg: SessionsCfg, profile: Any, profiles: Any) -> list[str]:
    """Resolve the requested profiles to an allow-listed list, default-deny.

    With neither argument the scope is every profile the config permits (still an
    explicit allowlist, never a directory scan). A named profile that is not permitted
    and a named profile that does not exist produce the *same* denial.
    """
    if profile is not None and profiles is not None:
        raise _BadRequest("pass either profile or profiles, not both")
    requested: list[Any] | None
    if profiles is not None:
        if isinstance(profiles, (str, bytes)) or not isinstance(profiles, Iterable):
            raise _BadRequest("profiles must be a list of profile names")
        requested = list(profiles)
        if not requested:
            raise _BadRequest("profiles must not be empty")
        if len(requested) > MAX_PROFILES:
            raise _BadRequest(f"at most {MAX_PROFILES} profiles per request")
    elif profile is not None:
        requested = [profile]
    else:
        requested = [name for name in cfg.allow_profiles]
        if not requested:
            raise _BadRequest(
                "no profiles are permitted; add names to sessions.allow_profiles",
                code="E_NOT_FOUND",
            )
    resolved: list[str] = []
    for name in requested:
        if not _profile_allowed(name, cfg):
            # QA-001 (FM-34a): a profile outside the allowlist is refused exactly like a
            # profile that is not there — same code, same state, no existence probe. The
            # scope decision never touches the filesystem, so a hidden profile and an
            # absent one cannot be told apart from the response.
            raise _BadRequest(
                "a requested profile is not in sessions.allow_profiles",
                code="E_NOT_FOUND",
            )
        if name not in resolved:
            resolved.append(name)
    return resolved


def _choice(value: Any, allowed: Sequence[str], *, param: str, default: str) -> str:
    if value is None:
        return default
    if not isinstance(value, str) or value not in allowed:
        raise _BadRequest(f"{param} must be one of {', '.join(allowed)}")
    return value


def _positive_int(value: Any, *, param: str, default: int, maximum: int) -> tuple[int, bool]:
    if value is None:
        return default, False
    if isinstance(value, bool) or not isinstance(value, int):
        raise _BadRequest(f"{param} must be an integer")
    if value < 1:
        raise _BadRequest(f"{param} must be >= 1")
    if value > maximum:
        return maximum, True
    return value, False


def _task_scope(value: Any) -> str:
    return _choice(value, ("all", "main_loop", "auxiliary"), param="task_scope", default="all")


def _tz_for(until: Any) -> tzinfo:
    if isinstance(until, str):
        try:
            parsed = datetime.fromisoformat(until.strip().replace("Z", "+00:00"))
        except ValueError:
            parsed = None
        if parsed is not None and parsed.tzinfo is not None:
            return parsed.tzinfo
    return datetime.now().astimezone().tzinfo or timezone.utc


def _offset_label(moment: datetime) -> str:
    offset = moment.utcoffset() or timedelta(0)
    total = int(offset.total_seconds())
    sign = "+" if total >= 0 else "-"
    total = abs(total)
    return f"{sign}{total // 3600:02d}:{(total % 3600) // 60:02d}"


def _resolve_period(
    period: Any, since: Any, until: Any, *, now: float, tz: tzinfo
) -> tuple[str | None, float | None, float | None, str | None]:
    """Resolve ``period`` or ``since``/``until`` to a half-open epoch window.

    Returns ``(label, since_epoch, until_epoch, day_timezone)``. Relative labels are
    resolved once on the collector clock and echoed; a cursor reuses that resolved pair,
    so a relative window never slides under a running pagination.
    """
    if since is not None or until is not None:
        if period is not None:
            raise _BadRequest("period and since/until are mutually exclusive")
        t_from = _parse_bound(since, now=now, param="since")
        t_to = _parse_bound(until, now=now, param="until")
        if t_from is not None and t_to is not None and t_from > t_to:
            raise _BadRequest("since must not be later than until")
        return None, t_from, t_to, None
    label = _choice(period, PERIODS, param="period", default=DEFAULT_PERIOD)
    moment = datetime.fromtimestamp(now, tz=tz)
    if label == "all":
        return label, None, None, None
    if label == "today":
        start = moment.replace(hour=0, minute=0, second=0, microsecond=0)
    elif label == "month":
        start = moment.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    else:
        days = 7 if label == "7d" else 30
        start = moment - timedelta(days=days)
    return label, start.timestamp(), now, _offset_label(moment)


def _period_block(
    label: str | None,
    t_from: float | None,
    t_to: float | None,
    day_tz: str | None,
) -> dict[str, Any]:
    return {
        "label": label,
        "since": _iso(t_from),
        "until": _iso(t_to),
        "half_open": True,
        "day_timezone": day_tz,
    }


def _in_window(value: Any, t_from: float | None, t_to: float | None) -> bool:
    if value is None:
        return False
    try:
        stamp = float(value)
    except (TypeError, ValueError):
        return False
    if t_from is not None and stamp < t_from:
        return False
    if t_to is not None and stamp >= t_to:
        return False
    return True


# --- cursor ---------------------------------------------------------------------------


def _decode_cursor(
    cursor: Any,
    *,
    kind: str,
    order: str,
    fingerprint: str,
    group_by: str | None,
) -> tuple[Any, tuple[float | None, int]]:
    """Decode a §5.9 envelope into ``(anchor, (until_epoch, revision))``.

    The payload keys are the §5.9 ones unchanged; ``k`` distinguishes the two §6.6
    kinds, ``p`` is ``"*"`` (multi-profile), ``s`` is null, ``q`` is the group-by
    dimension, and ``w`` carries ``[until_epoch, revision]`` exactly as §6.6.2 names it.
    """
    if not isinstance(cursor, str) or not cursor.strip():
        raise _BadRequest("cursor is not a string", code="E_CURSOR_INVALID")
    if len(cursor) > 4096:
        raise _BadRequest("cursor is unreasonably large", code="E_CURSOR_INVALID")
    import binascii

    try:
        payload = json.loads(_b64d(cursor.strip()))
    except (binascii.Error, ValueError, TypeError):
        raise _BadRequest("cursor is not decodable", code="E_CURSOR_INVALID") from None
    if not isinstance(payload, Mapping) or set(payload) != _CURSOR_KEYS:
        raise _BadRequest("cursor payload has the wrong shape", code="E_CURSOR_INVALID")
    if payload["v"] != CURSOR_VERSION or isinstance(payload["v"], bool):
        raise _BadRequest("cursor version is not supported", code="E_CURSOR_INVALID")
    mismatches = [
        name
        for name, expected in (
            ("k", kind),
            ("p", "*"),
            ("s", None),
            ("d", order),
            ("f", fingerprint),
            ("q", group_by),
        )
        if payload[name] != expected
    ]
    if mismatches:
        raise _BadRequest(
            "cursor does not belong to this scope/filter set (" + ", ".join(mismatches) + ")",
            code="E_CURSOR_INVALID",
        )
    window = payload["w"]
    if not isinstance(window, list) or len(window) != 2:
        raise _BadRequest("cursor window has the wrong shape", code="E_CURSOR_INVALID")
    until_raw, revision_raw = window
    if until_raw is not None and (
        isinstance(until_raw, bool) or not isinstance(until_raw, (int, float))
    ):
        raise _BadRequest("cursor window is not numeric", code="E_CURSOR_INVALID")
    if isinstance(revision_raw, bool) or not isinstance(revision_raw, int):
        raise _BadRequest("cursor revision is not an integer", code="E_CURSOR_INVALID")
    return payload["a"], (
        None if until_raw is None else float(until_raw),
        int(revision_raw),
    )


def _encode_cursor(
    *,
    kind: str,
    anchor: Any,
    order: str,
    fingerprint: str,
    group_by: str | None,
    until: float | None,
    revision: int,
) -> str:
    payload = {
        "v": CURSOR_VERSION,
        "k": kind,
        "p": "*",
        "s": None,
        "a": anchor,
        "d": order,
        "f": fingerprint,
        "q": group_by,
        "w": [until, revision],
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return _b64e(raw.encode("ascii"))


def _check_revision(
    revision: int, cursor_window: tuple[float | None, int], until: float | None
) -> None:
    carried_until, carried_revision = cursor_window
    if carried_until != until:
        raise _BadRequest("cursor window does not match this request", code="E_CURSOR_INVALID")
    if carried_revision != revision:
        raise _BadRequest(
            "the ledger changed since this cursor was issued; restart from page 1",
            code="E_CURSOR_INVALID",
        )


# --- per-profile reads ----------------------------------------------------------------


@dataclass
class _ProfileFailure:
    profile: str
    code: str
    state: str
    reason: str


@dataclass
class _UsageRow:
    profile: str
    session_id: str
    model: str
    provider: str
    billing_mode: str
    task: str
    api_calls: int
    input_tokens: int
    output_tokens: int
    cache_read: int
    cache_write: int
    reasoning: int
    estimated_usd: float
    actual_usd: float
    cost_status: str | None
    cost_source: str | None
    first_seen: float | None


def _int(value: Any) -> int:
    if value is None or isinstance(value, bool):
        return 0
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _first_number(*values: Any) -> float | None:
    for value in values:
        if value is None or isinstance(value, bool):
            continue
        try:
            return float(value)
        except (TypeError, ValueError):
            continue
    return None


def _float(value: Any) -> float:
    if value is None or isinstance(value, bool):
        return 0.0
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return number if math.isfinite(number) else 0.0


def _usage_row(profile: str, row: Sequence[Any]) -> _UsageRow:
    data = dict(zip(USAGE_TABLE_COLUMNS, row, strict=False))
    return _UsageRow(
        profile=profile,
        session_id=str(data.get("session_id") or ""),
        model=str(data.get("model") or ""),
        provider=str(data.get("billing_provider") or ""),
        billing_mode=str(data.get("billing_mode") or ""),
        task=str(data.get("task") or ""),
        api_calls=_int(data.get("api_call_count")),
        input_tokens=_int(data.get("input_tokens")),
        output_tokens=_int(data.get("output_tokens")),
        cache_read=_int(data.get("cache_read_tokens")),
        cache_write=_int(data.get("cache_write_tokens")),
        reasoning=_int(data.get("reasoning_tokens")),
        estimated_usd=_float(data.get("estimated_cost_usd")),
        actual_usd=_float(data.get("actual_cost_usd")),
        cost_status=(
            str(data["cost_status"]) if data.get("cost_status") not in (None, "") else None
        ),
        cost_source=(
            str(data["cost_source"]) if data.get("cost_source") not in (None, "") else None
        ),
        first_seen=(_float(data["first_seen"]) if data.get("first_seen") is not None else None),
    )


def _load_usage_rows(conn: sqlite3.Connection, profile: str) -> list[_UsageRow]:
    return [_usage_row(profile, row) for row in conn.execute(_USAGE_SQL)]


def _session_row(row: Sequence[Any]) -> dict[str, Any]:
    return dict(zip(AGENT_SESSION_COLUMNS, row, strict=False))


def _load_sessions(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return [_session_row(row) for row in conn.execute(_SESSION_SQL)]


def _effective_activity(session: Mapping[str, Any]) -> float | None:
    activity = session.get("last_activity_at")
    if activity is None:
        activity = session.get("started_at")
    if activity is None:
        return None
    try:
        return float(activity)
    except (TypeError, ValueError):
        return None


@contextmanager
def _open_profiles(
    home: Path,
    profiles: Sequence[str],
    cfg: SessionsCfg,
    tmp_root: str | os.PathLike[str] | None,
    signal: str,
    read_at: int | None,
) -> Iterator[tuple[dict[str, sqlite3.Connection], list[_ProfileFailure]]]:
    """Open every permitted profile through the read-only ladder and close all on exit."""
    handles: dict[str, sqlite3.Connection] = {}
    failures: list[_ProfileFailure] = []
    with ExitStack() as stack:
        for profile in profiles:
            db_path = _profile_db(home, profile)
            read, failure = stack.enter_context(
                _open_state(db_path, cfg, tmp_root, signal, read_at)
            )
            if failure is not None:
                failures.append(
                    _ProfileFailure(
                        profile=profile,
                        code=str(failure.get("code") or "E_NOT_FOUND"),
                        state=str(failure.get("state") or "unreachable"),
                        reason=str(failure.get("reason") or "profile database is unreadable"),
                    )
                )
                continue
            if read.conn is None:  # pragma: no cover - success always carries a handle
                continue
            handles[profile] = read.conn
        yield handles, failures


def _load_tables(
    handles: Mapping[str, sqlite3.Connection],
    failures: list[_ProfileFailure],
    *,
    need_usage: bool,
    need_sessions: bool,
) -> tuple[dict[str, list[_UsageRow]], dict[str, list[dict[str, Any]]], set[str]]:
    """Read the requested tables from open handles; schema drift fails that profile."""
    usage: dict[str, list[_UsageRow]] = {}
    sessions: dict[str, list[dict[str, Any]]] = {}
    usable: set[str] = set()
    for profile, conn in handles.items():
        if need_usage:
            missing = _missing_columns(conn, "session_model_usage", USAGE_TABLE_COLUMNS)
            if missing:
                failures.append(
                    _ProfileFailure(
                        profile=profile,
                        code="E_SCHEMA_MISMATCH",
                        state="unknown",
                        reason="session_model_usage is missing column(s): " + ", ".join(missing),
                    )
                )
                continue
        if need_sessions and not columns_of(conn, "sessions"):
            failures.append(
                _ProfileFailure(
                    profile=profile,
                    code="E_SCHEMA_MISMATCH",
                    state="unknown",
                    reason="the sessions table is absent",
                )
            )
            continue
        try:
            if need_usage:
                usage[profile] = _load_usage_rows(conn, profile)
            if need_sessions:
                sessions[profile] = _load_sessions(conn)
        except sqlite3.Error as exc:
            failures.append(
                _ProfileFailure(
                    profile=profile,
                    code="E_PARSE",
                    state="unknown",
                    reason=f"query failed: {exc}",
                )
            )
            continue
        usable.add(profile)
    return usage, sessions, usable


def _revision_for(conn: sqlite3.Connection, *, usage: bool) -> int:
    revision = _sessions_revision(conn)
    if usage and columns_of(conn, "session_model_usage"):
        row = conn.execute("SELECT COALESCE(MAX(rowid), 0) FROM session_model_usage").fetchone()
        revision += int(row[0]) if row is not None else 0
    return revision


# --- aggregation ----------------------------------------------------------------------


@dataclass
class _Acc:
    key: str | None
    why: str | None = None
    rows: int = 0
    api_calls: int = 0
    tokens: dict[str, int] = field(default_factory=lambda: {name: 0 for name in _TOKEN_FIELDS})
    cache_reported: bool = False
    reasoning_reported: bool = False
    estimated_usd: float = 0.0
    estimated_rows: int = 0
    actual_usd: float = 0.0
    actual_rows: int = 0
    unpriced_calls: int = 0
    included_calls: int = 0
    included_io: int = 0
    included_cache_read: int = 0
    included_cache_write: int = 0
    inconsistent_rows: int = 0
    statuses: set[str] = field(default_factory=set)
    sources: set[str] = field(default_factory=set)
    modes: set[str] = field(default_factory=set)
    modes_unrecorded_calls: int = 0
    sessions: set[str] = field(default_factory=set)


def _group_key(
    row: _UsageRow, dimension: str, host: str, tz: tzinfo
) -> tuple[str | None, str | None]:
    if dimension == "profile":
        return row.profile, None
    if dimension == "host":
        return host, None
    if dimension == "provider":
        return (row.provider, None) if row.provider else (None, "NA_PROVIDER_UNATTRIBUTED")
    if dimension == "model":
        return (row.model, None) if row.model else (None, "NA_MODEL_UNRECORDED")
    if dimension == "billing_mode":
        return (
            (row.billing_mode, None) if row.billing_mode else (None, "NA_BILLING_MODE_UNRECORDED")
        )
    if dimension == "task":
        return (row.task or "main_loop"), None
    if dimension == "day":
        if row.first_seen is None:
            return None, None
        return datetime.fromtimestamp(row.first_seen, tz=tz).strftime("%Y-%m-%d"), None
    raise AssertionError(f"unhandled group dimension {dimension!r}")


def _accumulate(acc: _Acc, row: _UsageRow, *, redact: _Redactor) -> None:
    acc.rows += 1
    acc.api_calls += row.api_calls
    for name in _TOKEN_FIELDS:
        acc.tokens[name] += getattr(row, name)
    if row.cache_read or row.cache_write:
        acc.cache_reported = True
    if row.reasoning:
        acc.reasoning_reported = True
    acc.sessions.add(row.session_id)
    if row.billing_mode:
        acc.modes.add(redact(row.billing_mode))
    else:
        acc.modes_unrecorded_calls += row.api_calls
    if row.cost_status:
        acc.statuses.add(redact(row.cost_status))
    if row.cost_source:
        acc.sources.add(redact(row.cost_source))
    included = row.billing_mode == _INCLUDED_MODE
    if included:
        acc.included_calls += row.api_calls
        acc.included_io += row.input_tokens + row.output_tokens
        acc.included_cache_read += row.cache_read
        acc.included_cache_write += row.cache_write
        if row.estimated_usd > 0:
            acc.inconsistent_rows += 1
        return
    if row.cost_status == "estimated":
        acc.estimated_rows += 1
        acc.estimated_usd += row.estimated_usd
    elif row.cost_status == "actual":
        acc.actual_rows += 1
        acc.actual_usd += row.actual_usd
    else:
        acc.unpriced_calls += row.api_calls


def _token_block(acc: _Acc) -> tuple[dict[str, Any], dict[str, str]]:
    why: dict[str, str] = {}
    measured_cache = acc.cache_reported or acc.api_calls == 0
    measured_reasoning = acc.reasoning_reported or acc.api_calls == 0
    cache_read: int | None = acc.tokens["cache_read"] if measured_cache else None
    cache_write: int | None = acc.tokens["cache_write"] if measured_cache else None
    reasoning: int | None = acc.tokens["reasoning"] if measured_reasoning else None
    if not measured_cache:
        why["cache_read"] = "NA_CACHE_NOT_REPORTED"
        why["cache_write"] = "NA_CACHE_NOT_REPORTED"
    if not measured_reasoning:
        why["reasoning"] = "NA_REASONING_NOT_REPORTED"
    return (
        {
            "in": acc.tokens["input_tokens"],
            "out": acc.tokens["output_tokens"],
            "cache_read": cache_read,
            "cache_write": cache_write,
            "reasoning": reasoning,
            "io": acc.tokens["input_tokens"] + acc.tokens["output_tokens"],
        },
        why,
    )


def _cost_block(acc: _Acc) -> tuple[dict[str, Any], dict[str, str]]:
    why: dict[str, str] = {}
    estimated: float | None = round(acc.estimated_usd, 6) if acc.estimated_rows else None
    actual: float | None = round(acc.actual_usd, 6) if acc.actual_rows else None
    if estimated is None:
        why["estimated_usd"] = "NA_COST_UNPRICED"
    if actual is None:
        why["actual_usd"] = "NA_COST_UNPRICED"
    if acc.included_calls:
        why["invoice_usd"] = "NA_COST_INCLUDED_NO_INVOICE"
    status = None
    if len(acc.statuses) == 1:
        status = next(iter(acc.statuses))
    elif acc.statuses:
        status = "mixed"
    if status is None:
        why["cost_status"] = "NA_COST_UNPRICED"
    return (
        {
            "api_cost": {
                "estimated_usd": estimated,
                "actual_usd": actual,
                "unpriced_calls": acc.unpriced_calls,
                "pricing_source": sorted(acc.sources),
            },
            "allotment": {
                "included_calls": acc.included_calls,
                "included_tokens_io": acc.included_io,
                "included_tokens_cache_read": acc.included_cache_read,
                "included_tokens_cache_write": acc.included_cache_write,
            },
            # §6.6.6 names ``invoice_usd`` but keeps money out of ``allotment`` (C1), so
            # the field sits beside the cost partition, always null until an invoice is
            # ever recorded locally.
            "invoice_usd": None,
            "cost_basis": _cost_basis([acc]),
            "cost_inconsistent_rows": acc.inconsistent_rows,
            "billing_mode_unrecorded_calls": acc.modes_unrecorded_calls,
            "warnings": (["cost_inconsistent_rows"] if acc.inconsistent_rows else [])
            + (["billing_mode_unrecorded"] if acc.modes_unrecorded_calls else []),
            "cost_status": status,
            "cost_statuses": sorted(acc.statuses),
            "billing_modes": sorted(acc.modes),
        },
        why,
    )


def _cost_basis(accs: Iterable[_Acc]) -> str:
    kinds: set[str] = set()
    for acc in accs:
        if acc.estimated_rows:
            kinds.add("estimated")
        if acc.actual_rows:
            kinds.add("actual")
        if acc.included_calls:
            kinds.add("included")
    if not kinds:
        return "unknown"
    if len(kinds) > 1:
        return "mixed"
    return next(iter(kinds))


def _redacted_filters(filters: Mapping[str, Any], redact: _Redactor) -> dict[str, Any]:
    """Echo caller filters with credential-shaped strings scrubbed (§6.6.9)."""
    return {
        key: redact(value) if isinstance(value, str) else value for key, value in filters.items()
    }


def _acc_row(
    acc: _Acc, dimension: str, *, include_sessions: bool, redact: _Redactor
) -> dict[str, Any]:
    tokens, token_why = _token_block(acc)
    cost, cost_why = _cost_block(acc)
    why: dict[str, str] = {}
    if acc.key is None and acc.why:
        why["key"] = acc.why
    why.update(token_why)
    why.update(cost_why)
    row: dict[str, Any] = {
        # Group keys are values read from the ledger (provider names, model ids, task
        # classes, host names) and pass through the same redactor as agent fields.
        "key": redact(acc.key) if isinstance(acc.key, str) else acc.key,
        "api_calls": acc.api_calls,
        **{f"tokens_{name}": value for name, value in tokens.items()},
        **cost,
        "sessions_count": len(acc.sessions),
        "why": why,
    }
    if include_sessions:
        row["sessions"] = sorted(acc.sessions)[:25]
        row["sessions_truncated"] = len(acc.sessions) > 25
    return row


# --- fleet_usage ----------------------------------------------------------------------


def fleet_usage(
    home: str | os.PathLike[str],
    *,
    cfg: SessionsCfg | None = None,
    redaction: Any = None,
    profile: str | None = None,
    profiles: Sequence[str] | None = None,
    period: str | None = None,
    since: Any = None,
    until: Any = None,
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
    tmp_root: str | os.PathLike[str] | None = None,
    read_at: int | None = None,
) -> dict[str, Any]:
    """Aggregate ``session_model_usage`` over permitted profile databases only."""
    signal = SIGNALS["usage"]
    conf = cfg or SessionsCfg()
    now = float(read_at if read_at is not None else time.time())
    local_host = (platform.node() or "localhost")[:64]
    redact = _Redactor(_extra_patterns(redaction))
    carried: tuple[float | None, int] = (None, -1)

    try:
        scope = _scope_profiles(conf, profile, profiles)
        dimension = _choice(group_by, GROUP_BY, param="group_by", default="profile")
        direction = _choice(order, ("asc", "desc"), param="order", default="asc")
        eff_limit, clamped = _positive_int(
            limit, param="limit", default=USAGE_DEFAULT_LIMIT, maximum=USAGE_MAX_LIMIT
        )
        scoped_tasks = _task_scope(task_scope)
        if period is None and since is None and until is None:
            # §6.6.3 documents a 30-day default window. It is a code constant, not a config
            # key (FM-34a config gate); the applied window is always echoed in ``period``.
            period = DEFAULT_PERIOD
        tz = _tz_for(until)
        label, t_from, t_to, day_tz = _resolve_period(period, since, until, now=now, tz=tz)
        if dimension != "day":
            day_tz = None
        filters = {
            "profiles": sorted(scope),
            "provider": provider,
            "model": model,
            "billing_mode": billing_mode,
            "task_scope": scoped_tasks,
            "host": host,
            "since": _raw_bound(since, param="since"),
            "until": _raw_bound(until, param="until"),
            "label": label,
        }
        fingerprint = _fingerprint(filters)
        anchor: Any = None
        if cursor is not None:
            anchor, carried = _decode_cursor(
                cursor, kind="usage", order=direction, fingerprint=fingerprint, group_by=dimension
            )
            t_to = carried[0]
        if anchor is not None and not (anchor is None or isinstance(anchor, str)):
            raise _BadRequest("cursor anchor is not a group key", code="E_CURSOR_INVALID")
    except _BadRequest as exc:
        return _refusal(signal, exc, read_at=read_at)

    with _open_profiles(Path(home), scope, conf, tmp_root, signal, read_at) as (handles, failures):
        usage_by_profile, sessions_by_profile, usable = _load_tables(
            handles, failures, need_usage=True, need_sessions=True
        )
        if not usable and failures:
            first = failures[0]
            return _error_envelope(
                signal,
                first.state,
                first.code,
                "; ".join(f"{f.profile}: {f.reason}" for f in failures),
                str(Path(home)),
                read_at,
            )
        revision = sum(
            _revision_for(conn, usage=True) for name, conn in handles.items() if name in usable
        )
        if cursor is not None:
            carried_until = carried[0]
            label, t_from, t_to, day_tz = _resolve_period(
                period,
                since,
                until,
                now=carried_until if carried_until is not None else now,
                tz=tz,
            )
            if dimension != "day":
                day_tz = None
            try:
                _check_revision(revision, carried, t_to)
            except _BadRequest as exc:
                return _refusal(signal, exc, read_at=read_at)

        all_rows: list[_UsageRow] = []
        for usage_rows in usage_by_profile.values():
            all_rows.extend(usage_rows)
        all_sessions: list[dict[str, Any]] = []
        for session_rows in sessions_by_profile.values():
            all_sessions.extend(session_rows)

        # Scope filters and the window. Rows without ``first_seen`` stay countable but
        # are excluded from every sum (a null timestamp is not evidence of zero usage).
        filtered: list[_UsageRow] = []
        rows_without_timestamps = 0
        for row in all_rows:
            if scoped_tasks == "main_loop" and row.task:
                continue
            if scoped_tasks == "auxiliary" and not row.task:
                continue
            if provider is not None and row.provider != provider:
                continue
            if model is not None and row.model != model:
                continue
            if billing_mode is not None and row.billing_mode != billing_mode:
                continue
            if row.first_seen is None:
                rows_without_timestamps += 1
                continue
            if not _in_window(row.first_seen, t_from, t_to):
                continue
            if host is not None and host != local_host:
                # No per-row host column exists: the reporting host is the only host these
                # rows can belong to, so a foreign filter matches nothing rather than
                # silently returning local data.
                continue
            filtered.append(row)

        # Capability is judged per (provider, model) across the filtered scope, which is
        # the narrowest inference §6.6.2 permits for all-zero cache/reasoning counters.
        capability: dict[tuple[str, str], tuple[bool, bool]] = {}
        for row in filtered:
            cap_key = (row.provider, row.model)
            cache, reasoning = capability.get(cap_key, (False, False))
            capability[cap_key] = (
                cache or bool(row.cache_read or row.cache_write),
                reasoning or bool(row.reasoning),
            )

        accs: dict[str | None, _Acc] = {}
        for row in filtered:
            key, why = _group_key(row, dimension, local_host, tz)
            acc = accs.get(key)
            if acc is None:
                acc = _Acc(key=key, why=why)
                accs[key] = acc
            cache_ok, reasoning_ok = capability.get((row.provider, row.model), (False, False))
            _accumulate(acc, row, redact=redact)
            # Group-level capability is the OR over its members; declared after the fact
            # below so a group mixing a reporting and a non-reporting model reports the
            # measured sum rather than hiding it.
            if cache_ok:
                acc.cache_reported = True
            if reasoning_ok:
                acc.reasoning_reported = True

        sessions_in_window = [
            session
            for session in all_sessions
            if _in_window(_effective_activity(session), t_from, t_to)
        ]
        session_ids = {str(session.get("id")) for session in sessions_in_window}
        with_usage = {row.session_id for row in filtered if row.session_id in session_ids}
        unattributed = sum(row.api_calls for row in filtered if not row.provider)
        coverage = {
            "sessions_in_window": len(sessions_in_window),
            "sessions_with_usage": len(with_usage),
            "ratio": (
                round(len(with_usage) / len(sessions_in_window), 4) if sessions_in_window else None
            ),
            "unattributed_api_calls": unattributed,
            "rows_without_timestamps": rows_without_timestamps,
            "partial_profiles": sorted(failure.profile for failure in failures),
        }

        # Reconciliation compares the main-loop ledger with the session counters it is
        # supposed to mirror. It ignores caller filters on purpose: it is a property of
        # the permitted data, not of the view.
        main_rows = [
            row
            for rows in usage_by_profile.values()
            for row in rows
            if not row.task and _in_window(row.first_seen, t_from, t_to)
        ]
        sessions_calls = sum(_int(s.get("api_call_count")) for s in sessions_in_window)
        usage_calls = sum(row.api_calls for row in main_rows)
        per_session_tokens: dict[str, list[int]] = {}
        for row in main_rows:
            bucket = per_session_tokens.setdefault(row.session_id, [0, 0, 0, 0, 0])
            for index, name in enumerate(_TOKEN_FIELDS):
                bucket[index] += getattr(row, name)
        mismatches = 0
        for session in sessions_in_window:
            found_bucket = per_session_tokens.get(str(session.get("id")))
            if found_bucket is None:
                continue
            counters = [_int(session.get(name)) for name in _TOKEN_FIELDS]
            if found_bucket != counters:
                mismatches += 1
        window_rows = [row for row in all_rows if _in_window(row.first_seen, t_from, t_to)]
        reconciliation = {
            "sessions_api_calls": sessions_calls,
            "usage_api_calls": usage_calls,
            "delta": usage_calls - sessions_calls,
            "token_mismatch_sessions": mismatches,
            "non_main_api_calls": sum(row.api_calls for row in window_rows if row.task),
            "duplicate_rows": max(
                0,
                len([row for row in window_rows if not row.task])
                - len(
                    {(row.session_id, row.model, row.task) for row in window_rows if not row.task}
                ),
            ),
        }

        # Totals cover every filtered row; ``groups`` is the page.
        totals_acc = _Acc(key=None)
        for row in filtered:
            _accumulate(totals_acc, row, redact=redact)
        totals_acc.cache_reported = any(row.cache_read or row.cache_write for row in filtered)
        totals_acc.reasoning_reported = any(row.reasoning for row in filtered)
        totals_tokens, totals_token_why = _token_block(totals_acc)
        totals_cost, totals_cost_why = _cost_block(totals_acc)
        totals_why = {**totals_token_why, **totals_cost_why}
        totals = {
            "api_calls": totals_acc.api_calls,
            **{f"tokens_{name}": value for name, value in totals_tokens.items()},
            **totals_cost,
            "why": totals_why,
        }

        ordered = sorted(
            accs.values(),
            key=lambda acc: (acc.key is None, "" if acc.key is None else acc.key),
            reverse=direction == "desc",
        )
        if anchor is not None:
            ordered = [acc for acc in ordered if _after_key(acc.key, anchor, direction)]
        probe = ordered[: eff_limit + 1]
        has_more = len(probe) > eff_limit
        delivered = probe[:eff_limit]

        errors_block = _error_like_messages(
            {name: conn for name, conn in handles.items() if name in usable},
            sessions_by_profile,
            t_from,
            t_to,
        )
        measurement = {
            "tokens": "measured",
            "requests": "measured",
            "cost": totals_cost["cost_basis"],
            "errors": None,
        }
        errors = {
            "errors": None,
            "why": "NA_ERRORS_NOT_RECORDED",
            "error_like_messages": errors_block,
        }

        value: dict[str, Any] = {
            "period": _period_block(label, t_from, t_to, day_tz),
            "filters": _redacted_filters(
                {
                    **filters,
                    "group_by": dimension,
                    "include_sessions": bool(include_sessions),
                },
                redact,
            ),
            "measurement": measurement,
            "totals": totals,
            "coverage": coverage,
            "reconciliation": reconciliation,
            "errors": errors,
            "groups": [
                _acc_row(acc, dimension, include_sessions=include_sessions, redact=redact)
                for acc in delivered
            ],
            "pagination": {},
        }
        value["pagination"] = {
            "limit": eff_limit,
            "limit_requested": limit
            if isinstance(limit, int) and not isinstance(limit, bool)
            else None,
            "clamped": clamped,
            "order": direction,
            "group_by": dimension,
            "count": len(delivered),
            "has_more": has_more,
            "truncated": False,
            "next_cursor": None,
            "revision": revision,
        }
        trimmed = False
        budget = _budget(conf)
        while _payload_size(value) > budget and len(value["groups"]) > 1:
            value["groups"].pop()
            trimmed = True
            has_more = True
        if value["groups"]:
            value["pagination"]["count"] = len(value["groups"])
            value["pagination"]["has_more"] = has_more
            value["pagination"]["truncated"] = trimmed
            if has_more:
                value["pagination"]["next_cursor"] = _encode_cursor(
                    kind="usage",
                    anchor=delivered[len(value["groups"]) - 1].key,
                    order=direction,
                    fingerprint=fingerprint,
                    group_by=dimension,
                    until=t_to,
                    revision=revision,
                )
        elif trimmed:
            value["pagination"]["count"] = 0
            value["pagination"]["has_more"] = False
            value["pagination"]["truncated"] = True

        if failures:
            return _ok_envelope(
                signal,
                value,
                read_at,
                source=str(Path(home)),
                reason="; ".join(f"{f.profile}: {f.reason}" for f in failures),
                excluded=len(failures),
            )
        if not filtered:
            return _ok_envelope(signal, value, read_at, source=str(Path(home)), state="empty")
        if trimmed:
            return _ok_envelope(
                signal,
                value,
                read_at,
                source=str(Path(home)),
                code="E_AGENT_LIMIT_TRUNCATED",
                reason=f"response trimmed to {budget} bytes",
            )
        return _ok_envelope(signal, value, read_at, source=str(Path(home)))


def _after_key(key: str | None, anchor: str, direction: str) -> bool:
    if key is None:
        return False
    return key > anchor if direction == "asc" else key < anchor


def _budget(cfg: SessionsCfg) -> int:
    return max(_BUDGET_FLOOR, min(int(cfg.response_budget_bytes), _BUDGET_CEILING))


def _error_like_messages(
    handles: Mapping[str, sqlite3.Connection],
    sessions_by_profile: Mapping[str, Sequence[Mapping[str, Any]]],
    t_from: float | None,
    t_to: float | None,
) -> dict[str, Any] | None:
    """Count ``finish_reason`` evidence across permitted DBs; a lower bound by nature.

    ``messages.finish_reason`` records an interruption class, not an error object, so
    these counts are explicitly labelled ``lower_bound`` rather than presented as the
    error total. A profile without the table contributes nothing and the block is null
    only when no permitted database has messages at all.
    """
    counts = {"interrupted": 0, "incomplete": 0, "length": 0}
    any_table = False
    for profile, conn in handles.items():
        rows = sessions_by_profile.get(profile, ())
        ids = [
            str(row.get("id")) for row in rows if _in_window(_effective_activity(row), t_from, t_to)
        ]
        if not ids or not columns_of(conn, "messages"):
            continue
        any_table = True
        for start in range(0, len(ids), 400):
            chunk = ids[start : start + 400]
            placeholders = ",".join("?" for _ in chunk)
            try:
                found = conn.execute(
                    "SELECT finish_reason, COUNT(*) FROM messages"
                    f" WHERE session_id IN ({placeholders}) AND finish_reason IS NOT NULL"
                    " GROUP BY finish_reason",
                    chunk,
                ).fetchall()
            except sqlite3.Error:
                continue
            for reason, count in found:
                label = str(reason).strip().lower()
                if label in counts:
                    counts[label] += int(count)
    if not any_table:
        return None
    return {**counts, "lower_bound": True}


# --- fleet_agents ---------------------------------------------------------------------


def _lifecycle(session: Mapping[str, Any], *, now: float) -> tuple[str, str | None]:
    """Return ``(lifecycle, why)`` — a documented function of durable columns only."""
    ended_at = session.get("ended_at")
    end_reason = str(session.get("end_reason") or "")
    if _flag(session.get("archived")):
        return "archived", None
    if end_reason and _ORPHAN_REAP.search(end_reason):
        return "reaped", None
    if ended_at is not None:
        return "ended", None
    activity = _effective_activity(session)
    if activity is not None and now - activity <= ACTIVITY_WINDOW_S:
        return "open", None
    return "unknown", "NA_END_REASON_UNRECORDED"


def _flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() not in {"", "0", "false", "no", "null", "none"}
    return bool(value)


def _agent_usage(rows: Sequence[_UsageRow], redact: _Redactor) -> dict[str, Any]:
    acc = _Acc(key=None)
    for row in rows:
        _accumulate(acc, row, redact=redact)
    tokens, token_why = _token_block(acc)
    cost, cost_why = _cost_block(acc)
    return {
        # §6.6.4 fixes these exact names; they are the raw column vocabulary, not the
        # display vocabulary used by the aggregate rows.
        "input_tokens": tokens["in"],
        "output_tokens": tokens["out"],
        "cache_read_tokens": tokens["cache_read"],
        "cache_write_tokens": tokens["cache_write"],
        "reasoning_tokens": tokens["reasoning"],
        "usage_rows": acc.rows,
        "estimated_cost_usd": cost["api_cost"]["estimated_usd"],
        "actual_cost_usd": cost["api_cost"]["actual_usd"],
        "cost_status": cost["cost_status"],
        "why": {**token_why, **cost_why},
    }


def _delegation_rollup(rows: Sequence[Mapping[str, Any]], redact: _Redactor) -> dict[str, Any]:
    by_state: dict[str, int] = {}
    delivered = 0
    last_dispatched: Any = None
    roles: list[dict[str, Any]] = []
    for row in rows:
        state = str(row.get("state") or "unknown")
        by_state[state] = by_state.get(state, 0) + 1
        if row.get("delivered_at") is not None or row.get("delivery_state") == "delivered":
            delivered += 1
        dispatched = row.get("dispatched_at")
        if dispatched is not None and (last_dispatched is None or dispatched > last_dispatched):
            last_dispatched = dispatched
        role, model = _delegation_identity(row.get("task_json"), redact)
        if role is not None:
            entry = {"role": role, "model": model}
            if entry not in roles and len(roles) < 20:
                roles.append(entry)
    return {
        "count": len(rows),
        "by_state": dict(sorted(by_state.items())),
        "delivered": delivered,
        "pending": len(rows) - delivered,
        "last_dispatched_at": _iso(last_dispatched),
        "roles": roles,
        # ``async_delegations`` records no child session id for any row; the role is
        # measured, the link to an inventory row is not. Never synthesise one.
        "why": "NA_ROLE_UNLINKED" if rows else None,
    }


def _delegation_identity(raw: Any, redact: _Redactor) -> tuple[str | None, str | None]:
    """Whitelisted scalar extraction from ``task_json``: role and model only.

    The blob itself never leaves this function. Unparseable JSON is *not* an error here:
    the delegation is still counted by state, only its role is missing.
    """
    if not isinstance(raw, str) or not raw.strip():
        return None, None
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return None, None
    if not isinstance(parsed, Mapping):
        return None, None
    role = parsed.get("role")
    model = parsed.get("model")
    role_text = redact(str(role))[:64] if role is not None else None
    model_text = redact(str(model))[:120] if model is not None else None
    return role_text or None, model_text or None


def _load_delegations(
    conn: sqlite3.Connection, session_ids: Sequence[str]
) -> dict[str, list[Mapping[str, Any]]]:
    if not session_ids or not columns_of(conn, "async_delegations"):
        return {}
    wanted = (
        "delegation_id",
        "state",
        "dispatched_at",
        "delivered_at",
        "delivery_state",
        "task_json",
    )
    present = set(columns_of(conn, "async_delegations"))
    if not set(wanted) <= present:
        return {}
    result: dict[str, list[Mapping[str, Any]]] = {}
    for start in range(0, len(session_ids), 400):
        chunk = session_ids[start : start + 400]
        placeholders = ",".join("?" for _ in chunk)
        rows = conn.execute(
            "SELECT parent_session_id, "
            + ", ".join(wanted)
            + f" FROM async_delegations WHERE parent_session_id IN ({placeholders})",
            chunk,
        ).fetchall()
        for row in rows:
            data = dict(zip(("parent_session_id", *wanted), row, strict=False))
            result.setdefault(str(data["parent_session_id"]), []).append(data)
    return result


def _agent_row(
    session: Mapping[str, Any],
    *,
    profile: str,
    node: str,
    now: float,
    usage: Sequence[_UsageRow] | None,
    delegations: Sequence[Mapping[str, Any]] | None,
    include_usage: bool,
    redact: _Redactor,
) -> dict[str, Any]:
    redactions: list[str] = []

    def clean(value: Any, *, limit: int | None = None) -> str | None:
        if value is None:
            return None
        text = redact(str(value))
        if text != str(value):
            redactions.append("redaction_applied")
        if limit is not None:
            text = text[:limit]
        return text or None

    session_id = str(session.get("id"))
    lifecycle, lifecycle_why = _lifecycle(session, now=now)
    provider = clean(session.get("billing_provider"), limit=120)
    model = clean(session.get("model"), limit=120)
    mode = clean(session.get("billing_mode"), limit=64)
    end_reason_text = clean(session.get("end_reason"))
    end_reason = end_reason_text[:END_REASON_LIMIT] if end_reason_text is not None else None
    end_reason_truncated = end_reason_text is not None and len(end_reason_text) > END_REASON_LIMIT
    why: dict[str, str] = {}
    if provider is None:
        why["provider"] = "NA_PROVIDER_UNATTRIBUTED"
    if model is None:
        why["model"] = "NA_MODEL_UNRECORDED"
    if mode is None:
        why["billing_mode"] = "NA_BILLING_MODE_UNRECORDED"
    if lifecycle_why is not None:
        why["lifecycle"] = lifecycle_why
    warnings: list[str] = []
    recorded = clean(session.get("profile_name"), limit=64)
    if recorded is not None and recorded != profile:
        warnings.append("RECORDED_PROFILE_MISMATCH")
    activity = _effective_activity(session)
    row: dict[str, Any] = {
        "agent_id": f"{node}|{profile}|{session_id}",
        "node": node,
        "profile": profile,
        "recorded_profile": recorded,
        "session_id": session_id,
        "parent_session_id": clean(session.get("parent_session_id"), limit=128),
        "started_at": _iso(session.get("started_at")),
        "ended_at": _iso(session.get("ended_at")),
        "last_activity_at": _iso(activity),
        "last_activity_epoch_s": round(activity, 3) if activity is not None else None,
        "end_reason": end_reason,
        "end_reason_truncated": end_reason_truncated,
        "lifecycle": lifecycle,
        "lifecycle_basis": "durable_proxy",
        "live_state": None,
        "source": clean(session.get("source"), limit=64),
        "model": model,
        "provider": provider,
        "billing_mode": mode,
        "message_count": _int(session.get("message_count")),
        "tool_call_count": _int(session.get("tool_call_count")),
        "api_call_count": _int(session.get("api_call_count")),
        "redactions": sorted(set(redactions)),
        "warnings": warnings,
        "why": why,
    }
    why["live_state"] = "NA_NOT_EVALUATED"
    if include_usage:
        row["usage"] = _agent_usage(usage or (), redact)
        if not usage:
            row["usage"] = None
            row["why"]["usage"] = "NA_USAGE_NOT_COLLECTED"
        row["delegations"] = (
            _delegation_rollup(delegations, redact) if delegations is not None else None
        )
        if row["delegations"] is None:
            row["why"]["delegations"] = "NA_ROLE_UNLINKED"
    return row


_DELEGATION_LIFECYCLE = {
    "done": "ended",
    "failed": "ended",
    "cancelled": "ended",
    "canceled": "ended",
    "running": "open",
    "pending": "open",
    "queued": "open",
}


def _delegation_agent_rows(
    profile: str,
    node: str,
    parent_session_id: str,
    items: Sequence[Mapping[str, Any]],
    redact: _Redactor,
) -> list[dict[str, Any]]:
    """Synthetic agent rows for delegation-only workers (§6.6.3).

    ``async_delegations`` records the worker's role/model but never a child session id, so
    these rows carry ``session_id: null`` + ``NA_DELEGATION_SESSION_UNLINKED``. They extend
    the §6.5 identity space, which is why the flag defaults to false (owner approval).
    """
    rows: list[dict[str, Any]] = []
    for item in list(items)[:DELEGATION_ROW_LIMIT]:
        state = str(item.get("state") or "")
        lifecycle = _DELEGATION_LIFECYCLE.get(state, "unknown")
        why: dict[str, str] = {
            "session_id": "NA_DELEGATION_SESSION_UNLINKED",
            "live_state": "NA_NOT_EVALUATED",
            "provider": "NA_PROVIDER_UNATTRIBUTED",
            "billing_mode": "NA_BILLING_MODE_UNRECORDED",
            "usage": "NA_USAGE_NOT_COLLECTED",
        }
        if lifecycle == "unknown":
            why["lifecycle"] = "NA_END_REASON_UNRECORDED"
        task: Any = item.get("task_json")
        if isinstance(task, str):
            try:
                task = json.loads(task)
            except (TypeError, ValueError):
                task = None
        if not isinstance(task, Mapping):
            task = {}
        role = task.get("role")
        model = task.get("model")
        dispatched = item.get("dispatched_at")
        delivered = item.get("delivered_at")
        updated = item.get("updated_at")
        activity = _first_number(updated, delivered, dispatched)
        rows.append(
            {
                "agent_id": f"{node}|{profile}|delegation:{item.get('delegation_id')}",
                "node": node,
                "profile": profile,
                "recorded_profile": profile,
                "session_id": None,
                "parent_session_id": parent_session_id,
                "started_at": _iso(dispatched),
                "ended_at": _iso(delivered),
                "last_activity_at": _iso(activity),
                "last_activity_epoch_s": round(activity, 3) if activity is not None else None,
                "end_reason": None,
                "lifecycle": lifecycle,
                "lifecycle_basis": "durable_proxy",
                "live_state": None,
                "source": "delegation",
                "model": redact(str(model)) if model else None,
                "provider": None,
                "billing_mode": None,
                "message_count": None,
                "tool_call_count": None,
                "api_call_count": _int(task.get("api_calls")),
                "role": redact(str(role)) if role else None,
                "delegation_state": state or None,
                "delivery_state": item.get("delivery_state"),
                "redactions": [],
                "warnings": ["DELEGATION_SYNTHETIC_ROW"],
                "usage": None,
                "delegations": None,
                "why": why,
            }
        )
    return rows


def fleet_agents(
    home: str | os.PathLike[str],
    *,
    cfg: SessionsCfg | None = None,
    redaction: Any = None,
    profile: str | None = None,
    profiles: Sequence[str] | None = None,
    since: Any = None,
    until: Any = None,
    state: Sequence[str] | None = None,
    provider: str | None = None,
    model: str | None = None,
    source: str | None = None,
    include_usage: bool = True,
    include_delegation_rows: bool = False,
    order: str = "desc",
    limit: int | None = None,
    cursor: str | None = None,
    tmp_root: str | os.PathLike[str] | None = None,
    read_at: int | None = None,
) -> dict[str, Any]:
    """Historical agent inventory from the permitted ``sessions`` tables."""
    signal = SIGNALS["agents"]
    conf = cfg or SessionsCfg()
    now = float(read_at if read_at is not None else time.time())
    local_host = (platform.node() or "localhost")[:64]
    redact = _Redactor(_extra_patterns(redaction))
    carried: tuple[float | None, int] = (None, -1)
    try:
        scope = _scope_profiles(conf, profile, profiles)
        direction = _choice(order, ("asc", "desc"), param="order", default="desc")
        eff_limit, clamped = _positive_int(
            limit, param="limit", default=AGENT_DEFAULT_LIMIT, maximum=AGENT_MAX_LIMIT
        )
        states = _state_filter(state)
        # §6.6.3 gives ``fleet_agents`` no ``period`` parameter: the window is
        # ``since``/``until`` over effective activity, defaulting to 30 days on the
        # collector clock (``AGENT_DEFAULT_PERIOD``, config-gated pending approval).
        # The resolved pair is still echoed in the ``period`` block.
        default_label = AGENT_DEFAULT_PERIOD if since is None and until is None else None
        label, t_from, t_to, _ = _resolve_period(
            default_label, since, until, now=now, tz=_tz_for(until)
        )
        filters = {
            "profiles": sorted(scope),
            "provider": provider,
            "model": model,
            "source": source,
            "state": sorted(states) if states else None,
            "include_usage": bool(include_usage),
            "include_delegation_rows": bool(include_delegation_rows),
            "since": _raw_bound(since, param="since"),
            "until": _raw_bound(until, param="until"),
            "label": label,
        }
        fingerprint = _fingerprint(filters)
        anchor: Any = None
        if cursor is not None:
            anchor, carried = _decode_cursor(
                cursor, kind="agents", order=direction, fingerprint=fingerprint, group_by=None
            )
            label, t_from, t_to, _ = _resolve_period(
                default_label,
                since,
                until,
                now=carried[0] if carried[0] is not None else now,
                tz=_tz_for(until),
            )
        if anchor is not None:
            anchor = _agent_anchor(anchor)
    except _BadRequest as exc:
        return _refusal(signal, exc, read_at=read_at)

    with _open_profiles(Path(home), scope, conf, tmp_root, signal, read_at) as (handles, failures):
        usage_by_profile: dict[str, list[_UsageRow]] = {}
        sessions_by_profile: dict[str, list[dict[str, Any]]] = {}
        usable: set[str] = set()
        for name, conn in handles.items():
            missing = _missing_columns(conn, "sessions", AGENT_SESSION_COLUMNS)
            if missing:
                failures.append(
                    _ProfileFailure(
                        profile=name,
                        code="E_SCHEMA_MISMATCH",
                        state="unknown",
                        reason="sessions is missing column(s): " + ", ".join(missing),
                    )
                )
                continue
            try:
                sessions_by_profile[name] = _load_sessions(conn)
                if (
                    include_usage
                    and columns_of(conn, "session_model_usage")
                    and not _missing_columns(conn, "session_model_usage", USAGE_TABLE_COLUMNS)
                ):
                    usage_by_profile[name] = _load_usage_rows(conn, name)
            except sqlite3.Error as exc:
                failures.append(
                    _ProfileFailure(
                        profile=name, code="E_PARSE", state="unknown", reason=f"query failed: {exc}"
                    )
                )
                continue
            usable.add(name)
        if not usable and failures:
            first = failures[0]
            return _error_envelope(
                signal,
                first.state,
                first.code,
                "; ".join(f"{f.profile}: {f.reason}" for f in failures),
                str(Path(home)),
                read_at,
            )
        revision = sum(
            _revision_for(conn, usage=include_usage)
            for name, conn in handles.items()
            if name in usable
        )
        if cursor is not None:
            try:
                _check_revision(revision, carried, t_to)
            except _BadRequest as exc:
                return _refusal(signal, exc, read_at=read_at)

        candidates: list[tuple[dict[str, Any], str]] = []
        for name, rows in sessions_by_profile.items():
            for session in rows:
                activity = _effective_activity(session)
                if not _in_window(activity, t_from, t_to):
                    continue
                if provider is not None and str(session.get("billing_provider") or "") != provider:
                    continue
                if model is not None and str(session.get("model") or "") != model:
                    continue
                if source is not None and str(session.get("source") or "") != source:
                    continue
                lifecycle, _ = _lifecycle(session, now=now)
                if states and lifecycle not in states:
                    continue
                candidates.append((session, name))

        def sort_key(item: tuple[dict[str, Any], str]) -> tuple[float, str]:
            activity = _effective_activity(item[0])
            return (float("-inf") if activity is None else activity, str(item[0].get("id")))

        candidates.sort(key=sort_key, reverse=direction == "desc")
        if anchor is not None:
            candidates = [
                item for item in candidates if _after_agent(sort_key(item), anchor, direction)
            ]
        probe = candidates[: eff_limit + 1]
        has_more = len(probe) > eff_limit
        delivered = probe[:eff_limit]

        page_ids_by_profile: dict[str, set[str]] = {}
        for session, name in delivered:
            page_ids_by_profile.setdefault(name, set()).add(str(session.get("id")))

        usage_index: dict[tuple[str, str], list[_UsageRow]] = {}
        for name, ids in page_ids_by_profile.items():
            for row in usage_by_profile.get(name, ()):
                if not row.task and row.session_id in ids:
                    usage_index.setdefault((name, row.session_id), []).append(row)

        delegation_index: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
        has_delegations: dict[str, bool] = {}
        if include_usage:
            for name, ids in page_ids_by_profile.items():
                page_conn = handles.get(name)
                if page_conn is None:
                    continue
                has_delegations[name] = bool(columns_of(page_conn, "async_delegations"))
                if not has_delegations[name]:
                    continue
                for sid, found in _load_delegations(page_conn, sorted(ids)).items():
                    delegation_index[(name, sid)] = found

        rows = [
            _agent_row(
                session,
                profile=name,
                node=local_host,
                now=now,
                usage=usage_index.get((name, str(session.get("id")))),
                delegations=(
                    delegation_index.get((name, str(session.get("id"))), [])
                    if has_delegations.get(name)
                    else None
                ),
                include_usage=include_usage,
                redact=redact,
            )
            for session, name in delivered
        ]
        value: dict[str, Any] = {
            "period": _period_block(label, t_from, t_to, None),
            # §6.6.9: the filter echo is caller input and passes the same redactor as the
            # ``fleet_usage`` echo (a credential-shaped ``provider`` argument must not be
            # reflected back in cleartext).
            "filters": _redacted_filters(
                {
                    **filters,
                    "order": direction,
                },
                redact,
            ),
            "agents": rows,
            "pagination": {
                "limit": eff_limit,
                "limit_requested": limit
                if isinstance(limit, int) and not isinstance(limit, bool)
                else None,
                "clamped": clamped,
                "order": direction,
                "count": len(rows),
                "has_more": has_more,
                "truncated": False,
                "next_cursor": None,
                "revision": revision,
            },
        }
        trimmed = False
        budget = _budget(conf)
        while _payload_size(value) > budget and len(value["agents"]) > 1:
            value["agents"].pop()
            trimmed = True
            has_more = True
        if value["agents"]:
            last_session, _ = delivered[len(value["agents"]) - 1]
            value["pagination"]["count"] = len(value["agents"])
            value["pagination"]["has_more"] = has_more
            value["pagination"]["truncated"] = trimmed
            if has_more:
                value["pagination"]["next_cursor"] = _encode_cursor(
                    kind="agents",
                    anchor=_agent_anchor_of(last_session),
                    order=direction,
                    fingerprint=fingerprint,
                    group_by=None,
                    until=t_to,
                    revision=revision,
                )
        elif trimmed:
            value["pagination"]["count"] = 0
            value["pagination"]["has_more"] = False
            value["pagination"]["truncated"] = True

        synthetic_count = 0
        synthetic_omitted = 0
        session_rows_on_page = len(value["agents"])
        if include_delegation_rows and delegation_index:
            synthetic_rows: list[dict[str, Any]] = []
            for (name, parent_id), items in sorted(delegation_index.items()):
                synthetic_rows.extend(
                    _delegation_agent_rows(name, local_host, parent_id, items, redact)
                )
            if synthetic_rows:
                value["agents"].extend(synthetic_rows)
                synthetic_count = len(synthetic_rows)
                # §6.6.2 rule 8: synthetic rows live in the same ``agents`` array as the
                # session page, so they are counted against the byte budget too. The
                # accounting keys are part of the payload, so they are written before the
                # size check and updated as rows are dropped, tail-first (synthetic rows
                # are appended last). A dropped synthetic row has no session cursor anchor,
                # so ``has_more`` is not fabricated; ``truncated`` + the omission count
                # carry the disclosure instead of a silent over-budget response.
                value["pagination"]["count"] = len(value["agents"])
                value["pagination"]["synthetic_rows"] = synthetic_count
                value["pagination"]["synthetic_rows_omitted"] = 0
                while _payload_size(value) > budget and len(value["agents"]) > session_rows_on_page:
                    value["agents"].pop()
                    trimmed = True
                    synthetic_count -= 1
                    synthetic_omitted += 1
                    value["pagination"]["count"] = len(value["agents"])
                    value["pagination"]["synthetic_rows"] = synthetic_count
                    value["pagination"]["synthetic_rows_omitted"] = synthetic_omitted
                if synthetic_omitted:
                    value["pagination"]["truncated"] = True

        if failures:
            return _ok_envelope(
                signal,
                value,
                read_at,
                source=str(Path(home)),
                reason="; ".join(f"{f.profile}: {f.reason}" for f in failures),
                excluded=len(failures),
            )
        if not delivered and not synthetic_count:
            return _ok_envelope(signal, value, read_at, source=str(Path(home)), state="empty")
        if trimmed:
            return _ok_envelope(
                signal,
                value,
                read_at,
                source=str(Path(home)),
                code="E_AGENT_LIMIT_TRUNCATED",
                reason=f"response trimmed to {budget} bytes",
            )
        return _ok_envelope(signal, value, read_at, source=str(Path(home)))


def _state_filter(state: Any) -> set[str]:
    if state is None:
        return set()
    if isinstance(state, str):
        values = [part.strip() for part in state.split(",") if part.strip()]
    elif isinstance(state, Iterable):
        values = [str(part) for part in state]
    else:
        raise _BadRequest("state must be a list of lifecycle labels")
    unknown = sorted(set(values) - set(AGENT_STATES))
    if unknown:
        raise _BadRequest(f"state labels not in {AGENT_STATES}: {', '.join(unknown)}")
    return set(values)


def _agent_anchor_of(session: Mapping[str, Any]) -> list[Any]:
    activity = _effective_activity(session)
    return [activity, str(session.get("id"))]


def _agent_anchor(raw: Any) -> tuple[float | None, str]:
    if not isinstance(raw, list) or len(raw) != 2:
        raise _BadRequest("cursor anchor is not an agent key", code="E_CURSOR_INVALID")
    activity, session_id = raw
    if activity is not None and (
        isinstance(activity, bool) or not isinstance(activity, (int, float))
    ):
        raise _BadRequest("cursor anchor has a non-numeric activity", code="E_CURSOR_INVALID")
    if not isinstance(session_id, str) or not session_id:
        raise _BadRequest("cursor anchor has a non-string session id", code="E_CURSOR_INVALID")
    return (None if activity is None else float(activity), session_id)


def _after_agent(key: tuple[float, str], anchor: tuple[float | None, str], direction: str) -> bool:
    anchor_key = (float("-inf") if anchor[0] is None else anchor[0], anchor[1])
    return key > anchor_key if direction == "asc" else key < anchor_key


# --- envelopes ------------------------------------------------------------------------


def _refusal(signal: str, exc: _BadRequest, *, read_at: int | None) -> dict[str, Any]:
    """Map a caller-side fault onto its §3.3 state.

    A profile outside ``sessions.allow_profiles`` is refused as ``E_NOT_FOUND`` and may
    only be reported as ``unreachable`` — the same envelope a profile that is not present
    gets (QA-001: denial must not be observable as a distinct code). Every other refusal
    here is a malformed request (``E_PARSE`` / ``E_CURSOR_INVALID``), which §3.3 pairs
    with ``unknown``.
    """
    state = "unreachable" if exc.code == "E_NOT_FOUND" else "unknown"
    return _error_envelope(signal, state, exc.code, exc.reason, "", read_at)


def _ok_envelope(
    signal: str,
    value: dict[str, Any],
    read_at: int | None,
    *,
    source: str,
    state: str = "ok",
    code: str | None = None,
    reason: str = "",
    excluded: int = 0,
) -> dict[str, Any]:
    return envelope(
        signal,
        value,
        state=state,
        source=source,
        reason=reason,
        code=code,
        read_at=read_at,
        excluded_sources=excluded,
    )


def _error_envelope(
    signal: str,
    state: str,
    code: str,
    reason: str,
    source: str,
    read_at: int | None,
    value: Any = None,
    *,
    read_tmp: Any = None,
) -> dict[str, Any]:
    return envelope(
        signal, value, state=state, source=source, reason=reason, code=code, read_at=read_at
    )
