"""Read-only session-history queries (DESIGN §5.9, M3a).

Every string that comes out of a ``state.db`` — session titles, message bodies, tool
arguments — is **untrusted data**. This module treats it as opaque text: it is
redacted and length-capped, never parsed for meaning, and nothing in it is ever
executed or followed as an instruction. The MCP surface that wraps these functions
(M3b) inherits the same rule.

Constraints enforced here:

* **allowlist first** — a profile outside ``sessions.allow_profiles`` is refused with
  ``E_NOT_FOUND`` (indistinguishable from a profile that is not there) before any path is
  resolved or any file is opened;
* **bounded SQL only** — the session list is an indexed keyset scan on
  ``idx_sessions_effective_activity``, message pages are ``(session_id, id)``-indexed
  keyset scans, search rides the FTS5 index; there is no ``SELECT *`` and no
  full-table read of ``messages``;
* **opaque keyset cursors** — base64url JSON ``{v,k,p,s,a,d,f,q}`` carrying kind,
  profile, session, anchor, direction, filter fingerprint and query, so a cursor from
  another scope fails loudly with ``E_CURSOR_INVALID`` instead of silently
  repositioning; a deleted (or, for messages, compacted-away) anchor row is the same
  error;
* **visibility (§5.9 rule 3)** — ``system_prompt``, ``model_config``, ``origin_json``,
  ``cwd`` and ``git_*`` are never selected; tool-role result bodies are withheld unless
  explicitly requested; tool calls are reduced to name/id/bounded-args summaries and
  ``absorbed_message_uids`` becomes a boolean.

Pagination contract: every page fetches ``limit + 1`` rows and reports ``has_more`` /
``next_cursor`` anchored at the **last delivered** row, so a concurrent append can
never duplicate or skip a row in ``asc`` order. ``truncated`` is true when the page was
cut short by the response byte budget, by a limit clamp, or (implicitly) when
``has_more`` is true.

This module is core: it has no argparse or MCP imports, so the CLI group and the M4 MCP
tools both call the same facade functions.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import math
import os
import re
import sqlite3
import tempfile
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Final

from . import envelope
from .config import SessionsCfg, is_valid_profile_name
from .redact import REDACTED, redact_text
from .sqlite_ro import SqliteRead, columns_of, read_db

__all__ = [
    "SessionsApi",
    "session_messages",
    "session_relations",
    "session_search",
    "sessions_list",
]

#: Signal names, one per tool row of DESIGN §6.3.
SIGNALS: Final[dict[str, str]] = {
    "list": "sessions.list",
    "messages": "sessions.messages",
    "search": "sessions.search",
    "relations": "sessions.relations",
}

CURSOR_VERSION: Final = 1

#: Hard ceiling on the response byte budget (DESIGN §5.9 rule 1: bounded responses).
MAX_RESPONSE_BUDGET: Final = 262_144

#: Tool selectors accepted by ``tools?`` (DESIGN §6.3).
TOOL_SELECTORS: Final = ("calls", "results", "errors")

#: FM-44: hard per-chunk ceiling for ``content_limit`` on session-message continuation.
#: This is the *per-chunk* cap that makes the stored range retrievable in pieces; the
#: default listing is untouched and still shows ``sessions.max_message_chars`` per row.
CONTENT_CHUNK_MAX: Final = 4000

#: FM-44: outcome when a continuation row's own metadata leaves no room for even one
#: code point inside ``response_budget_bytes``. The read succeeded and the row is real,
#: but returning an empty chunk with ``has_more_content=True`` would make a client that
#: follows ``next_content_offset`` re-request the same offset forever; this code is the
#: explicit budget outcome that tells it to change the budget instead (review F1).
CONTENT_BUDGET_EXHAUSTED_CODE: Final = "E_CONTENT_BUDGET_TRUNCATED"

#: FM-44: length of the integrity token (a truncated SHA-256 hex prefix).
CONTENT_TOKEN_CHARS: Final = 16

#: FM-44: domain-separation tag hashed in front of the token basis. The basis is the
#: publishable representation — the fully-redacted, post-authorization string the chunks
#: are sliced from — never the raw stored row. Two rows whose only difference is hidden
#: by redaction therefore share one token, and a future representation/format change can
#: move to a new tag instead of silently colliding with the old domain.
CONTENT_TOKEN_DOMAIN: Final = "fm44-redacted-v1"

#: Per-list cap for the recorded relation tables; oversized lists set ``truncated``.
RELATION_LIMIT: Final = 100

#: Longest accepted search expression (FTS syntax is unbounded; we are not).
MAX_QUERY_CHARS: Final = 200

#: Columns the session surface is allowed to see. Everything else in ``sessions``
#: (``system_prompt``, ``model_config``, ``origin_json``, ``cwd``, ``git_*``) is
#: deliberately absent and must never be added here.
SESSION_COLUMNS: Final = (
    "id",
    "parent_session_id",
    "profile_name",
    "source",
    "started_at",
    "last_activity_at",
    "message_count",
    "tool_call_count",
    "title",
    "model",
    "archived",
    "hidden",
    "pinned",
    "transcript_revision",
)

#: Same rule for messages: no ``system_prompt``/``model_config``/``origin_json``/``cwd``.
MESSAGE_COLUMNS: Final = (
    "id",
    "session_id",
    "role",
    "content",
    "tool_call_id",
    "tool_calls",
    "tool_name",
    "timestamp",
    "active",
    "compacted",
    "_compressed_summary",
    "message_uid",
    "absorbed_message_uids",
    "display_order",
)

_SESSION_SELECT: Final = "SELECT " + ", ".join(SESSION_COLUMNS) + " FROM sessions"
_MESSAGE_SELECT: Final = "SELECT " + ", ".join(MESSAGE_COLUMNS) + " FROM messages"

#: FTS5 operators are syntax, not searchable words, when a query is re-quoted.
_FTS_OPERATORS: Final = frozenset({"AND", "OR", "NOT", "NEAR"})
_TOKEN_SPLIT_RE: Final = re.compile(r"[^\s\"'()*:^\-]+")

_CURSOR_KEYS: Final = frozenset({"v", "k", "p", "s", "a", "d", "f", "q", "w"})
_DURATION_RE: Final = re.compile(r"\A(\d{1,9})([hdwm])\Z")
_UNIT_SECONDS: Final = {"h": 3600, "d": 86400, "w": 604800, "m": 2592000}
_WS_RE: Final = re.compile(r"\s+")


class _BadRequest(Exception):
    """A caller-side request fault; carries the envelope code to report it with."""

    def __init__(self, reason: str, code: str = "E_PARSE") -> None:
        super().__init__(reason)
        self.reason = reason
        self.code = code


class _Redactor:
    """Built-in credential redaction plus configured extra patterns."""

    def __init__(self, extra: Sequence[str] = ()) -> None:
        self._extra: list[re.Pattern[str]] = []
        for pattern in extra:
            try:
                self._extra.append(re.compile(pattern))
            except re.error:
                # A bad pattern is a config defect surfaced by config validation; it
                # must never disable the built-in redaction below.
                continue

    def __call__(self, text: str) -> str:
        out = redact_text(text)
        for pattern in self._extra:
            out = pattern.sub(REDACTED, out)
        return out


@dataclass(frozen=True)
class SessionsApi:
    """Facade bound to one HERMES home, so M3b/plugin callers do not repeat scope."""

    home: Path
    cfg: SessionsCfg
    redaction: Any = None
    tmp_root: Path | None = None

    def list(self, profile: str, **kwargs: Any) -> dict[str, Any]:
        return sessions_list(
            self.home,
            profile,
            cfg=self.cfg,
            redaction=self.redaction,
            tmp_root=self.tmp_root,
            **kwargs,
        )

    def messages(self, profile: str, session: str, **kwargs: Any) -> dict[str, Any]:
        return session_messages(
            self.home,
            profile,
            session,
            cfg=self.cfg,
            redaction=self.redaction,
            tmp_root=self.tmp_root,
            **kwargs,
        )

    def search(self, profile: str, query: str, **kwargs: Any) -> dict[str, Any]:
        return session_search(
            self.home,
            profile,
            query,
            cfg=self.cfg,
            redaction=self.redaction,
            tmp_root=self.tmp_root,
            **kwargs,
        )

    def relations(self, profile: str, session: str) -> dict[str, Any]:
        return session_relations(
            self.home,
            profile,
            session,
            cfg=self.cfg,
            redaction=self.redaction,
            tmp_root=self.tmp_root,
        )


# --- public surface -----------------------------------------------------------------


def sessions_list(
    home: str | os.PathLike[str],
    profile: str,
    *,
    cfg: SessionsCfg | None = None,
    redaction: Any = None,
    limit: int | None = None,
    cursor: str | None = None,
    order: str = "desc",
    since: str | int | float | None = None,
    until: str | int | float | None = None,
    include_archived: bool = False,
    tmp_root: str | os.PathLike[str] | None = None,
    read_at: int | None = None,
) -> dict[str, Any]:
    """List a profile's sessions newest-activity-first (§5.9 rules 1, 2, 4, 5)."""
    signal = SIGNALS["list"]
    conf = cfg or SessionsCfg()
    now = float(read_at if read_at is not None else time.time())
    if not _profile_allowed(profile, conf):
        return _forbidden(signal, read_at)
    try:
        direction, eff_limit, clamped = _page_params(conf, limit, order)
        filters = {
            "kind": "sessions",
            "order": direction,
            "include_archived": bool(include_archived),
            "since": _raw_bound(since, param="since"),
            "until": _raw_bound(until, param="until"),
        }
        fingerprint = _fingerprint(filters)
        anchor, window = (
            _decode_cursor(
                cursor,
                kind="sessions",
                profile=profile,
                session=None,
                order=direction,
                fingerprint=fingerprint,
                query=None,
            )
            if cursor is not None
            else (None, None)
        )
        if window is None:
            t_from = _parse_bound(since, now=now, param="since")
            t_to = _parse_bound(until, now=now, param="until")
            _check_window(t_from, t_to)
        else:
            t_from, t_to = window
    except _BadRequest as exc:
        return _request_error(signal, exc, read_at=read_at)

    db_path = _profile_db(Path(home), profile)
    redact = _Redactor(_extra_patterns(redaction))
    with _open_state(db_path, conf, tmp_root, signal, read_at) as (read, failure):
        if failure is not None:
            return failure
        conn = read.conn
        assert conn is not None
        try:
            missing = _missing_columns(conn, "sessions", SESSION_COLUMNS)
            if missing:
                return _schema_error(signal, db_path, {"sessions": missing}, read_at)
            if anchor is not None and not _session_exists(conn, profile, anchor[-1]):
                raise _BadRequest(
                    "cursor anchor row no longer exists in this profile's sessions",
                    code="E_CURSOR_INVALID",
                )
            rows = _sessions_rows(
                conn, profile, t_from, t_to, include_archived, direction, anchor, eff_limit
            )
            revision = _sessions_revision(conn)
        except _BadRequest as exc:
            return _request_error(signal, exc, read_at=read_at)
        except sqlite3.Error as exc:
            return _query_error(signal, db_path, exc, read_at)

    items = [(_session_row(row, redact), anchor) for row, anchor in rows]
    value: dict[str, Any] = {
        "profile": profile,
        "limit": eff_limit,
        "limit_requested": limit,
        "order": direction,
        "revision": revision,
        "filters": {
            "since": _iso(t_from),
            "until": _iso(t_to),
            "include_archived": bool(include_archived),
        },
        "sessions": [],
    }
    return _envelope_with_page(
        signal,
        db_path,
        read_at,
        value,
        "sessions",
        items,
        eff_limit,
        clamped,
        conf,
        lambda a: _encode_cursor(
            kind="sessions",
            profile=profile,
            session=None,
            anchor=a,
            order=direction,
            fingerprint=fingerprint,
            query=None,
            window=(t_from, t_to),
        ),
    )


def session_messages(
    home: str | os.PathLike[str],
    profile: str,
    session: str,
    *,
    cfg: SessionsCfg | None = None,
    redaction: Any = None,
    limit: int | None = None,
    cursor: str | None = None,
    order: str = "asc",
    role: str | None = None,
    since: str | int | float | None = None,
    until: str | int | float | None = None,
    tools: str | Iterable[str] | None = None,
    include_tool_results: bool = False,
    include_inactive: bool = False,
    max_chars: int | None = None,
    message: int | None = None,
    content_offset: int | None = None,
    content_limit: int | None = None,
    content_token: str | None = None,
    tmp_root: str | os.PathLike[str] | None = None,
    read_at: int | None = None,
) -> dict[str, Any]:
    """Bounded page of one session's messages (§5.9 rules 1-3, 5, 7).

    Supplying ``message`` switches to FM-44 content continuation for that single stored
    message: the stored body is redacted in full and then sliced at code-point offsets,
    so the whole stored range is retrievable in per-chunk pieces. Without ``message``
    the response is the unchanged default listing, byte for byte. Continuation never
    applies row filters: ``role``, ``since``, ``until``, ``limit`` and ``max_chars``
    are rejected before the database is opened rather than silently ignored.
    """
    signal = SIGNALS["messages"]
    conf = cfg or SessionsCfg()
    now = float(read_at if read_at is not None else time.time())
    if not _profile_allowed(profile, conf):
        return _forbidden(signal, read_at)
    try:
        direction, eff_limit, clamped = _page_params(conf, limit, order)
        if not isinstance(session, str) or not session:
            raise _BadRequest("session is required")
        selectors = _tool_selectors(tools, include_tool_results)
        cap = _char_cap(conf, max_chars)
        continuation = _content_request(conf, message, content_offset, content_limit, content_token)
        if continuation is not None:
            # Fail closed: continuation is a single-body read, so row-page arguments are
            # ambiguous rather than merely redundant. Rejecting them here keeps the
            # decision before any database is opened, instead of silently ignoring a
            # filter the caller believed had been applied (review F9).
            conflicts = [
                name
                for name, value in (
                    ("role", role),
                    ("since", since),
                    ("until", until),
                    ("limit", limit),
                    ("max_chars", max_chars),
                )
                if value is not None
            ]
            if conflicts:
                raise _BadRequest(
                    "content continuation does not page or filter rows; "
                    f"{', '.join(conflicts)} cannot be combined with message"
                )
        if continuation is not None and cursor is not None:
            raise _BadRequest("cursor pages rows; use content_offset to continue a message body")
        norm_role = _optional_role(role)
        filters = {
            "kind": "messages",
            "order": direction,
            "session": session,
            "role": norm_role,
            "since": _raw_bound(since, param="since"),
            "until": _raw_bound(until, param="until"),
            "tools": sorted(selectors),
            "include_inactive": bool(include_inactive),
        }
        fingerprint = _fingerprint(filters)
        anchor, window = (
            _decode_cursor(
                cursor,
                kind="messages",
                profile=profile,
                session=session,
                order=direction,
                fingerprint=fingerprint,
                query=None,
            )
            if cursor is not None
            else (None, None)
        )
        if window is None:
            t_from = _parse_bound(since, now=now, param="since")
            t_to = _parse_bound(until, now=now, param="until")
            _check_window(t_from, t_to)
        else:
            t_from, t_to = window
    except _BadRequest as exc:
        return _request_error(signal, exc, read_at=read_at)

    db_path = _profile_db(Path(home), profile)
    redact = _Redactor(_extra_patterns(redaction))
    with _open_state(db_path, conf, tmp_root, signal, read_at) as (read, failure):
        if failure is not None:
            return failure
        conn = read.conn
        assert conn is not None
        try:
            missing = _missing_columns(conn, "messages", MESSAGE_COLUMNS)
            if missing:
                return _schema_error(signal, db_path, {"messages": missing}, read_at)
            if not _session_exists(conn, profile, session):
                return _not_found(signal, db_path, profile, session, read_at)
            if continuation is not None:
                target, offset, chunk_limit, expected_token = continuation
                row = _content_row(conn, profile, session, target, include_inactive)
                if row is None:
                    return _message_not_found(signal, db_path, session, target, read_at)
                return _content_document(
                    signal,
                    db_path,
                    profile,
                    session,
                    row,
                    offset,
                    chunk_limit,
                    expected_token,
                    selectors,
                    redact,
                    conf,
                    _messages_revision(conn, session),
                    read_at,
                )
            if anchor is not None and not _message_anchor_ok(
                conn, profile, session, anchor, include_inactive
            ):
                raise _BadRequest(
                    "cursor anchor row was deleted or compacted out of this page",
                    code="E_CURSOR_INVALID",
                )
            rows = _message_rows(
                conn,
                profile,
                session,
                direction,
                anchor,
                eff_limit,
                norm_role,
                t_from,
                t_to,
                include_inactive,
            )
            revision = _messages_revision(conn, session)
        except _BadRequest as exc:
            return _request_error(signal, exc, read_at=read_at)
        except sqlite3.Error as exc:
            return _query_error(signal, db_path, exc, read_at)

    items = [(_message_row(row, selectors, cap, redact), _message_anchor_of(row)) for row in rows]
    value: dict[str, Any] = {
        "profile": profile,
        "session": session,
        "limit": eff_limit,
        "limit_requested": limit,
        "order": direction,
        "revision": revision,
        "filters": {
            "role": norm_role,
            "since": _iso(t_from),
            "until": _iso(t_to),
            "tools": sorted(selectors),
            "include_inactive": bool(include_inactive),
            "max_chars": cap,
        },
        "messages": [],
    }
    return _envelope_with_page(
        signal,
        db_path,
        read_at,
        value,
        "messages",
        items,
        eff_limit,
        clamped,
        conf,
        lambda a: _encode_cursor(
            kind="messages",
            profile=profile,
            session=session,
            anchor=a,
            order=direction,
            fingerprint=fingerprint,
            query=None,
            window=(t_from, t_to),
        ),
    )


def session_search(
    home: str | os.PathLike[str],
    profile: str,
    query: str,
    *,
    cfg: SessionsCfg | None = None,
    redaction: Any = None,
    session: str | None = None,
    limit: int | None = None,
    cursor: str | None = None,
    order: str = "asc",
    role: str | None = None,
    since: str | int | float | None = None,
    until: str | int | float | None = None,
    tools: str | Iterable[str] | None = None,
    include_tool_results: bool = False,
    include_inactive: bool = False,
    max_chars: int | None = None,
    tmp_root: str | os.PathLike[str] | None = None,
    read_at: int | None = None,
) -> dict[str, Any]:
    """FTS5 keyword search inside one profile's history (§5.9 rule 2)."""
    signal = SIGNALS["search"]
    conf = cfg or SessionsCfg()
    now = float(read_at if read_at is not None else time.time())
    if not _profile_allowed(profile, conf):
        return _forbidden(signal, read_at)
    try:
        text = query.strip() if isinstance(query, str) else ""
        if not text:
            raise _BadRequest("query is required and must not be empty")
        if len(text) > MAX_QUERY_CHARS:
            raise _BadRequest(f"query is longer than {MAX_QUERY_CHARS} characters")
        direction, eff_limit, clamped = _page_params(conf, limit, order)
        selectors = _tool_selectors(tools, include_tool_results)
        cap = _char_cap(conf, max_chars)
        norm_role = _optional_role(role)
        scope = session if isinstance(session, str) and session else None
        filters = {
            "kind": "search",
            "order": direction,
            "session": scope,
            "query": text,
            "role": norm_role,
            "since": _raw_bound(since, param="since"),
            "until": _raw_bound(until, param="until"),
            "tools": sorted(selectors),
            "include_inactive": bool(include_inactive),
        }
        fingerprint = _fingerprint(filters)
        anchor, window = (
            _decode_cursor(
                cursor,
                kind="search",
                profile=profile,
                session=scope,
                order=direction,
                fingerprint=fingerprint,
                query=text,
            )
            if cursor is not None
            else (None, None)
        )
        if window is None:
            t_from = _parse_bound(since, now=now, param="since")
            t_to = _parse_bound(until, now=now, param="until")
            _check_window(t_from, t_to)
        else:
            t_from, t_to = window
    except _BadRequest as exc:
        return _request_error(signal, exc, read_at=read_at)

    db_path = _profile_db(Path(home), profile)
    redact = _Redactor(_extra_patterns(redaction))
    with _open_state(db_path, conf, tmp_root, signal, read_at) as (read, failure):
        if failure is not None:
            return failure
        conn = read.conn
        assert conn is not None
        try:
            missing = _missing_columns(conn, "messages", MESSAGE_COLUMNS)
            if missing:
                return _schema_error(signal, db_path, {"messages": missing}, read_at)
            engine, match = _search_engine(conn, text)
            if scope is not None and not _session_exists(conn, profile, scope):
                return _not_found(signal, db_path, profile, scope, read_at)
            if anchor is not None and not _search_anchor_ok(conn, profile, scope, anchor):
                raise _BadRequest(
                    "cursor anchor row was deleted or compacted out of this page",
                    code="E_CURSOR_INVALID",
                )
            rows = (
                _search_rows(
                    conn,
                    engine,
                    match,
                    profile,
                    scope,
                    direction,
                    anchor,
                    eff_limit,
                    norm_role,
                    t_from,
                    t_to,
                    include_inactive,
                    redact,
                )
                if match is not None
                else []
            )
            revision = _search_revision(conn, profile, scope)
        except _BadRequest as exc:
            return _request_error(signal, exc, read_at=read_at)
        except sqlite3.Error as exc:
            return _query_error(signal, db_path, exc, read_at)

    items = [(_message_row(row, selectors, cap, redact), _message_anchor_of(row)) for row in rows]
    value: dict[str, Any] = {
        "profile": profile,
        "session": scope,
        "query": text,
        "engine": engine,
        "limit": eff_limit,
        "limit_requested": limit,
        "order": direction,
        "revision": revision,
        "filters": {
            "role": norm_role,
            "since": _iso(t_from),
            "until": _iso(t_to),
            "tools": sorted(selectors),
            "include_inactive": bool(include_inactive),
            "max_chars": cap,
        },
        "messages": [],
    }
    return _envelope_with_page(
        signal,
        db_path,
        read_at,
        value,
        "messages",
        items,
        eff_limit,
        clamped,
        conf,
        lambda a: _encode_cursor(
            kind="search",
            profile=profile,
            session=scope,
            anchor=a,
            order=direction,
            fingerprint=fingerprint,
            query=text,
            window=(t_from, t_to),
        ),
    )


def session_relations(
    home: str | os.PathLike[str],
    profile: str,
    session: str,
    *,
    cfg: SessionsCfg | None = None,
    redaction: Any = None,
    tmp_root: str | os.PathLike[str] | None = None,
    read_at: int | None = None,
) -> dict[str, Any]:
    """Recorded-only relations for one session (§5.9 rule 3).

    Only links that exist in storage are reported — ``sessions.parent_session_id``,
    ``async_delegations.parent_session_id``/``origin_session_id``,
    ``resumable_subagents.record_json.session_id`` and ``worker_executions.session_id``.
    No time-window or title heuristic is ever used to guess a relation.
    """
    signal = SIGNALS["relations"]
    conf = cfg or SessionsCfg()
    if not _profile_allowed(profile, conf):
        return _forbidden(signal, read_at)
    try:
        if not isinstance(session, str) or not session:
            raise _BadRequest("session is required")
    except _BadRequest as exc:
        return _request_error(signal, exc, read_at=read_at)

    db_path = _profile_db(Path(home), profile)
    redact = _Redactor(_extra_patterns(redaction))
    with _open_state(db_path, conf, tmp_root, signal, read_at) as (read, failure):
        if failure is not None:
            return failure
        conn = read.conn
        assert conn is not None
        try:
            missing = _missing_columns(conn, "sessions", SESSION_COLUMNS)
            if missing:
                return _schema_error(signal, db_path, {"sessions": missing}, read_at)
            head = conn.execute(
                _SESSION_SELECT + " WHERE id = ? AND profile_name = ?", (session, profile)
            ).fetchone()
            if head is None:
                return _not_found(signal, db_path, profile, session, read_at)
            parent = None
            parent_id = head[SESSION_COLUMNS.index("parent_session_id")]
            if isinstance(parent_id, str) and parent_id:
                parent_row = conn.execute(
                    _SESSION_SELECT + " WHERE id = ? AND profile_name = ?",
                    (parent_id, profile),
                ).fetchone()
                if parent_row is not None:
                    parent = _session_row(parent_row, redact)
            children = [
                _session_row(row, redact)
                for row in conn.execute(
                    _SESSION_SELECT + " WHERE parent_session_id = ? AND profile_name = ?"
                    " ORDER BY COALESCE(last_activity_at, started_at) DESC, id DESC LIMIT ?",
                    (session, profile, RELATION_LIMIT + 1),
                ).fetchall()
            ]
            sources: dict[str, str] = {"sessions": "ok"}
            delegations, sources["async_delegations"] = _relation_rows(
                conn,
                "async_delegations",
                (
                    "delegation_id",
                    "parent_session_id",
                    "origin_session_id",
                    "state",
                    "dispatched_at",
                    "completed_at",
                    "updated_at",
                    "delivery_state",
                ),
                (
                    "delegation_id",
                    "state",
                    "dispatched_at",
                    "completed_at",
                    "updated_at",
                    "delivery_state",
                ),
                "SELECT delegation_id, state, dispatched_at, completed_at, updated_at,"
                " delivery_state FROM async_delegations"
                " WHERE parent_session_id = ? OR origin_session_id = ?"
                " ORDER BY COALESCE(dispatched_at, updated_at) DESC, delegation_id DESC LIMIT ?",
                (session, session, RELATION_LIMIT + 1),
                redact,
            )
            subagents, sources["resumable_subagents"] = _relation_rows(
                conn,
                "resumable_subagents",
                (
                    "subagent_id",
                    "state",
                    "stop_cause",
                    "created_at",
                    "updated_at",
                    "pinned",
                    "record_json",
                ),
                ("subagent_id", "state", "stop_cause", "created_at", "updated_at", "pinned"),
                "SELECT subagent_id, state, stop_cause, created_at, updated_at, pinned"
                " FROM resumable_subagents"
                " WHERE json_valid(record_json)"
                " AND json_extract(record_json, '$.session_id') = ?"
                " ORDER BY created_at DESC, subagent_id DESC LIMIT ?",
                (session, RELATION_LIMIT + 1),
                redact,
            )
            workers, sources["worker_executions"] = _relation_rows(
                conn,
                "worker_executions",
                ("execution_id", "session_id", "kind", "status", "generation"),
                ("execution_id", "kind", "status", "generation"),
                "SELECT execution_id, kind, status, generation FROM worker_executions"
                " WHERE session_id = ? ORDER BY execution_id DESC LIMIT ?",
                (session, RELATION_LIMIT + 1),
                redact,
            )
            revision = _messages_revision(conn, session)
        except sqlite3.Error as exc:
            return _query_error(signal, db_path, exc, read_at)

    truncated = any(
        len(items) > RELATION_LIMIT for items in (children, delegations, subagents, workers)
    )
    value: dict[str, Any] = {
        "profile": profile,
        "session": _session_row(head, redact),
        "parent": parent,
        "children": children[:RELATION_LIMIT],
        "delegations": delegations[:RELATION_LIMIT],
        "subagents": subagents[:RELATION_LIMIT],
        "workers": workers[:RELATION_LIMIT],
        "sources": sources,
        "counts": {
            "children": min(len(children), RELATION_LIMIT),
            "delegations": min(len(delegations), RELATION_LIMIT),
            "subagents": min(len(subagents), RELATION_LIMIT),
            "workers": min(len(workers), RELATION_LIMIT),
        },
        "truncated": truncated,
        "revision": revision,
    }
    return _ok(signal, db_path, value, read_at=read_at)


# --- scope, open, schema ------------------------------------------------------------


def _profile_allowed(profile: Any, cfg: SessionsCfg) -> bool:
    """Allowlist check; runs before any path is resolved (§5.9 rule 4)."""
    if not isinstance(profile, str) or not profile:
        return False
    if not is_valid_profile_name(profile):
        return False
    return profile in cfg.allow_profiles


def _profile_db(home: Path, profile: str) -> Path:
    """Resolve the profile's ``state.db`` (``default`` is the home-level database)."""
    home = home.expanduser()
    if profile == "default":
        return home / "state.db"
    return home / "profiles" / profile / "state.db"


class _Open:
    """Context manager yielding ``(SqliteRead, failure_envelope | None)``."""

    def __init__(
        self,
        db_path: Path,
        cfg: SessionsCfg,
        tmp_root: str | os.PathLike[str] | None,
        signal: str,
        read_at: int | None,
    ) -> None:
        self._db_path = db_path
        self._cfg = cfg
        self._tmp_root = Path(tmp_root) if tmp_root is not None else _default_tmp_root()
        self._signal = signal
        self._read_at = read_at
        self._read: SqliteRead | None = None

    def __enter__(self) -> tuple[SqliteRead, dict[str, Any] | None]:
        read = read_db(self._db_path, tmp_root=self._tmp_root)
        if not read.ok or read.conn is None:
            failure = _error(
                self._signal,
                read.state,
                read.code,
                read.reason,
                str(self._db_path),
                self._read_at,
            )
            read.close()
            return read, failure
        self._read = read
        try:
            # Defence in depth over sqlite_ro's tier ladder: even a copy-tier handle
            # (which is read-write by construction) may not write.
            read.conn.execute("PRAGMA query_only = 1")
            read.conn.execute("PRAGMA busy_timeout = 1000")
        except sqlite3.Error as exc:
            read.close()
            return read, _error(
                self._signal,
                "unknown",
                "E_PARSE",
                f"query_only could not be enforced: {exc}",
                str(self._db_path),
                self._read_at,
            )
        return read, None

    def __exit__(self, *exc_info: object) -> None:
        if self._read is not None:
            self._read.close()


def _open_state(
    db_path: Path,
    cfg: SessionsCfg,
    tmp_root: str | os.PathLike[str] | None,
    signal: str,
    read_at: int | None,
) -> _Open:
    return _Open(db_path, cfg, tmp_root, signal, read_at)


def _default_tmp_root() -> Path:
    return Path(tempfile.gettempdir()) / "hermes-fleetwatch-sessions"


def _missing_columns(conn: sqlite3.Connection, table: str, required: Sequence[str]) -> list[str]:
    """Schema-drift guard: the columns we are about to name must all exist."""
    present = set(columns_of(conn, table))
    if not present:
        return list(required)
    return [name for name in required if name not in present]


def _table_columns(conn: sqlite3.Connection, table: str, required: Sequence[str]) -> bool:
    present = set(columns_of(conn, table))
    return bool(present) and all(name in present for name in required)


# --- query helpers ------------------------------------------------------------------


def _sessions_rows(
    conn: sqlite3.Connection,
    profile: str,
    t_from: float | None,
    t_to: float | None,
    include_archived: bool,
    direction: str,
    anchor: Any,
    limit: int,
) -> list[tuple[Sequence[Any], Any]]:
    where = ["profile_name = ?"]
    params: list[Any] = [profile]
    if not include_archived:
        where.append("COALESCE(archived, 0) = 0")
    if t_from is not None:
        where.append("COALESCE(last_activity_at, started_at) >= ?")
        params.append(t_from)
    if t_to is not None:
        where.append("COALESCE(last_activity_at, started_at) <= ?")
        params.append(t_to)
    if anchor is not None:
        activity, session_id = _session_anchor(anchor)
        if direction == "asc":
            where.append(
                "(COALESCE(last_activity_at, started_at) > ?"
                " OR (COALESCE(last_activity_at, started_at) = ? AND id > ?))"
            )
        else:
            where.append(
                "(COALESCE(last_activity_at, started_at) < ?"
                " OR (COALESCE(last_activity_at, started_at) = ? AND id < ?))"
            )
        params.extend([activity, activity, session_id])
    sql = (
        _SESSION_SELECT
        + " WHERE "
        + " AND ".join(where)
        + f" ORDER BY COALESCE(last_activity_at, started_at) {direction.upper()},"
        + f" id {direction.upper()} LIMIT ?"
    )
    params.append(limit + 1)
    return [(row, _session_anchor_of(row)) for row in conn.execute(sql, params).fetchall()]


def _message_rows(
    conn: sqlite3.Connection,
    profile: str,
    session: str,
    direction: str,
    anchor: Any,
    limit: int,
    role: str | None,
    t_from: float | None,
    t_to: float | None,
    include_inactive: bool,
) -> list[Any]:
    where = ["session_id = ?"]
    params: list[Any] = [session]
    if not include_inactive:
        where.append("COALESCE(active, 1) = 1")
    if role is not None:
        where.append("role = ?")
        params.append(role)
    if t_from is not None:
        where.append("timestamp >= ?")
        params.append(t_from)
    if t_to is not None:
        where.append("timestamp <= ?")
        params.append(t_to)
    if anchor is not None:
        op = ">" if direction == "asc" else "<"
        where.append(f"id {op} ?")
        params.append(int(anchor))
    sql = (
        _MESSAGE_SELECT
        + " WHERE "
        + " AND ".join(where)
        + f" ORDER BY id {direction.upper()} LIMIT ?"
    )
    params.append(limit + 1)
    return conn.execute(sql, params).fetchall()


def _search_engine(conn: sqlite3.Connection, user_query: str) -> tuple[str, str | None]:
    """Pick an FTS5 table and return ``(engine, safe_match_expression)``.

    The caller's text is passed through untouched first — FTS5 syntax (``AND``,
    ``NEAR``, prefixes, column filters) is a feature. Only when SQLite rejects the
    expression is it rebuilt from quoted literal tokens, so ``a AND "unterminated``
    becomes a search for the words instead of an ``unterminated string`` error. A
    query with no searchable token at all yields ``(table, None)``: an empty hit set,
    never an error.
    """
    if columns_of(conn, "messages_fts"):
        table = "messages_fts"
    elif columns_of(conn, "messages_fts_trigram"):
        table = "messages_fts_trigram"
    else:
        raise _BadRequest(
            "no FTS5 index (messages_fts / messages_fts_trigram) in this database",
            code="E_SCHEMA_MISMATCH",
        )
    if _match_is_valid(conn, table, user_query):
        return table, user_query
    tokens = [
        tok for tok in _TOKEN_SPLIT_RE.findall(user_query) if tok.upper() not in _FTS_OPERATORS
    ]
    if not tokens:
        return table, None
    quoted = " AND ".join('"' + tok.replace('"', "") + '"' for tok in tokens)
    if _match_is_valid(conn, table, quoted):
        return table, quoted
    return table, None


def _match_is_valid(conn: sqlite3.Connection, table: str, expression: str) -> bool:
    """True when FTS5 accepts ``expression`` (``table`` comes from a fixed whitelist)."""
    try:
        conn.execute(
            f"SELECT 1 FROM {table} WHERE {table} MATCH ? LIMIT 1", (expression,)
        ).fetchone()
    except sqlite3.OperationalError:
        return False
    return True


def _search_rows(
    conn: sqlite3.Connection,
    engine: str,
    match: str,
    profile: str,
    session: str | None,
    direction: str,
    anchor: Any,
    limit: int,
    role: str | None,
    t_from: float | None,
    t_to: float | None,
    include_inactive: bool,
    redact: _Redactor,
) -> list[Any]:
    base_where = [
        f"{engine} MATCH ?",
        "s.profile_name = ?",
    ]
    base_params: list[Any] = [match, profile]
    if session is not None:
        base_where.append("m.session_id = ?")
        base_params.append(session)
    if not include_inactive:
        base_where.append("COALESCE(m.active, 1) = 1")
    if role is not None:
        base_where.append("m.role = ?")
        base_params.append(role)
    if t_from is not None:
        base_where.append("m.timestamp >= ?")
        base_params.append(t_from)
    if t_to is not None:
        base_where.append("m.timestamp <= ?")
        base_params.append(t_to)
    if anchor is not None:
        op = ">" if direction == "asc" else "<"
        base_where.append(f"m.id {op} ?")
        base_params.append(int(anchor))
    tail = f" ORDER BY m.id {direction.upper()} LIMIT ?"
    columns = ", ".join(f"m.{name}" for name in MESSAGE_COLUMNS)
    sql = (
        f"SELECT {columns} FROM {engine}"
        " JOIN messages AS m ON m.id = " + engine + ".rowid"
        " JOIN sessions AS s ON s.id = m.session_id"
        " WHERE " + " AND ".join(base_where) + tail
    )
    params = base_params + [limit + 1]

    def run(expression: str) -> list[Any]:
        bound = list(params)
        bound[0] = expression
        return conn.execute(sql, bound).fetchall()

    try:
        return run(match)
    except sqlite3.OperationalError as exc:
        if not _is_fts_syntax_error(exc):
            raise
    quoted = _quote_terms(match)
    if not quoted:
        raise _BadRequest("query has no searchable terms") from None
    return run(quoted)


def _is_fts_syntax_error(exc: sqlite3.OperationalError) -> bool:
    text = str(exc).lower()
    return (
        "fts5" in text
        or "unterminated string" in text
        or "no such column" in text
        or "unknown special query" in text
        or "malformed match" in text
    )


def _quote_terms(raw: str) -> str:
    """Turn arbitrary text into a safe AND-bundle of quoted FTS5 phrases."""
    terms: list[str] = []
    for token in _WS_RE.split(raw.strip()):
        cleaned = token.replace('"', "").strip()
        if cleaned:
            terms.append('"' + cleaned + '"')
    return " ".join(terms)


def _relation_rows(
    conn: sqlite3.Connection,
    table: str,
    needed: Sequence[str],
    emitted: Sequence[str],
    sql: str,
    params: Sequence[Any],
    redact: _Redactor,
) -> tuple[list[dict[str, Any]], str]:
    """Read one optional relation table; report ``missing``/``error`` honestly."""
    if not _table_columns(conn, table, needed):
        return [], "missing"
    try:
        rows = conn.execute(sql, params).fetchall()
    except sqlite3.Error:
        return [], "error"
    return [_safe_row(row, emitted, redact) for row in rows], "ok"


def _safe_row(row: Sequence[Any], columns: Sequence[str], redact: _Redactor) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for name, value in zip(columns, row, strict=False):
        if isinstance(value, str):
            out[name] = redact(value)
        elif isinstance(value, (int, float)) or value is None:
            out[name] = value
        else:
            out[name] = redact(str(value))
    return out


def _sessions_revision(conn: sqlite3.Connection) -> int:
    """``state_meta.sessions_list_revision``, falling back to ``MAX(rowid)``."""
    if _table_columns(conn, "state_meta", ("key", "value")):
        try:
            row = conn.execute(
                "SELECT value FROM state_meta WHERE key = ?", ("sessions_list_revision",)
            ).fetchone()
        except sqlite3.Error:
            row = None
        if row is not None:
            try:
                return int(str(row[0]).strip())
            except (TypeError, ValueError):
                pass
    row = conn.execute("SELECT COALESCE(MAX(rowid), 0) FROM sessions").fetchone()
    return int(row[0]) if row is not None else 0


def _messages_revision(conn: sqlite3.Connection, session: str) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(id), 0) FROM messages WHERE session_id = ?", (session,)
    ).fetchone()
    return int(row[0]) if row is not None else 0


def _search_revision(conn: sqlite3.Connection, profile: str, session: str | None) -> int:
    if session is not None:
        return _messages_revision(conn, session)
    row = conn.execute(
        "SELECT COALESCE(MAX(m.id), 0) FROM messages AS m"
        " JOIN sessions AS s ON s.id = m.session_id WHERE s.profile_name = ?",
        (profile,),
    ).fetchone()
    return int(row[0]) if row is not None else 0


def _session_exists(conn: sqlite3.Connection, profile: str, session: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sessions WHERE id = ? AND profile_name = ?", (session, profile)
    ).fetchone()
    return row is not None


def _message_anchor_ok(
    conn: sqlite3.Connection, profile: str, session: str, anchor: Any, include_inactive: bool
) -> bool:
    where = "m.id = ? AND m.session_id = ? AND s.profile_name = ?"
    params: list[Any] = [int(anchor), session, profile]
    if not include_inactive:
        where += " AND COALESCE(m.active, 1) = 1"
    row = conn.execute(
        f"SELECT 1 FROM messages AS m JOIN sessions AS s ON s.id = m.session_id WHERE {where}",
        params,
    ).fetchone()
    return row is not None


def _content_row(
    conn: sqlite3.Connection,
    profile: str,
    session: str,
    message_id: int,
    include_inactive: bool,
) -> Sequence[Any] | None:
    """Fetch exactly one message row, scoped to the requested profile *and* session.

    A message id that belongs to another session or another profile is simply "no row"
    here, so it cannot be told apart from an id that never existed.
    """
    columns = ", ".join(f"m.{name}" for name in MESSAGE_COLUMNS)
    where = "m.id = ? AND m.session_id = ? AND s.profile_name = ?"
    params: list[Any] = [message_id, session, profile]
    if not include_inactive:
        where += " AND COALESCE(m.active, 1) = 1"
    return conn.execute(
        f"SELECT {columns} FROM messages AS m "
        f"JOIN sessions AS s ON s.id = m.session_id WHERE {where}",
        params,
    ).fetchone()


def _search_anchor_ok(
    conn: sqlite3.Connection, profile: str, session: str | None, anchor: Any
) -> bool:
    where = "m.id = ? AND s.profile_name = ?"
    params: list[Any] = [int(anchor), profile]
    if session is not None:
        where += " AND m.session_id = ?"
        params.append(session)
    row = conn.execute(
        f"SELECT 1 FROM messages AS m JOIN sessions AS s ON s.id = m.session_id WHERE {where}",
        params,
    ).fetchone()
    return row is not None


# --- row shaping --------------------------------------------------------------------


def _session_row(row: Sequence[Any], redact: _Redactor) -> dict[str, Any]:
    data = dict(zip(SESSION_COLUMNS, row, strict=False))
    activity = data.get("last_activity_at")
    if activity is None:
        activity = data.get("started_at")
    return {
        "id": data.get("id"),
        "parent_session_id": data.get("parent_session_id"),
        "profile": redact(str(data.get("profile_name") or "")),
        "source": _clip(redact(str(data.get("source") or "")), 80) or None,
        "started_at": _iso(data.get("started_at")),
        "last_activity_at": _iso(data.get("last_activity_at")),
        "effective_activity_at": _iso(activity),
        "message_count": data.get("message_count"),
        "tool_call_count": data.get("tool_call_count"),
        "title": _clip(redact(str(data.get("title") or "")), 200) or None,
        "model": _clip(redact(str(data.get("model") or "")), 80) or None,
        "archived": _flag(data.get("archived")),
        "hidden": _flag(data.get("hidden")),
        "pinned": _flag(data.get("pinned")),
        "transcript_revision": data.get("transcript_revision"),
    }


def _message_anchor_of(row: Sequence[Any]) -> int:
    return int(row[MESSAGE_COLUMNS.index("id")])


def _session_anchor_of(row: Sequence[Any]) -> Any:
    data = dict(zip(SESSION_COLUMNS, row, strict=False))
    activity = data.get("last_activity_at")
    if activity is None:
        activity = data.get("started_at")
    #: ``sessions.id`` is a TEXT session id (``20261208_230545_a8f417c7``), not a rowid;
    #: it is the §5.9 tie-breaker for equal activity timestamps.
    return [None if activity is None else float(activity), str(data["id"])]


def _session_anchor(anchor: Any) -> tuple[float | None, str]:
    if not isinstance(anchor, list) or len(anchor) != 2:
        raise _BadRequest("cursor anchor is not a session key", code="E_CURSOR_INVALID")
    activity, session_id = anchor
    if activity is not None and (
        isinstance(activity, bool) or not isinstance(activity, (int, float))
    ):
        raise _BadRequest("cursor anchor has a non-numeric activity", code="E_CURSOR_INVALID")
    if not isinstance(session_id, str) or not session_id:
        raise _BadRequest("cursor anchor has a non-string session id", code="E_CURSOR_INVALID")
    return (None if activity is None else float(activity), session_id)


def _message_row(
    row: Sequence[Any],
    selectors: frozenset[str],
    cap: int,
    redact: _Redactor,
) -> dict[str, Any]:
    data = dict(zip(MESSAGE_COLUMNS, row, strict=False))
    role = str(data.get("role") or "")
    content, content_truncated, withheld = _visible_content(
        role, data.get("content"), selectors, cap, redact
    )
    absorbed = data.get("absorbed_message_uids")
    return {
        "id": data.get("id"),
        "session_id": data.get("session_id"),
        "role": redact(role) if role else None,
        "timestamp": _iso(data.get("timestamp")),
        "display_order": data.get("display_order"),
        "message_uid": data.get("message_uid"),
        "content": content,
        "content_truncated": content_truncated,
        "content_withheld": withheld,
        "tool_name": _clip(redact(str(data.get("tool_name") or "")), 80) or None,
        "tool_call_id": _clip(redact(str(data.get("tool_call_id") or "")), 120) or None,
        "tool_calls": _summarize_calls(data.get("tool_calls"), cap, redact),
        "active": _flag(data.get("active")),
        "compacted": _flag(data.get("compacted")),
        #: ``_compressed_summary`` is a 0/1 *flag* ("this row was folded into a
        #: compaction summary"), not the summary text itself.
        "synthetic": _flag(data.get("_compressed_summary")),
        "has_absorbed": _has_absorbed(absorbed),
    }


def _continuation_metadata(
    row: Sequence[Any], selectors: frozenset[str], redact: _Redactor
) -> dict[str, Any]:
    """Row metadata for a continuation response: no tool-call argument previews.

    A continuation response already carries the body once, in ``content_chunk``. Argument
    previews (and the raw ``unparsed`` fallback) belong to the default listing, which is
    the single metadata source; repeating them here would add a second, differently
    capped view of the same calls and eat the byte budget the body needs (review F10).
    """
    metadata = _message_row(row, selectors, 1, redact)
    calls = metadata.get("tool_calls")
    if isinstance(calls, Mapping):
        summary = dict(calls)
        entries = summary.get("calls")
        if isinstance(entries, list):
            summary["calls"] = [
                {"name": entry.get("name"), "id": entry.get("id")}
                for entry in entries
                if isinstance(entry, Mapping)
            ]
        summary.pop("unparsed", None)
        metadata["tool_calls"] = summary
    return metadata


def _content_releasable(text: str, selectors: frozenset[str]) -> bool:
    """Same release rule as ``_visible_content``, applied to the whole stored body."""
    if "results" in selectors:
        return True
    return "errors" in selectors and _looks_like_error(text)


def _content_token(releasable: str) -> str:
    """FM-44 integrity token over the publishable, fully-redacted body.

    Domain separation: ``CONTENT_TOKEN_DOMAIN`` is hashed in front of the redacted string
    with a NUL separator, so a future representation change can pick a new tag instead of
    colliding with this token domain. The result is exactly ``CONTENT_TOKEN_CHARS``
    lowercase hex characters; the raw row never enters the hash.
    """
    material = (
        CONTENT_TOKEN_DOMAIN.encode("ascii") + b"\x00" + releasable.encode("utf-8", "surrogatepass")
    )
    return hashlib.sha256(material).hexdigest()[:CONTENT_TOKEN_CHARS]


def _content_document(
    signal: str,
    db_path: Path,
    profile: str,
    session: str,
    row: Sequence[Any],
    offset: int,
    limit: int,
    expected_token: str | None,
    selectors: frozenset[str],
    redact: _Redactor,
    cfg: SessionsCfg,
    revision: Any,
    read_at: int | None,
) -> dict[str, Any]:
    """FM-44: one stored message body, redacted in full and sliced into a chunk.

    Redaction runs over the *entire* stored content before any offset is applied, so a
    secret straddling a chunk boundary is already masked in the string that gets split:
    there is no per-chunk window that could skip the context a credential needs to match.
    Offsets are Python ``str`` indices, i.e. UTF-8 code points, never UTF-16 units or
    bytes; the chunk itself is then clamped to the value byte budget without splitting a
    code point.
    """
    data = dict(zip(MESSAGE_COLUMNS, row, strict=False))
    role = str(data.get("role") or "")
    raw = data.get("content")
    text = raw if isinstance(raw, str) else ("" if raw is None else str(raw))

    metadata = _continuation_metadata(row, selectors, redact)
    if role == "tool" and not _content_releasable(text, selectors):
        # A tool result that the selectors do not release has no chunk and no token; the
        # code keeps "withheld" distinct from truncated, budget-clamped and denied.
        return _error(
            signal,
            "ok",
            "E_CONTENT_WITHHELD",
            "tool-result bodies stay withheld unless the tools selector releases them",
            str(db_path),
            read_at,
            {"profile": profile, "session": session, "message": metadata, "content_withheld": True},
        )

    #: Integrity token over the publishable representation: the fully-redacted body the
    #: chunks are sliced from, with a domain tag in front. Raw length, raw hash and any
    #: secret-only delta are deliberately absent, so two rows that differ only inside a
    #: masked span publish the same token; a visible edit or a redaction-policy change
    #: moves it. The tag keeps a future representation change out of this token domain.
    releasable = redact(text)
    token = _content_token(releasable)

    if expected_token is not None and token != expected_token:
        return _error(
            signal,
            "stale",
            "E_CONTENT_STALE",
            "stored content changed since content_token was issued; "
            "restart from content_offset 0 for a fresh token",
            str(db_path),
            read_at,
            {
                "profile": profile,
                "session": session,
                "message_id": data.get("id"),
                "content_offset": 0,
            },
        )

    total = len(releasable)
    start = min(offset, total)
    budget = min(cfg.response_budget_bytes, MAX_RESPONSE_BUDGET)
    chunk_cap = min(CONTENT_CHUNK_MAX, cfg.max_message_chars)
    units = {
        "offset_unit": "utf-8-codepoint",
        "offsets_into": "redacted_releasable_text",
        "chunk_cap_chars": chunk_cap,
        "response_budget_bytes": budget,
        "retrieval_scope": "full stored message body, not the original Telegram-sent text",
    }

    def build(chunk: str) -> dict[str, Any]:
        end = start + len(chunk)
        more = end < total
        body = dict(metadata)
        #: The body lives in ``content_chunk`` exactly once: the row stays metadata, so a
        #: large chunk is never serialized twice inside the same byte budget.
        body["content"] = None
        body["content_truncated"] = more
        body["content_withheld"] = False
        return {
            "profile": profile,
            "session": session,
            "message": body,
            "content_chunk": chunk,
            "content_offset": start,
            "content_limit": limit,
            "content_chars": len(chunk),
            "content_total_chars": total,
            "content_complete": not more,
            "has_more_content": more,
            "next_content_offset": end if more else None,
            "content_token": token,
            "revision": revision,
            "units": units,
        }

    window = releasable[start : start + limit]
    value = build(window)
    if _payload_size(value) > budget and window:
        # Largest code-point prefix that fits the byte budget: the clamp is byte-driven
        # but always lands on a code-point boundary, never inside a multi-byte character.
        low, high = 0, len(window)
        while low < high:
            middle = (low + high + 1) // 2
            if _payload_size(build(window[:middle])) <= budget:
                low = middle
            else:
                high = middle - 1
        if low == 0:
            # The row's metadata alone already fills the budget, so not even one code
            # point fits. Return a distinct budget outcome instead of an empty chunk with
            # ``has_more_content=True``: the latter would send a client that follows
            # ``next_content_offset`` back to the same offset forever (review F1). The
            # progress invariant still holds (next offset is non-null and has_more is
            # true); the explicit code is what stops the loop.
            return _error(
                signal,
                "ok",
                CONTENT_BUDGET_EXHAUSTED_CODE,
                "message metadata alone exceeds sessions.response_budget_bytes; lower "
                "content_limit cannot fit any characters here — raise "
                "sessions.response_budget_bytes to continue at this offset",
                str(db_path),
                read_at,
                build(""),
            )
        value = build(window[:low])
    return _ok(signal, db_path, value, read_at=read_at)


def _has_absorbed(value: Any) -> bool:
    """True only when the absorbed-uid column carries actual entries.

    The column is a JSON array/object in newer rows but the string ``"[]"``/``"{}"`` (and
    sometimes ``""`` or ``"null"``) still means "nothing was folded in" — ``bool(text)``
    would report True for all of those, so parse before deciding.
    """
    if value is None or isinstance(value, bool):
        return False
    if isinstance(value, (list, dict, tuple, set)):
        return len(value) > 0
    if isinstance(value, (bytes, bytearray)):
        try:
            value = value.decode("utf-8")
        except UnicodeDecodeError:
            return True
    if isinstance(value, str):
        text = value.strip()
        if text in {"", "[]", "{}", "null", "NULL", "None"}:
            return False
        try:
            parsed = json.loads(text)
        except ValueError:
            return True
        return bool(parsed) if isinstance(parsed, (list, dict, str, int, float)) else True
    return bool(value)


def _visible_content(
    role: str,
    content: Any,
    selectors: frozenset[str],
    cap: int,
    redact: _Redactor,
) -> tuple[str | None, bool, bool]:
    """Return ``(text, truncated, withheld)`` for one message body (§5.9 rule 3)."""
    if content is None:
        return None, False, False
    text = content if isinstance(content, str) else str(content)
    if role == "tool":
        allowed = "results" in selectors
        if not allowed and "errors" in selectors:
            allowed = _looks_like_error(text)
        if not allowed:
            return None, False, True
    # Bound the work before redacting, but keep enough headroom that a credential
    # straddling the cap boundary is still matched.
    window = text[: cap * 4 + 64]
    cleaned = redact(window)
    clipped = _clip(cleaned, cap)
    truncated = len(clipped) < len(text)
    return clipped, truncated, False


def _looks_like_error(text: str) -> bool:
    head = text.lstrip()[:400].lower()
    return (
        head.startswith(("error", "traceback", "failed", "exception", "fatal"))
        or "\ntraceback (most recent call last)" in head
        or "error:" in head[:120]
    )


def _summarize_calls(raw: Any, cap: int, redact: _Redactor) -> dict[str, Any] | None:
    if raw is None or raw == "":
        return None
    parsed: Any = raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except (ValueError, TypeError):
            return {"count": None, "calls": [], "unparsed": _clip(redact(raw), 200)}
    if not isinstance(parsed, list):
        return {"count": None, "calls": [], "unparsed": _clip(redact(str(parsed)), 200)}
    calls: list[dict[str, Any]] = []
    arg_cap = min(cap, 1000)
    for entry in parsed[:20]:
        if not isinstance(entry, Mapping):
            continue
        function = entry.get("function")
        fn: Mapping[str, Any] = function if isinstance(function, Mapping) else {}
        name = fn.get("name", entry.get("name"))
        call_id = entry.get("id", entry.get("call_id"))
        arguments = fn.get("arguments", entry.get("arguments"))
        args_text = None
        args_truncated = False
        if arguments is not None:
            raw_args = (
                arguments
                if isinstance(arguments, str)
                else json.dumps(arguments, sort_keys=True, default=str)
            )
            cleaned = redact(raw_args)
            args_text = _clip(cleaned, arg_cap)
            args_truncated = len(args_text) < len(raw_args)
        calls.append(
            {
                "name": _clip(redact(str(name)), 80) if name is not None else None,
                "id": _clip(redact(str(call_id)), 120) if call_id is not None else None,
                "args": args_text,
                "args_truncated": args_truncated,
            }
        )
    return {"count": len(parsed), "calls": calls}


def _extra_patterns(redaction: Any) -> tuple[str, ...]:
    extra = getattr(redaction, "extra_patterns", ()) if redaction is not None else ()
    return tuple(str(pattern) for pattern in extra)


# --- paging -------------------------------------------------------------------------


def _page_params(cfg: SessionsCfg, limit: Any, order: Any) -> tuple[str, int, bool]:
    direction = str(order).lower() if isinstance(order, str) else ""
    if direction not in ("asc", "desc"):
        raise _BadRequest("order must be 'asc' or 'desc'")
    if limit is None:
        return direction, cfg.default_limit, False
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise _BadRequest("limit must be an integer")
    if limit < 1:
        raise _BadRequest("limit must be >= 1")
    if limit > cfg.max_limit:
        return direction, cfg.max_limit, True
    return direction, limit, False


def _char_cap(cfg: SessionsCfg, max_chars: Any) -> int:
    if max_chars is None:
        return cfg.max_message_chars
    if isinstance(max_chars, bool) or not isinstance(max_chars, int):
        raise _BadRequest("max_chars must be an integer")
    if max_chars < 1:
        raise _BadRequest("max_chars must be >= 1")
    #: §5.9 rule 5 fixes the per-message cap; a request may lower it, never raise it.
    return min(max_chars, cfg.max_message_chars)


#: A token is exactly a 16-character lowercase hex prefix of the SHA-256 over the
#: domain-tagged, publishable fully-redacted body (see ``_content_token``) — never over
#: the raw stored row. Short prefixes are rejected at parse time: accepting them would
#: let a caller weaken the stale/revision check by guessing only the first bytes (review F3).
_CONTENT_TOKEN_RE: Final = re.compile(r"\A[0-9a-f]{16}\Z")


def _content_request(
    cfg: SessionsCfg,
    message: Any,
    content_offset: Any,
    content_limit: Any,
    content_token: Any,
) -> tuple[int, int, int, str | None] | None:
    """Validate the FM-44 continuation arguments before any database is opened.

    Returns ``(message_id, offset, limit, expected_token)`` or ``None`` when the caller
    asked for the unchanged default listing. Every rejection here is a schema-level
    ``_BadRequest`` (``E_PARSE``) raised before the profile database is touched, so an
    invalid combination can never probe row existence, size or timing.
    """
    if message is None:
        if content_offset is not None or content_limit is not None or content_token is not None:
            raise _BadRequest("content_offset/content_limit/content_token require a message id")
        return None
    if isinstance(message, bool) or not isinstance(message, int):
        raise _BadRequest("message must be an integer message id")
    if message < 1:
        raise _BadRequest("message must be >= 1")

    if content_offset is None:
        offset = 0
    else:
        if isinstance(content_offset, bool) or not isinstance(content_offset, int):
            raise _BadRequest("content_offset must be an integer")
        if content_offset < 0:
            raise _BadRequest("content_offset must be >= 0")
        offset = content_offset

    #: FM-44 keeps the per-chunk ceiling independent of the listing cap, but never lets a
    #: continuation chunk exceed a deliberately lowered ``sessions.max_message_chars``:
    #: lowering the configured cap keeps working, raising it is still impossible.
    chunk_cap = min(CONTENT_CHUNK_MAX, cfg.max_message_chars)
    if content_limit is None:
        limit = chunk_cap
    else:
        if isinstance(content_limit, bool) or not isinstance(content_limit, int):
            raise _BadRequest("content_limit must be an integer")
        if content_limit < 1:
            raise _BadRequest("content_limit must be >= 1")
        #: Mirror ``max_chars``: beyond the cap is clamped, never an error.
        limit = min(content_limit, chunk_cap)

    token: str | None = None
    if content_token is not None:
        if not isinstance(content_token, str) or not _CONTENT_TOKEN_RE.match(content_token):
            raise _BadRequest("content_token must be exactly 16 lowercase hex characters")
        token = content_token
    return message, offset, limit, token


def _tool_selectors(
    tools: str | Iterable[str] | None, include_tool_results: bool
) -> frozenset[str]:
    if tools is None:
        selected: set[str] = set()
    elif isinstance(tools, str):
        selected = {part.strip() for part in tools.split(",") if part.strip()}
    else:
        selected = {str(part) for part in tools}
    unknown = sorted(selected - set(TOOL_SELECTORS))
    if unknown:
        raise _BadRequest(f"tools selector(s) not in {TOOL_SELECTORS}: {', '.join(unknown)}")
    if include_tool_results:
        selected.add("results")
    return frozenset(selected)


def _optional_role(role: Any) -> str | None:
    if role is None:
        return None
    if not isinstance(role, str) or not role.strip():
        raise _BadRequest("role must be a non-empty string")
    if len(role) > 32:
        raise _BadRequest("role is longer than 32 characters")
    return role.strip()


def _check_window(t_from: float | None, t_to: float | None) -> None:
    if t_from is not None and t_to is not None and t_from > t_to:
        raise _BadRequest("since must not be later than until")


def _raw_bound(value: Any, *, param: str) -> str | float | None:
    """The *literal* bound as it appeared in the request, for the cursor fingerprint.

    Durations such as ``24h`` must hash as the text ``"24h"``, not as the epoch they happen
    to resolve to: otherwise the same request has a different fingerprint a second later and
    page 2 fails with ``E_CURSOR_INVALID``. The resolved epoch travels separately in the
    cursor payload (``w``), so every page of one request shares page 1's window.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        raise _BadRequest(f"{param} must be an ISO-8601 timestamp")
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str) or not value.strip():
        raise _BadRequest(f"{param} must be an ISO-8601 timestamp")
    return value.strip().lower()


def _parse_window(raw: Any) -> tuple[float | None, float | None]:
    """Validate the ``w`` payload of a cursor: ``[since, until]``, each null or a number."""
    if not isinstance(raw, list) or len(raw) != 2:
        raise _BadRequest("cursor window has the wrong shape", code="E_CURSOR_INVALID")
    resolved: list[float | None] = []
    for item in raw:
        if item is None:
            resolved.append(None)
        elif isinstance(item, bool) or not isinstance(item, (int, float)):
            raise _BadRequest("cursor window is not numeric", code="E_CURSOR_INVALID")
        elif not math.isfinite(float(item)):
            raise _BadRequest("cursor window is not finite", code="E_CURSOR_INVALID")
        else:
            resolved.append(float(item))
    t_from, t_to = resolved
    try:
        _check_window(t_from, t_to)
    except _BadRequest:
        raise _BadRequest("cursor window is inverted", code="E_CURSOR_INVALID") from None
    return t_from, t_to


def _parse_bound(value: Any, *, now: float, param: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise _BadRequest(f"{param} must be an ISO-8601 timestamp")
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str) or not value.strip():
        raise _BadRequest(f"{param} must be an ISO-8601 timestamp")
    text = value.strip()
    duration = _DURATION_RE.match(text)
    if duration is not None:
        return now - int(duration.group(1)) * _UNIT_SECONDS[duration.group(2)]
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        raise _BadRequest(
            f"{param} must be ISO-8601 (e.g. 2026-12-09T00:00:00Z) or '<n>h|d|w|m'"
        ) from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _payload_size(value: Mapping[str, Any]) -> int:
    return len(json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8"))


def _envelope_with_page(
    signal: str,
    db_path: Path,
    read_at: int | None,
    value: dict[str, Any],
    key: str,
    items: list[tuple[dict[str, Any], Any]],
    limit: int,
    clamped: bool,
    cfg: SessionsCfg,
    encode_anchor: Any,
) -> dict[str, Any]:
    """Fit ``items`` into ``key``, then attach ``has_more``/``next_cursor``/``truncated``."""
    probe = len(items) > limit
    delivered = items[:limit]
    anchors = [anchor for _, anchor in delivered]
    value[key] = [row for row, _ in delivered]
    trimmed = False
    budget = min(cfg.response_budget_bytes, MAX_RESPONSE_BUDGET)
    # The budget is spent on ``value`` (items + cursor fields), not on the §3.2 envelope
    # wrapped around it (m3a-m4 / M3b-m4, deliberate). The envelope is fixed metadata of a
    # few hundred bytes; counting it would make the number of rows per page depend on the
    # length of a ``reason`` or a path, which is exactly the kind of coupling a byte budget
    # is meant to remove. A caller that needs a hard wire limit should subtract the
    # envelope size, or read ``value.count`` to see what the budget actually bought.
    # Always deliver at least one row: dropping the last one would make progress
    # impossible (a single oversized row is capped by ``max_message_chars`` anyway).
    while len(value[key]) > 1 and _payload_size(value) > budget:
        value[key].pop()
        anchors.pop()
        trimmed = True
    if len(value[key]) == 1 and _payload_size(value) > budget:
        trimmed = True
    has_more = probe or trimmed
    value["count"] = len(value[key])
    value["has_more"] = has_more
    value["truncated"] = bool(clamped or trimmed)
    value["next_cursor"] = encode_anchor(anchors[-1]) if has_more and anchors else None
    return _ok(signal, db_path, value, read_at=read_at)


# --- cursors ------------------------------------------------------------------------


def _fingerprint(filters: Mapping[str, Any]) -> str:
    blob = json.dumps(filters, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _encode_cursor(
    *,
    kind: str,
    profile: str,
    session: str | None,
    anchor: Any,
    order: str,
    fingerprint: str,
    query: str | None,
    window: tuple[float | None, float | None],
) -> str:
    payload = {
        "v": CURSOR_VERSION,
        "k": kind,
        "p": profile,
        "s": session,
        "a": anchor,
        "d": order,
        "f": fingerprint,
        "q": query,
        # Resolved since/until from page 1; subsequent pages reuse this window so a relative
        # bound such as "24h" cannot slide under a running pagination.
        "w": list(window),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return _b64e(raw.encode("ascii"))


def _decode_cursor(
    cursor: Any,
    *,
    kind: str,
    profile: str,
    session: str | None,
    order: str,
    fingerprint: str,
    query: str | None,
) -> tuple[Any, tuple[float | None, float | None]]:
    if not isinstance(cursor, str) or not cursor.strip():
        raise _BadRequest("cursor is not a string", code="E_CURSOR_INVALID")
    if len(cursor) > 4096:
        raise _BadRequest("cursor is unreasonably large", code="E_CURSOR_INVALID")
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
            ("p", profile),
            ("s", session),
            ("d", order),
            ("f", fingerprint),
            ("q", query),
        )
        if payload[name] != expected
    ]
    if mismatches:
        raise _BadRequest(
            "cursor does not belong to this scope/filter set (" + ", ".join(mismatches) + ")",
            code="E_CURSOR_INVALID",
        )
    anchor = payload["a"]
    if kind == "sessions":
        _session_anchor(anchor)
    elif isinstance(anchor, bool) or not isinstance(anchor, int):
        raise _BadRequest("cursor anchor is not a message id", code="E_CURSOR_INVALID")
    return anchor, _parse_window(payload["w"])


# --- envelopes ----------------------------------------------------------------------


def _ok(signal: str, db_path: Path, value: Any, *, read_at: int | None) -> dict[str, Any]:
    return envelope(signal, value, state="ok", source=str(db_path), reason="", read_at=read_at)


def _error(
    signal: str,
    state: str,
    code: str | None,
    reason: str,
    source: str,
    read_at: int | None,
    value: Any = None,
) -> dict[str, Any]:
    return envelope(
        signal,
        value,
        state=state,
        source=source,
        reason=reason,
        code=code,
        read_at=read_at,
    )


def _forbidden(signal: str, read_at: int | None) -> dict[str, Any]:
    """Identical shape for known-but-denied and unknown profiles: no existence leak.

    QA-001 (FM-34a): the code is ``E_NOT_FOUND``, not ``E_FORBIDDEN``. A name outside
    ``sessions.allow_profiles`` is refused exactly as a profile that is not there, so the
    rejection cannot be used to decide whether the profile exists on disk.
    """
    return envelope(
        signal,
        None,
        state="unreachable",
        source="",
        reason="profile is not in sessions.allow_profiles",
        code="E_NOT_FOUND",
        read_at=read_at,
    )


def _request_error(signal: str, exc: _BadRequest, *, read_at: int | None) -> dict[str, Any]:
    # Client-side faults have no source to point at; ``source`` stays empty so the
    # caller learns nothing about whether a path exists.
    return _error(signal, "unknown", exc.code, exc.reason, "", read_at)


def _schema_error(
    signal: str, db_path: Path, missing: Mapping[str, Sequence[str]], read_at: int | None
) -> dict[str, Any]:
    detail = "; ".join(f"{table}: {', '.join(cols)}" for table, cols in missing.items())
    return _error(
        signal,
        "unknown",
        "E_SCHEMA_MISMATCH",
        f"required column(s) missing — {detail}",
        str(db_path),
        read_at,
        {"missing_columns": {table: list(cols) for table, cols in missing.items()}},
    )


def _query_error(
    signal: str, db_path: Path, exc: sqlite3.Error, read_at: int | None
) -> dict[str, Any]:
    return _error(
        signal,
        "unknown",
        "E_PARSE",
        f"query failed: {exc}",
        str(db_path),
        read_at,
    )


def _not_found(
    signal: str, db_path: Path, profile: str, session: str, read_at: int | None
) -> dict[str, Any]:
    return _error(
        signal,
        "unknown",
        "E_NOT_FOUND",
        f"session {session!r} does not exist in profile {profile!r}",
        str(db_path),
        read_at,
    )


def _message_not_found(
    signal: str, db_path: Path, session: str, message_id: int, read_at: int | None
) -> dict[str, Any]:
    """One shape for "no such message id" and "that id is in another session/profile"."""
    return _error(
        signal,
        "unknown",
        "E_NOT_FOUND",
        f"message {message_id} does not exist in session {session!r}",
        str(db_path),
        read_at,
    )


# --- small helpers ------------------------------------------------------------------


def _flag(value: Any) -> bool:
    """SQLite stores booleans as 0/1 integers or '0'/'1' text; both occur."""
    if value is None:
        return False
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit]


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    try:
        moment = datetime.fromtimestamp(seconds, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")
