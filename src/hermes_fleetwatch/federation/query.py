"""M5c Hub query surface: node read handlers and Hub-side on-demand fetch client.

Two halves live here so they can be tested together over synthetic loopback:

* :class:`NodeReadApi` is the node-side ``request_handler`` for the seven frozen M5
  contract request kinds.  It reuses the existing FleetWatch document builders over the
  node's single explicit ``HERMES_HOME`` config (so redaction, budgets and limits are the
  same ones local tools apply), strips local paths, canonicalises scope/absence into one
  no-oracle answer, and publishes paging metadata explicitly.
* :class:`HubQueryClient` is the Hub-side client used by the MCP wiring.  It authorises
  the consumer through :meth:`HubCore.consumer_request`, enqueues the signed request,
  waits for the node's response, composes honest node state (stale/unreachable never
  become empty), and replaces node cursors with opaque HMAC-bound continuation tokens.

Only synthetic credentials and loopback transports belong in tests around this module.
No real host, Hermes profile discovery or network access occurs here.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Final

from hermes_fleetwatch.core.config import Config
from hermes_fleetwatch.core.kanban_ro import (
    KANBAN_SIGNAL_TASK_COMMENTS,
    KANBAN_SIGNAL_TASK_DETAIL,
    KANBAN_SIGNAL_TASK_EVENTS,
    TERMINAL_RUN_STATUSES,
    discover_boards,
)
from hermes_fleetwatch.core.sessions import SIGNALS as SESSION_SIGNALS
from hermes_fleetwatch.mcp_server import tools as tool_impl

from .errors import ERROR_CODES, FederationError
from .hub import HubCore
from .limits import (
    MAX_LABEL_CHARS,
    MAX_LABEL_ENTRIES,
    MAX_SESSION_TITLE_CHARS,
    MAX_TITLE_CHARS,
    NEW_VALUE_BUDGET_BYTES,
    PAGE_MAX_BYTES,
    PAGE_MAX_ITEMS,
)
from .schemas import REQUEST_KINDS, V11_LISTING_KINDS, V11_REQUEST_KINDS

__all__ = [
    "HubQueryClient",
    "NodeReadApi",
    "TOOL_KINDS",
    "decode_continuation",
    "encode_continuation",
]

#: Existing MCP tool -> frozen contract request kind.  The tool inventory stays at 18.
TOOL_KINDS: Final[dict[str, str]] = {
    "fleet_task_detail": "task_detail",
    "fleet_task_comments": "task_comments",
    "fleet_task_events": "task_events",
    "fleet_sessions": "sessions_list",
    "fleet_session_messages": "session_messages",
    "fleet_session_search": "session_search",
    "fleet_session_relations": "session_relations",
    "fleet_boards": "boards_list",
    "fleet_tasks": "tasks_list",
    "fleet_agents": "agents_list",
    "fleet_workers": "workers_list",
    "fleet_task_summary": "task_summary",
    "fleet_agent_summary": "agent_summary",
    "fleet_session_detail": "session_detail",
}

_SIGNALS: Final[dict[str, str]] = {
    "fleet_task_detail": KANBAN_SIGNAL_TASK_DETAIL,
    "fleet_task_comments": KANBAN_SIGNAL_TASK_COMMENTS,
    "fleet_task_events": KANBAN_SIGNAL_TASK_EVENTS,
    "fleet_sessions": SESSION_SIGNALS["list"],
    "fleet_session_messages": SESSION_SIGNALS["messages"],
    "fleet_session_search": SESSION_SIGNALS["search"],
    "fleet_session_relations": SESSION_SIGNALS["relations"],
    "fleet_boards": "kanban.boards",
    "fleet_tasks": "kanban.tasks",
    "fleet_agents": "agents.list",
    "fleet_workers": "kanban.workers",
    "fleet_task_summary": "kanban.task.summary",
    "fleet_agent_summary": "agents.summary",
    "fleet_session_detail": "sessions.detail",
}

#: Local core codes that must be indistinguishable from "not found" on the wire.
_NOT_FOUND_LOCAL: Final = frozenset(
    {"E_FORBIDDEN", "E_NOT_FOUND", "E_KANBAN_SCOPE_AMBIGUOUS", "E_ALLOWLIST_DENIED"}
)

#: Keys stripped from every value before it leaves the node (path minimisation).
_DROP_KEYS: Final = frozenset({"path", "home", "db_path"})

_CURSOR_PREFIX: Final = "fwq1"


class _QueryError(ValueError):
    def __init__(self, code: str, reason: str) -> None:
        super().__init__(reason)
        self.code = code
        self.reason = reason


def _json_size(value: Any) -> int:
    return len(json.dumps(value, separators=(",", ":"), default=str, ensure_ascii=False).encode())


def _scrub_strings(obj: Any, home: str) -> Any:
    if isinstance(obj, str):
        return obj.replace(home, "~") if home and home in obj else obj
    if isinstance(obj, list):
        return [_scrub_strings(item, home) for item in obj]
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for key, item in obj.items():
            if key in _DROP_KEYS:
                continue
            out[key] = _scrub_strings(item, home)
        return out
    return obj


def _safe_code(state: str, code: Any, reason: str, value: Any) -> tuple[str, str | None, str, Any]:
    """Canonicalise a local envelope into the federation answer vocabulary."""
    if state not in ("ok", "stale", "unreachable", "empty", "unknown", "stopped"):
        state = "unknown"
    raw_code = code if isinstance(code, str) else None
    if state == "empty":
        return "empty", None, reason, value
    if raw_code in _NOT_FOUND_LOCAL and value is None:
        return "unknown", "E_NOT_FOUND", "not found", None
    if state == "unknown" and raw_code is None:
        return "unknown", "E_NOT_FOUND", "not found", None
    if state in ("ok", "empty"):
        return state, raw_code if raw_code in ERROR_CODES else None, reason, value
    if state == "stopped":
        return state, None, reason, value
    if raw_code in ERROR_CODES:
        return state, raw_code, reason, value if state != "unknown" else None
    fallback = {
        "stale": "E_STALE_BUDGET",
        "unreachable": "E_TRANSPORT_UNAVAILABLE",
        "unknown": "E_INTERNAL",
    }[state]
    return state, fallback, reason or state, value if state != "unknown" else None


def _clip(value: Any, limit: int) -> str:
    text = "" if value is None else str(value)
    return text[:limit]


def _epoch(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str):
        try:
            return int(float(value))
        except ValueError:
            pass
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return int(parsed.timestamp())
        except ValueError:
            return None
    return None


def _project_task(
    row: Mapping[str, Any], *, board: str, extra: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    extra = extra or {}
    title = _clip(row.get("title", ""), MAX_TITLE_CHARS)
    title_chars = row.get("title_chars")
    if not isinstance(title_chars, int) or isinstance(title_chars, bool):
        title_chars = len(title)
    labels_raw = row.get("labels")
    labels = []
    if isinstance(labels_raw, list):
        labels = [_clip(item, MAX_LABEL_CHARS) for item in labels_raw[:MAX_LABEL_ENTRIES]]

    def _int(key: str, *alts: str) -> int | None:
        for candidate in (row, extra):
            for k in (key, *alts):
                val = candidate.get(k)
                if isinstance(val, int) and not isinstance(val, bool):
                    return val
                if isinstance(val, float):
                    return int(val)
        return None

    task_id = row.get("id", row.get("task_id"))
    return {
        "id": _clip(task_id, 64),
        "board": _clip(row.get("board", board), 64),
        "profile": _clip(row.get("profile"), 80) or None,
        "title": title,
        "title_chars": int(title_chars),
        "has_title": bool(row.get("has_title", title_chars > 0)),
        "title_truncated": bool(row.get("title_truncated", int(title_chars) > MAX_TITLE_CHARS)),
        "status": _clip(row.get("status"), 64) or None,
        "assignee": _clip(row.get("assignee"), 80) if row.get("assignee") is not None else None,
        "priority": _int("priority"),
        "labels": labels,
        "created_at": _epoch(row.get("created_at")),
        "updated_at": _epoch(row.get("updated_at")),
        "has_body": bool(row.get("has_body", False)),
        "body_chars": _int("body_chars"),
        "comment_count": _int("comment_count"),
        "event_count": _int("event_count"),
        "parent_count": _int("parent_count", "parents_total"),
        "child_count": _int("child_count", "children_total"),
    }


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _project_agent(row: Mapping[str, Any]) -> dict[str, Any]:
    profile = _clip(row.get("profile"), 64)
    session_id = _clip(row.get("session_id"), 128)
    why: Mapping[str, Any] = _as_dict(row.get("why"))
    why_out: dict[str, str] = {str(k)[:80]: _clip(v, 80) for k, v in list(why.items())[:8]}
    why_out["live_state"] = "NA_NOT_EVALUATED"

    def _strings(key: str) -> list[str]:
        raw = row.get(key)
        if not isinstance(raw, list):
            return []
        return [_clip(item, 200) for item in raw[:8]]

    return {
        "agent_id": f"{profile}|{session_id}",
        "profile": profile,
        "session_id": session_id,
        "parent_session_id": _clip(row.get("parent_session_id"), 128) or None,
        "started_at": _epoch(row.get("started_at")),
        "ended_at": _epoch(row.get("ended_at")),
        "last_activity_at": _epoch(row.get("last_activity_at")),
        "last_activity_epoch_s": row.get("last_activity_epoch_s"),
        "end_reason": _clip(row.get("end_reason"), 200)
        if row.get("end_reason") is not None
        else None,
        "end_reason_truncated": bool(row.get("end_reason_truncated", False)),
        "lifecycle": str(row.get("lifecycle") or "unknown"),
        "lifecycle_basis": "durable_proxy",
        "live_state": None,
        "why": why_out,
        "source": _clip(row.get("source"), 80) or None,
        "model": _clip(row.get("model"), 80) or None,
        "provider": _clip(row.get("provider"), 80) or None,
        "billing_mode": _clip(row.get("billing_mode"), 80) or None,
        "message_count": row.get("message_count")
        if isinstance(row.get("message_count"), int)
        else None,
        "tool_call_count": row.get("tool_call_count")
        if isinstance(row.get("tool_call_count"), int)
        else None,
        "api_call_count": row.get("api_call_count")
        if isinstance(row.get("api_call_count"), int)
        else None,
        "redactions": _strings("redactions"),
        "warnings": _strings("warnings"),
        "usage": _bounded_rollup(row.get("usage")),
        "delegations": _bounded_rollup(row.get("delegations")),
    }


def _bounded_rollup(value: Any) -> Any:
    if not isinstance(value, dict):
        return None
    out: dict[str, Any] = {}
    for key, item in list(value.items())[:16]:
        k = str(key)[:32]
        if isinstance(item, bool):
            out[k] = None
        elif isinstance(item, int):
            out[k] = item if item >= 0 else None
        elif isinstance(item, float):
            out[k] = max(0, int(item))
        elif isinstance(item, str):
            out[k] = item[:128]
        elif item is None:
            out[k] = None
    return out


def _project_session(row: Mapping[str, Any]) -> dict[str, Any]:
    title = _clip(row.get("title", ""), MAX_SESSION_TITLE_CHARS)
    last = _epoch(row.get("last_activity_at", row.get("effective_activity_at")))
    effective = (
        _epoch(row.get("effective_activity_at"))
        if row.get("effective_activity_at") is not None
        else last
    )

    def _num(key: str) -> int | None:
        val = row.get(key)
        return val if isinstance(val, int) and not isinstance(val, bool) else None

    return {
        "id": _clip(row.get("id", row.get("session_id")), 128),
        "profile": _clip(row.get("profile", row.get("profile_name")), 64) or None,
        "parent_session_id": _clip(row.get("parent_session_id"), 128) or None,
        "title": title,
        "source": _clip(row.get("source"), 80) or None,
        "started_at": _epoch(row.get("started_at")),
        "last_activity_at": last,
        "effective_activity_at": effective,
        "message_count": _num("message_count"),
        "tool_call_count": _num("tool_call_count"),
        "model": _clip(row.get("model"), 80) or None,
        "archived": bool(row.get("archived", False)),
        "hidden": bool(row.get("hidden", False)),
        "pinned": bool(row.get("pinned", False)),
        "transcript_revision": _num("transcript_revision") or _num("revision"),
        "parent_count": _num("parent_count"),
        "child_count": _num("child_count"),
    }


def _worst_row_state(states: list[str]) -> str:
    order = ["unreachable", "unknown", "stale", "ok", "empty"]
    for state in order:
        if state in states:
            return state
    return "ok"


class NodeReadApi:
    """Node-side read API for the seven frozen on-demand request kinds.

    Reuses the documented MCP document builders so an on-demand answer has the same
    redaction and budget behaviour as a local tool read.  The node allowlist is enforced
    by :class:`NodeClient` before this handler is called; the core config's own
    ``boards.include`` / ``sessions.allow_profiles`` remain the second gate.
    """

    def __init__(self, cfg: Config, *, tmp_root: Path | None = None) -> None:
        self.cfg = cfg
        self.tmp_root = tmp_root
        self.home = str(cfg.homes[0].expanduser()) if cfg.homes else ""
        self.calls: list[tuple[str, dict[str, Any]]] = []

    # -- helpers ---------------------------------------------------------
    @staticmethod
    def _str(params: Mapping[str, Any], key: str) -> str:
        value = params.get(key)
        if not isinstance(value, str) or not value.strip():
            raise _QueryError("E_SCHEMA_MISMATCH", f"params.{key} must be a non-empty string")
        return value

    @staticmethod
    def _opt_str(params: Mapping[str, Any], key: str) -> str | None:
        value = params.get(key)
        if value is None:
            return None
        if not isinstance(value, str):
            raise _QueryError("E_SCHEMA_MISMATCH", f"params.{key} must be a string")
        return value

    @staticmethod
    def _opt_int(params: Mapping[str, Any], key: str) -> int | None:
        value = params.get(key)
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int):
            raise _QueryError("E_SCHEMA_MISMATCH", f"params.{key} must be an integer")
        return value

    @staticmethod
    def _opt_bool(params: Mapping[str, Any], key: str, default: bool = False) -> bool:
        value = params.get(key, default)
        if not isinstance(value, bool):
            raise _QueryError("E_SCHEMA_MISMATCH", f"params.{key} must be a boolean")
        return value

    @staticmethod
    def _page_limit(page: Mapping[str, Any]) -> int:
        raw = page.get("limit", 50)
        if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
            raise _QueryError("E_SCHEMA_MISMATCH", "page.limit must be a positive integer")
        return max(1, min(raw, PAGE_MAX_ITEMS))

    @staticmethod
    def _page_cursor(page: Mapping[str, Any]) -> str | None:
        raw = page.get("cursor")
        if raw is None:
            return None
        if not isinstance(raw, str):
            raise _QueryError("E_SCHEMA_MISMATCH", "page.cursor must be a string or null")
        return raw or None

    @staticmethod
    def _page_offset(page: Mapping[str, Any]) -> int:
        raw = page.get("cursor")
        if raw is None or raw == "":
            return 0
        try:
            offset = int(str(raw))
        except (TypeError, ValueError) as exc:
            raise _QueryError(
                "E_SCHEMA_MISMATCH", "page.cursor must be a non-negative integer"
            ) from exc
        if offset < 0:
            raise _QueryError("E_SCHEMA_MISMATCH", "page.cursor must be a non-negative integer")
        return offset

    # -- public entry ----------------------------------------------------
    def handle(
        self, kind: str, params: Mapping[str, Any], page: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Answer one on-demand request; always returns a §3.2-shaped envelope dict."""
        if kind not in REQUEST_KINDS:
            return self._error("E_REQUEST_UNKNOWN", "unknown request kind")
        try:
            doc = self._dispatch(kind, dict(params), dict(page))
        except _QueryError as exc:
            return self._error(exc.code, exc.reason)
        except FederationError as exc:
            return self._error(exc.code, exc.reason)
        except Exception:  # defensive: no traceback or path leaves the node
            return self._error("E_INTERNAL", "read failed")
        self.calls.append((kind, dict(params)))
        return self._finalize(doc, kind)

    def _dispatch(self, kind: str, params: dict[str, Any], page: dict[str, Any]) -> dict[str, Any]:
        limit = self._page_limit(page)
        if kind == "task_detail":
            board = self._str(params, "board")
            task_id = self._str(params, "task_id")
            return tool_impl.kanban_task_detail_document(
                self.cfg, board, task_id, tmp_root=self.tmp_root
            )
        if kind == "task_comments":
            board = self._str(params, "board")
            task_id = self._str(params, "task_id")
            since = self._opt_int(params, "since")
            include_body = self._opt_bool(params, "include_body", False)
            return tool_impl.kanban_task_comments_document(
                self.cfg,
                board,
                task_id,
                since=since,
                limit=limit,
                include_body=include_body,
                offset=self._page_offset(page),
                tmp_root=self.tmp_root,
            )
        if kind == "task_events":
            board = self._str(params, "board")
            task_id_opt = self._opt_str(params, "task_id") or None
            since = self._opt_int(params, "since")
            return tool_impl.kanban_task_events_document(
                self.cfg,
                board,
                task_id_opt,
                since=since,
                limit=limit,
                offset=self._page_offset(page),
                tmp_root=self.tmp_root,
            )
        if kind == "sessions_list":
            profile = self._str(params, "profile")
            return tool_impl.sessions_list_document(
                self.cfg,
                profile,
                limit=limit,
                cursor=self._page_cursor(page),
                order=self._opt_str(params, "order") or "desc",
                since=self._opt_str(params, "since"),
                until=self._opt_str(params, "until"),
                include_archived=self._opt_bool(params, "include_archived", False),
            )
        if kind == "session_messages":
            profile = self._str(params, "profile")
            session = self._str(params, "session")
            message = self._opt_int(params, "message")
            content_offset = self._opt_int(params, "content_offset")
            content_limit = self._opt_int(params, "content_limit")
            return tool_impl.session_messages_document(
                self.cfg,
                profile,
                session,
                limit=limit,
                cursor=self._page_cursor(page),
                order=self._opt_str(params, "order") or "asc",
                role=self._opt_str(params, "role"),
                since=self._opt_str(params, "since"),
                until=self._opt_str(params, "until"),
                tools=self._opt_str(params, "tools"),
                max_chars=self._opt_int(params, "max_chars"),
                include_inactive=self._opt_bool(params, "include_inactive", False),
                message=message,
                content_offset=content_offset,
                content_limit=content_limit,
                content_token=self._opt_str(params, "content_token"),
            )
        if kind == "session_search":
            profile = self._str(params, "profile")
            query = self._str(params, "query")
            return tool_impl.session_search_document(
                self.cfg,
                profile,
                query,
                limit=limit,
                cursor=self._page_cursor(page),
                order=self._opt_str(params, "order") or "desc",
                session=self._opt_str(params, "session"),
                role=self._opt_str(params, "role"),
                since=self._opt_str(params, "since"),
                until=self._opt_str(params, "until"),
                tools=self._opt_str(params, "tools"),
                max_chars=self._opt_int(params, "max_chars"),
                include_inactive=self._opt_bool(params, "include_inactive", False),
            )
        if kind == "session_relations":
            profile = self._str(params, "profile")
            session = self._str(params, "session")
            return tool_impl.session_relations_document(self.cfg, profile, session)
        if kind == "boards_list":
            return self._boards_list(page)
        if kind == "tasks_list":
            return self._tasks_list(params, page)
        if kind == "task_summary":
            return self._task_summary(params)
        if kind == "agents_list":
            return self._agents_list(params, page, limit)
        if kind == "agent_summary":
            return self._agent_summary(params)
        if kind == "session_detail":
            return self._session_detail(params)
        if kind == "workers_list":
            return self._workers_list(params, page)
        raise _QueryError("E_REQUEST_UNKNOWN", "unknown request kind")

    # -- v1.1 new kinds --------------------------------------------------
    def _redact(self, value: Any) -> Any:
        try:
            return tool_impl._redactor(self.cfg)(value)
        except Exception:
            return value

    def _boards_list(self, page: Mapping[str, Any]) -> dict[str, Any]:
        doc = tool_impl.kanban_boards_document(self.cfg, tmp_root=self.tmp_root)
        state = str(doc.get("state", "unknown"))
        code = doc.get("code")
        reason = str(doc.get("reason", ""))
        value = _as_dict(doc.get("value"))
        raw_rows = _as_list(value.get("boards"))
        if state == "unknown" and code == "E_KANBAN_DISABLED":
            return {
                "state": "unknown",
                "code": "E_KANBAN_DISABLED",
                "reason": reason,
                "value": None,
            }
        if not raw_rows:
            # Empty allowlist is unknown/E_NOT_FOUND, never an empty successful list.
            return {"state": "unknown", "code": "E_NOT_FOUND", "reason": "not found", "value": None}
        rows: list[dict[str, Any]] = []
        for raw in raw_rows:
            if not isinstance(raw, dict):
                continue
            row_state = str(raw.get("state") or "unknown")
            rows.append(
                {
                    "board": _clip(raw.get("board"), 64),
                    "profile": _clip(raw.get("profile"), 64) or None,
                    "state": row_state,
                    "code": raw.get("code")
                    if row_state in ("ok", "empty")
                    else (raw.get("code") or "E_UNAVAILABLE"),
                    "reason": _clip(raw.get("reason") or "", 200),
                    "task_count": raw.get("task_count")
                    if raw.get("task_count") is not None
                    else None,
                    "counts_by_status": raw.get("counts_by_status")
                    if row_state in ("ok", "empty")
                    else None,
                    "last_activity_at": raw.get("last_activity_at")
                    if row_state in ("ok", "empty")
                    else None,
                    "duplicate_homes": bool(raw.get("duplicate_homes", False)),
                }
            )
        rows.sort(key=lambda r: str(r["board"]))
        cursor = self._page_cursor(page)
        if cursor is not None:
            if not cursor.startswith("b:"):
                raise _QueryError("E_SCHEMA_MISMATCH", "invalid node continuation cursor")
            last = cursor[2:]
            rows = [r for r in rows if str(r["board"]) > last]
        limit = self._page_limit(page)
        selected = rows[:limit]
        dropped = 0
        while (
            selected
            and _json_size({"count": len(selected), "dropped": 0, "boards": selected})
            > NEW_VALUE_BUDGET_BYTES
        ):
            selected = selected[:-1]
            dropped += 1
        has_more = len(rows) > len(selected)
        next_cursor = f"b:{selected[-1]['board']}" if selected and has_more else None
        states = [str(r["state"]) for r in selected]
        top_state = _worst_row_state(states)
        top_code: str | None = None
        top_reason = ""
        if not selected:
            top_state, top_code, top_reason = (
                "unknown",
                "E_NOT_FOUND",
                "not found",
            )
        elif top_state in ("unreachable", "unknown", "stale"):
            worst = next(r for r in selected if r["state"] == top_state)
            top_code = str(worst.get("code") or "E_UNAVAILABLE")
            top_reason = str(worst.get("reason") or "board could not be read")[:200]
        else:
            top_state = "ok"
        return {
            "state": top_state,
            "code": top_code,
            "reason": top_reason,
            "value": {"count": len(selected), "dropped": dropped, "boards": selected},
            "next_cursor": next_cursor,
            "has_more": has_more,
            "truncated": has_more or dropped > 0,
            "stop_evidence": None,
            "worker_state": None,
        }

    def _tasks_list(self, params: Mapping[str, Any], page: Mapping[str, Any]) -> dict[str, Any]:
        board = self._str(params, "board")
        status = self._opt_str(params, "status")
        assignee = self._opt_str(params, "assignee")
        order = self._opt_str(params, "order") or "desc"
        if order not in ("asc", "desc"):
            raise _QueryError("E_SCHEMA_MISMATCH", "params.order must be asc or desc")
        limit = self._page_limit(page)
        cursor = self._page_cursor(page)
        offset = 0
        if cursor is not None:
            if cursor.startswith("o:"):
                try:
                    offset = int(cursor[2:])
                except ValueError as exc:
                    raise _QueryError(
                        "E_SCHEMA_MISMATCH", "invalid node continuation cursor"
                    ) from exc
            else:
                raise _QueryError("E_SCHEMA_MISMATCH", "invalid node continuation cursor")
            if offset < 0:
                raise _QueryError("E_SCHEMA_MISMATCH", "invalid node continuation cursor")
        doc = tool_impl.kanban_tasks_document(
            self.cfg,
            board,
            status=status,
            assignee=assignee,
            limit=limit,
            offset=offset,
            tmp_root=self.tmp_root,
        )
        state = str(doc.get("state", "unknown"))
        code = doc.get("code")
        reason = str(doc.get("reason", ""))
        if state in ("unknown", "unreachable"):
            canonical = (
                "E_NOT_FOUND"
                if (code in _NOT_FOUND_LOCAL or state == "unreachable" and code == "E_NOT_FOUND")
                else code
            )
            if canonical not in ERROR_CODES:
                canonical = "E_INTERNAL"
            return {"state": state, "code": canonical, "reason": reason, "value": None}
        value = _as_dict(doc.get("value"))
        raw_rows = _as_list(value.get("tasks"))
        rows: list[dict[str, Any]] = [
            _project_task(r, board=board) for r in raw_rows if isinstance(r, dict)
        ]
        if order == "asc" and cursor is None:
            rows = list(reversed(rows))
        dropped_raw = value.get("dropped")
        dropped = (
            int(dropped_raw)
            if isinstance(dropped_raw, int) and not isinstance(dropped_raw, bool)
            else 0
        )
        has_more = bool(value.get("has_more", False))
        next_offset = value.get("next_offset")
        next_cursor = (
            f"o:{next_offset}"
            if has_more and isinstance(next_offset, int) and not isinstance(next_offset, bool)
            else None
        )
        if not rows and state == "empty":
            return {
                "state": "empty",
                "code": None,
                "reason": reason,
                "value": {"board": board, "count": 0, "dropped": 0, "tasks": []},
                "next_cursor": None,
                "has_more": False,
                "truncated": False,
            }
        return {
            "state": "ok" if rows else state,
            "code": None if rows else code,
            "reason": reason,
            "value": {"board": board, "count": len(rows), "dropped": dropped, "tasks": rows},
            "next_cursor": next_cursor,
            "has_more": has_more,
            "truncated": bool(value.get("truncated", False) or dropped > 0 or has_more),
        }

    def _task_summary(self, params: Mapping[str, Any]) -> dict[str, Any]:
        board = self._str(params, "board")
        task_id = self._str(params, "task_id")
        doc = tool_impl.kanban_task_detail_document(
            self.cfg, board, task_id, tmp_root=self.tmp_root
        )
        state = str(doc.get("state", "unknown"))
        if state != "ok":
            code = doc.get("code") if doc.get("code") in ERROR_CODES else "E_NOT_FOUND"
            if code in _NOT_FOUND_LOCAL:
                code = "E_NOT_FOUND"
            return {
                "state": state,
                "code": code,
                "reason": str(doc.get("reason", "")),
                "value": None,
            }
        value = _as_dict(doc.get("value"))
        row_raw = _as_dict(value.get("row")) or _as_dict(value.get("task"))
        row: dict[str, Any] = row_raw or value
        extra = {
            "comment_count": value.get("comment_count"),
            "event_count": value.get("event_count"),
            "parents_total": value.get("parents_total"),
            "children_total": value.get("children_total"),
        }
        task = _project_task(row, board=board, extra=extra)
        return {
            "state": "ok",
            "code": None,
            "reason": "",
            "value": {"task": task},
        }

    def _agents_list(
        self, params: Mapping[str, Any], page: Mapping[str, Any], limit: int
    ) -> dict[str, Any]:
        profile = self._opt_str(params, "profile")
        state_filter = params.get("state")
        if state_filter is not None and not isinstance(state_filter, list):
            raise _QueryError("E_SCHEMA_MISMATCH", "params.state must be an array")
        since = self._opt_int(params, "since")
        until = self._opt_int(params, "until")
        include_usage = self._opt_bool(params, "include_usage", True)
        order = self._opt_str(params, "order") or "desc"
        cursor = self._page_cursor(page)
        offset = 0
        if cursor is not None:
            if not cursor.startswith("o:"):
                raise _QueryError("E_SCHEMA_MISMATCH", "invalid node continuation cursor")
            try:
                offset = int(cursor[2:])
            except ValueError as exc:
                raise _QueryError("E_SCHEMA_MISMATCH", "invalid node continuation cursor") from exc
        doc = tool_impl.agents_document(
            self.cfg,
            profile=profile,
            since=str(since) if since is not None else None,
            until=str(until) if until is not None else None,
            state=state_filter,
            provider=self._opt_str(params, "provider"),
            model=self._opt_str(params, "model"),
            source=self._opt_str(params, "source"),
            include_usage=include_usage,
            order=order,
            limit=limit + offset,
        )
        state = str(doc.get("state", "unknown"))
        code = doc.get("code")
        reason = str(doc.get("reason", ""))
        if state in ("unknown", "unreachable"):
            canonical = (
                "E_NOT_FOUND"
                if code in _NOT_FOUND_LOCAL
                else (code if code in ERROR_CODES else "E_INTERNAL")
            )
            return {"state": state, "code": canonical, "reason": reason, "value": None}
        value = _as_dict(doc.get("value"))
        raw_agents = _as_list(value.get("agents")) or _as_list(value.get("rows"))
        all_rows = [_project_agent(r) for r in raw_agents if isinstance(r, dict)]
        rows = all_rows[offset : offset + limit]
        has_more = len(all_rows) > offset + len(rows)
        next_cursor = f"o:{offset + len(rows)}" if has_more else None
        if not rows and state == "empty":
            return {
                "state": "empty",
                "code": None,
                "reason": reason,
                "value": {"count": 0, "dropped": 0, "agents": []},
                "next_cursor": None,
                "has_more": False,
                "truncated": False,
            }
        return {
            "state": "ok" if rows else state,
            "code": None if rows else code,
            "reason": reason,
            "value": {"count": len(rows), "dropped": 0, "agents": rows},
            "next_cursor": next_cursor,
            "has_more": has_more,
            "truncated": has_more,
        }

    def _agent_summary(self, params: Mapping[str, Any]) -> dict[str, Any]:
        profile = self._str(params, "profile")
        session_id = self._str(params, "session_id")
        doc = tool_impl.agents_document(
            self.cfg, profile=profile, limit=PAGE_MAX_ITEMS, include_usage=True
        )
        state = str(doc.get("state", "unknown"))
        if state in ("unknown", "unreachable"):
            code = doc.get("code") if doc.get("code") in ERROR_CODES else "E_NOT_FOUND"
            if code in _NOT_FOUND_LOCAL:
                code = "E_NOT_FOUND"
            return {
                "state": state,
                "code": code,
                "reason": str(doc.get("reason", "")),
                "value": None,
            }
        value = _as_dict(doc.get("value"))
        raw_agents = _as_list(value.get("agents")) or _as_list(value.get("rows"))
        for raw in raw_agents:
            if isinstance(raw, dict) and raw.get("session_id") == session_id:
                return {
                    "state": "ok",
                    "code": None,
                    "reason": "",
                    "value": {"agent": _project_agent(raw)},
                }
        return {"state": "unknown", "code": "E_NOT_FOUND", "reason": "not found", "value": None}

    def _session_detail(self, params: Mapping[str, Any]) -> dict[str, Any]:
        profile = self._str(params, "profile")
        session_id = self._str(params, "session_id")
        doc = tool_impl.sessions_list_document(
            self.cfg, profile, limit=PAGE_MAX_ITEMS, include_archived=True
        )
        state = str(doc.get("state", "unknown"))
        if state in ("unknown", "unreachable"):
            code = doc.get("code") if doc.get("code") in ERROR_CODES else "E_NOT_FOUND"
            if code in _NOT_FOUND_LOCAL:
                code = "E_NOT_FOUND"
            return {
                "state": state,
                "code": code,
                "reason": str(doc.get("reason", "")),
                "value": None,
            }
        value = _as_dict(doc.get("value"))
        raw_sessions = _as_list(value.get("sessions")) or _as_list(value.get("rows"))
        for raw in raw_sessions:
            if isinstance(raw, dict) and (
                raw.get("id") == session_id or raw.get("session_id") == session_id
            ):
                session = _project_session(raw)
                session["profile"] = session.get("profile") or profile
                return {"state": "ok", "code": None, "reason": "", "value": {"session": session}}
        return {"state": "unknown", "code": "E_NOT_FOUND", "reason": "not found", "value": None}

    def _closed_runs(self, board: str | None, profile: str | None) -> list[dict[str, Any]]:
        import sqlite3

        rows: list[dict[str, Any]] = []
        for ref in discover_boards(self.cfg):
            if board is not None and ref.slug != board:
                continue
            if not ref.db_present:
                continue
            try:
                conn = sqlite3.connect(f"file:{ref.db_path}?mode=ro", uri=True)
                conn.row_factory = sqlite3.Row
            except Exception:
                continue
            try:
                tables = {
                    r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
                }
                if "task_runs" not in tables:
                    continue
                raw = [dict(r) for r in conn.execute("SELECT * FROM task_runs")]
            except Exception:
                raw = []
            finally:
                conn.close()
            for item in raw:
                status = str(item.get("status") or "").lower()
                ended = _epoch(item.get("ended_at"))
                if status not in TERMINAL_RUN_STATUSES or ended is None:
                    continue
                item_profile = item.get("profile")
                if profile is not None and item_profile != profile:
                    continue
                rows.append(
                    {
                        "board": ref.slug,
                        "profile": item_profile or None,
                        "task_id": _clip(item.get("task_id"), 64),
                        "run_id": _clip(item.get("run_id", item.get("id")), 64),
                        "worker_state": "stopped",
                        "liveness": None,
                        "liveness_proven": False,
                        "run_status": status,
                        "claim_started_at": _epoch(item.get("started_at")),
                        "ended_at": ended,
                        "stopped_at": ended,
                        "stop_evidence": {
                            "kind": "durable_run_record",
                            "run_status": status,
                            "ended_at": ended,
                        },
                        "reason": None,
                    }
                )
        return rows

    def _workers_list(self, params: Mapping[str, Any], page: Mapping[str, Any]) -> dict[str, Any]:
        board = self._opt_str(params, "board")
        profile = self._opt_str(params, "profile")
        task_id = self._opt_str(params, "task_id")
        run_id = self._opt_str(params, "run_id")
        include_stopped = self._opt_bool(params, "include_stopped", False)
        doc = tool_impl.kanban_workers_document(
            self.cfg, board=board, profile=profile, limit=PAGE_MAX_ITEMS, tmp_root=self.tmp_root
        )
        state = str(doc.get("state", "unknown"))
        code = doc.get("code")
        reason = str(doc.get("reason", ""))
        if state == "unknown" and code == "E_KANBAN_DISABLED":
            return {
                "state": "unknown",
                "code": "E_KANBAN_DISABLED",
                "reason": reason,
                "value": None,
            }
        value = _as_dict(doc.get("value"))
        raw_boards = _as_list(value.get("boards"))
        raw_claims = _as_list(value.get("claims"))
        board_rows = []
        for raw in raw_boards:
            if not isinstance(raw, dict):
                continue
            b_state = str(raw.get("state") or "unknown")
            board_rows.append(
                {
                    "board": _clip(raw.get("board"), 64),
                    "profile": _clip(raw.get("profile"), 64) or None,
                    "state": b_state,
                    "code": raw.get("code"),
                    "reason": _clip(raw.get("reason") or "", 200),
                    "claims": raw.get("claims") if b_state in ("ok", "empty") else None,
                    "runs_total": raw.get("runs_total") if b_state in ("ok", "empty") else None,
                    "runs_by_status": raw.get("runs_by_status")
                    if b_state in ("ok", "empty")
                    else None,
                    "last_claim_at": raw.get("last_claim_at")
                    if b_state in ("ok", "empty")
                    else None,
                    "duplicate_homes": bool(raw.get("duplicate_homes", False)),
                }
            )
        open_rows = []
        for raw in raw_claims:
            if not isinstance(raw, dict):
                continue
            if board is not None and raw.get("board") != board:
                continue
            open_rows.append(
                {
                    "board": _clip(raw.get("board"), 64),
                    "profile": _clip(raw.get("profile"), 64) or None,
                    "task_id": _clip(raw.get("task_id"), 64),
                    "run_id": _clip(raw.get("run_id", raw.get("id")), 64),
                    "worker_state": "active_claim",
                    "liveness": "claim_open",
                    "liveness_proven": False,
                    "run_status": raw.get("run_status"),
                    "claim_started_at": _epoch(raw.get("claimed_at", raw.get("started_at"))),
                    "ended_at": None,
                    "stopped_at": None,
                    "stop_evidence": None,
                    "reason": None,
                }
            )
        stopped_rows = self._closed_runs(board, profile)
        if task_id is not None:
            open_rows = [r for r in open_rows if r["task_id"] == task_id]
            stopped_rows = [r for r in stopped_rows if r["task_id"] == task_id]
        if run_id is not None:
            open_rows = [r for r in open_rows if r["run_id"] == run_id]
            stopped_rows = [r for r in stopped_rows if r["run_id"] == run_id]
        all_rows = open_rows + stopped_rows
        targeted = task_id is not None or run_id is not None
        if targeted:
            if not all_rows:
                return {
                    "state": "unknown",
                    "code": "E_NOT_FOUND",
                    "reason": "not found",
                    "value": None,
                }
            if not open_rows and stopped_rows:
                stopped = sorted(stopped_rows, key=lambda r: r["ended_at"] or 0)[-1]
                evidence = stopped["stop_evidence"]
                return {
                    "state": "stopped",
                    "code": None,
                    "reason": "durable terminal run record",
                    "value": {"count": 1, "dropped": 0, "boards": board_rows, "workers": [stopped]},
                    "stop_evidence": evidence,
                    "worker_state": "stopped",
                    "next_cursor": None,
                    "has_more": False,
                    "truncated": False,
                }
        visible = list(open_rows)
        if include_stopped or targeted:
            visible += stopped_rows
        if not visible and state == "empty" and not stopped_rows:
            return {
                "state": "empty",
                "code": None,
                "reason": reason,
                "value": {"count": 0, "dropped": 0, "boards": board_rows, "workers": []},
                "next_cursor": None,
                "has_more": False,
                "truncated": False,
            }
        if not visible and stopped_rows and not include_stopped and not targeted:
            # Stopped rows omitted; true counts remain in board aggregates.
            return {
                "state": "empty",
                "code": None,
                "reason": "no open claims; stopped workers omitted",
                "value": {"count": 0, "dropped": 0, "boards": board_rows, "workers": []},
                "next_cursor": None,
                "has_more": False,
                "truncated": False,
            }
        return {
            "state": "ok" if visible else state,
            "code": None if visible else code,
            "reason": reason,
            "value": {
                "count": len(visible),
                "dropped": 0,
                "boards": board_rows,
                "workers": visible,
            },
            "next_cursor": None,
            "has_more": False,
            "truncated": bool(value.get("truncated", False)),
        }

    def _error(self, code: str, reason: str) -> dict[str, Any]:
        if code not in ERROR_CODES:
            code = "E_INTERNAL"
        return {
            "schema_version": 1,
            "signal": "hub.query",
            "value": None,
            "state": "unknown",
            "code": code,
            "reason": reason,
            "source": "node",
            "read_at": int(time.time()),
            "next_cursor": None,
            "has_more": False,
            "truncated": False,
        }

    def _finalize(self, doc: Mapping[str, Any], kind: str) -> dict[str, Any]:
        state = str(doc.get("state", "unknown"))
        value = doc.get("value")
        value = _scrub_strings(value, self.home)
        value = self._redact(value)
        reason = _scrub_strings(str(doc.get("reason", "")), self.home)
        state, code, reason, value = _safe_code(state, doc.get("code"), reason, value)
        next_cursor: str | None = None
        has_more = False
        truncated = bool(doc.get("truncated", False))
        if "next_cursor" in doc or "has_more" in doc:
            raw_next = doc.get("next_cursor")
            if isinstance(raw_next, str) and raw_next:
                next_cursor = raw_next
            has_more = bool(doc.get("has_more", False))
        if isinstance(value, dict):
            raw_next = value.get("next_cursor")
            if next_cursor is None and isinstance(raw_next, str) and raw_next:
                next_cursor = raw_next
            has_more = has_more or bool(value.get("has_more", False))
            if has_more and next_cursor is None:
                raw_offset = value.get("next_offset")
                if isinstance(raw_offset, int) and not isinstance(raw_offset, bool):
                    next_cursor = str(raw_offset)
            truncated = truncated or bool(value.get("truncated", False))
        if not has_more:
            next_cursor = None
        envelope: dict[str, Any] = {
            "schema_version": 1,
            "signal": str(doc.get("signal", _SIGNALS.get(kind, "hub.query"))),
            "value": value,
            "state": state,
            "code": code,
            "reason": reason,
            "source": "node",
            "read_at": int(doc.get("read_at") or time.time()),
            "next_cursor": next_cursor,
            "has_more": has_more,
            "truncated": truncated,
        }
        if isinstance(doc.get("stop_evidence"), dict):
            envelope["stop_evidence"] = doc["stop_evidence"]
        if isinstance(doc.get("worker_state"), str):
            envelope["worker_state"] = doc["worker_state"]
            envelope["live"] = True
        elif kind in {
            "boards_list",
            "tasks_list",
            "task_summary",
            "agents_list",
            "agent_summary",
            "session_detail",
            "workers_list",
        }:
            envelope["live"] = state not in ("unknown",)
        return envelope


# --- continuation tokens ------------------------------------------------------------


def _params_fingerprint(params: Mapping[str, Any]) -> str:
    blob = json.dumps(
        params, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:24]


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def encode_continuation(
    secret: str,
    *,
    node_key: str,
    kind: str,
    params: Mapping[str, Any],
    node_cursor: str,
) -> str:
    """Build an opaque, tamper-evident continuation token for one query shape."""
    payload = {
        "v": 1,
        "n": node_key,
        "k": kind,
        "p": _params_fingerprint(params),
        "c": node_cursor,
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    encoded = _b64e(raw)
    mac = hmac.new(secret.encode("utf-8"), encoded.encode("ascii"), hashlib.sha256).hexdigest()[:32]
    return f"{_CURSOR_PREFIX}.{encoded}.{mac}"


def decode_continuation(
    secret: str,
    token: str,
    *,
    node_key: str,
    kind: str,
    params: Mapping[str, Any],
) -> str:
    """Validate a continuation token and return the node cursor it wraps."""
    invalid = FederationError("E_SCHEMA_MISMATCH", "invalid continuation token")
    if not isinstance(token, str):
        raise invalid
    parts = token.split(".")
    if len(parts) != 3 or parts[0] != _CURSOR_PREFIX:
        raise invalid
    expected = hmac.new(
        secret.encode("utf-8"), parts[1].encode("ascii"), hashlib.sha256
    ).hexdigest()[:32]
    if not hmac.compare_digest(parts[2], expected):
        raise invalid
    try:
        payload = json.loads(_b64d(parts[1]).decode("utf-8"))
    except Exception as exc:
        raise invalid from exc
    if not isinstance(payload, dict) or payload.get("v") != 1:
        raise invalid
    if (
        payload.get("n") != node_key
        or payload.get("k") != kind
        or payload.get("p") != _params_fingerprint(params)
    ):
        raise invalid
    cursor = payload.get("c")
    if not isinstance(cursor, str) or not cursor:
        raise invalid
    return cursor


# --- Hub-side client -----------------------------------------------------------------


@dataclass(frozen=True)
class QueryOutcome:
    """A rendered Hub query result plus whether it came from a live node answer."""

    envelope: dict[str, Any]
    responded: bool


class HubQueryClient:
    """Fetches on-demand data for one consumer token and node."""

    def __init__(
        self,
        hub: HubCore,
        consumer_token: str,
        *,
        pump: Callable[[], Any] | None = None,
        timeout_s: float = 1.0,
        sleeper: Callable[[float], None] | None = None,
    ) -> None:
        self.hub = hub
        self._token = consumer_token
        self._pump = pump
        self._timeout_s = max(0.0, float(timeout_s))
        self._sleep = sleeper or time.sleep

    # -- public API ------------------------------------------------------
    def query(self, tool: str, node_key: str, args: Mapping[str, Any]) -> dict[str, Any]:
        envelope = self._query(tool, node_key, args)
        kind = TOOL_KINDS.get(tool, "unknown")
        safe_node = node_key if isinstance(node_key, str) else ""
        try:
            payload_bytes = len(
                json.dumps(
                    envelope,
                    sort_keys=True,
                    separators=(",", ":"),
                    ensure_ascii=False,
                    default=str,
                ).encode("utf-8")
            )
        except Exception:
            payload_bytes = 0
        try:
            self.hub.audit_query(
                token=self._token,
                node_key=safe_node,
                kind=kind,
                outcome=str(envelope.get("state") or "unknown"),
                code=envelope.get("code") if isinstance(envelope.get("code"), str) else None,
                bytes_count=payload_bytes,
            )
        except Exception:
            # Audit must not turn a coded refusal into an unhandled crash, but it is
            # still attempted for every query outcome (including denials/revocations).
            pass
        return envelope

    def _query(self, tool: str, node_key: str, args: Mapping[str, Any]) -> dict[str, Any]:
        if tool not in TOOL_KINDS:
            return self._envelope(
                node_key,
                "hub.query",
                None,
                "unknown",
                "E_REQUEST_UNKNOWN",
                "unknown tool",
            )
        if not isinstance(node_key, str) or not node_key:
            return self._envelope(
                node_key if isinstance(node_key, str) else "",
                _SIGNALS[tool],
                None,
                "unknown",
                "E_SCHEMA_MISMATCH",
                "node_key must be a non-empty string",
            )
        kind = TOOL_KINDS[tool]
        limit = 50
        try:
            params, node_cursor, limit = self._build_query(tool, kind, args, node_key)
        except _QueryError as exc:
            return self._envelope(node_key, _SIGNALS[tool], None, "unknown", exc.code, exc.reason)
        except FederationError as exc:
            code = exc.code
            if code == "E_ALLOWLIST_DENIED" and kind in V11_REQUEST_KINDS:
                code = "E_NOT_FOUND"
                exc = FederationError(code, "not found")
            return self._envelope(node_key, _SIGNALS[tool], None, "unknown", code, exc.reason)
        page = (
            None
            if (
                node_cursor is None
                and kind not in V11_LISTING_KINDS
                and tool in {"fleet_task_detail", "fleet_session_relations"}
            )
            else {
                "cursor": node_cursor,
                "limit": limit,
            }
        )
        try:
            request_id = self.hub.consumer_request(
                self._token,
                node_key,
                kind,
                params,
                page=page,
                budget_bytes=PAGE_MAX_BYTES,
            )
        except FederationError as exc:
            return self._map_hub_error(node_key, tool, kind, params, exc)
        except Exception:
            return self._envelope(
                node_key, _SIGNALS[tool], None, "unknown", "E_INTERNAL", "request failed"
            )
        response = self._wait(node_key, request_id)
        if response is None:
            return self._unavailable(node_key, tool, kind)
        return self._render(node_key, tool, kind, params, response, limit=limit)

    # -- request building ------------------------------------------------
    @staticmethod
    def _req_str(args: Mapping[str, Any], key: str) -> str:
        value = args.get(key)
        if not isinstance(value, str) or not value.strip():
            raise _QueryError("E_SCHEMA_MISMATCH", f"{key} must be a non-empty string")
        return value

    @staticmethod
    def _limit(args: Mapping[str, Any]) -> int:
        raw = args.get("limit")
        if raw is None:
            return 50
        if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
            raise _QueryError("E_SCHEMA_MISMATCH", "limit must be a positive integer")
        return min(raw, PAGE_MAX_ITEMS)

    def _build_query(
        self, tool: str, kind: str, args: Mapping[str, Any], node_key: str
    ) -> tuple[dict[str, Any], str | None, int]:
        limit = self._limit(args)
        cursor = args.get("cursor")
        if cursor is not None and not isinstance(cursor, str):
            raise _QueryError("E_SCHEMA_MISMATCH", "cursor must be a string or null")
        token_cursor = cursor if isinstance(cursor, str) and cursor else None
        if tool == "fleet_task_detail":
            return (
                {"board": self._req_str(args, "board"), "task_id": self._req_str(args, "task_id")},
                None,
                limit,
            )
        if tool == "fleet_task_comments":
            params: dict[str, Any] = {
                "board": self._req_str(args, "board"),
                "task_id": self._req_str(args, "task_id"),
            }
            if args.get("since") is not None:
                params["since"] = args["since"]
            params["include_body"] = bool(args.get("include_body", False))
            node_cursor = self._resolve_cursor(token_cursor, node_key, kind, params)
            if node_cursor is None:
                raw_off = args.get("offset", 0)
                if isinstance(raw_off, int) and not isinstance(raw_off, bool) and raw_off > 0:
                    node_cursor = str(raw_off)
                elif raw_off not in (None, 0) and not isinstance(raw_off, int):
                    raise _QueryError("E_SCHEMA_MISMATCH", "offset must be a non-negative integer")
            return params, node_cursor, limit
        if tool == "fleet_task_events":
            params = {"board": self._req_str(args, "board")}
            if args.get("task_id") is not None:
                params["task_id"] = self._req_str(args, "task_id")
            if args.get("since") is not None:
                params["since"] = args["since"]
            node_cursor = self._resolve_cursor(token_cursor, node_key, kind, params)
            if node_cursor is None:
                raw_off = args.get("offset", 0)
                if isinstance(raw_off, int) and not isinstance(raw_off, bool) and raw_off > 0:
                    node_cursor = str(raw_off)
            return params, node_cursor, limit
        if tool == "fleet_sessions":
            params = {"profile": self._req_str(args, "profile")}
            for key in ("order", "since", "until"):
                if args.get(key) is not None:
                    params[key] = args[key]
            params["include_archived"] = bool(args.get("include_archived", False))
            node_cursor = self._resolve_cursor(token_cursor, node_key, kind, params)
            return params, node_cursor, limit
        if tool == "fleet_session_messages":
            params = {
                "profile": self._req_str(args, "profile"),
                "session": self._req_str(args, "session"),
            }
            for key in (
                "order",
                "role",
                "since",
                "until",
                "tools",
                "max_chars",
                "include_inactive",
                "message",
                "content_offset",
                "content_limit",
                "content_token",
            ):
                if args.get(key) is not None:
                    params[key] = args[key]
            node_cursor = self._resolve_cursor(token_cursor, node_key, kind, params)
            return params, node_cursor, limit
        if tool == "fleet_session_search":
            params = {
                "profile": self._req_str(args, "profile"),
                "query": self._req_str(args, "query"),
            }
            for key in (
                "order",
                "session",
                "role",
                "since",
                "until",
                "tools",
                "max_chars",
                "include_inactive",
            ):
                if args.get(key) is not None:
                    params[key] = args[key]
            node_cursor = self._resolve_cursor(token_cursor, node_key, kind, params)
            return params, node_cursor, limit
        if tool == "fleet_session_relations":
            return (
                {
                    "profile": self._req_str(args, "profile"),
                    "session": self._req_str(args, "session"),
                },
                None,
                limit,
            )
        if tool == "fleet_boards":
            node_cursor = self._resolve_cursor(token_cursor, node_key, kind, {}, limit)
            return {}, node_cursor, limit
        if tool == "fleet_tasks":
            params = {"board": self._req_str(args, "board")}
            for key in ("status", "assignee", "order"):
                if args.get(key) is not None:
                    params[key] = self._req_str(args, key)
            node_cursor = self._resolve_cursor(token_cursor, node_key, kind, params, limit)
            return params, node_cursor, limit
        if tool == "fleet_task_summary":
            params = {
                "board": self._req_str(args, "board"),
                "task_id": self._req_str(args, "task_id"),
            }
            return params, None, limit
        if tool == "fleet_agents":
            params = {}
            for key in (
                "profile",
                "since",
                "until",
                "state",
                "provider",
                "model",
                "source",
                "include_usage",
                "order",
            ):
                if args.get(key) is not None:
                    params[key] = args[key]
            node_cursor = self._resolve_cursor(token_cursor, node_key, kind, params, limit)
            return params, node_cursor, limit
        if tool == "fleet_agent_summary":
            params = {
                "profile": self._req_str(args, "profile"),
                "session_id": self._req_str(args, "session_id"),
            }
            return params, None, limit
        if tool == "fleet_session_detail":
            params = {
                "profile": self._req_str(args, "profile"),
                "session_id": self._req_str(args, "session_id"),
            }
            return params, None, limit
        if tool == "fleet_workers":
            params = {}
            for key in ("board", "profile", "task_id", "run_id", "include_stopped"):
                if args.get(key) is not None:
                    params[key] = args[key]
            node_cursor = self._resolve_cursor(token_cursor, node_key, kind, params, limit)
            return params, node_cursor, limit
        if tool == "fleet_sessions" and kind in V11_LISTING_KINDS:
            return {}, None, limit
        raise _QueryError("E_REQUEST_UNKNOWN", "unknown tool")

    def _resolve_cursor(
        self,
        token_cursor: str | None,
        node_key: str,
        kind: str,
        params: Mapping[str, Any],
        limit: int = 50,
    ) -> str | None:
        if token_cursor is None:
            return None
        if kind in V11_LISTING_KINDS:
            consumer_id = self.hub.consumer_identity(self._token)
            node_cursor, _payload = self.hub.consume_cursor(
                consumer_id,
                token_cursor,
                node_key=node_key,
                kind=kind,
                params=dict(params),
                limit=limit,
                profile=params.get("profile") if isinstance(params.get("profile"), str) else None,
                board=params.get("board") if isinstance(params.get("board"), str) else None,
            )
            return node_cursor
        return decode_continuation(
            self._token, token_cursor, node_key=node_key, kind=kind, params=params
        )

    # -- waiting / rendering --------------------------------------------
    def _wait(self, node_key: str, request_id: str) -> dict[str, Any] | None:
        deadline = time.monotonic() + self._timeout_s
        while True:
            if self._pump is not None:
                try:
                    self._pump()
                except Exception:
                    # Transport loss is observed through Hub node state / timeout.
                    pass
            try:
                response = self.hub.consumer_get_response(self._token, request_id)
            except FederationError:
                return None
            if response is not None:
                return response
            now = time.monotonic()
            if now >= deadline:
                try:
                    self.hub.cancel_request(request_id, "timeout")
                except FederationError:
                    pass
                return None
            self._sleep(min(0.01, max(0.0, deadline - now)))

    def _map_hub_error(
        self, node_key: str, tool: str, kind: str, params: Mapping[str, Any], exc: FederationError
    ) -> dict[str, Any]:
        signal = _SIGNALS[tool]
        if exc.code in ("E_NOT_FOUND", "E_ALLOWLIST_DENIED"):
            return self._not_found(node_key, signal)
        if exc.code == "E_AUTH_DENIED":
            if self.hub.node_status(node_key).get("state") == "revoked":
                return self._envelope(
                    node_key, signal, None, "unknown", "E_REVOKED", "node revoked"
                )
            return self._envelope(
                node_key, signal, None, "unknown", "E_AUTH_DENIED", "authentication failed"
            )
        if exc.code in ("E_RATE_LIMITED", "E_QUEUE_FULL"):
            extra: dict[str, Any] = {"retryable": True}
            if exc.retry_after_s is not None:
                extra["retry_after_s"] = exc.retry_after_s
            return self._envelope(
                node_key,
                signal,
                None,
                "unreachable",
                exc.code,
                exc.reason or exc.code,
                extra=extra,
            )
        code = exc.code if exc.code in ERROR_CODES else "E_INTERNAL"
        return self._envelope(
            node_key, signal, None, "unknown", code, exc.reason or "request failed"
        )

    def _render(
        self,
        node_key: str,
        tool: str,
        kind: str,
        params: Mapping[str, Any],
        response: Mapping[str, Any],
        *,
        limit: int = 50,
    ) -> dict[str, Any]:
        signal = _SIGNALS[tool]
        status = self.hub.node_status(node_key)
        node_state = str(status.get("state", "unknown"))
        last_good = status.get("last_good_at")
        state = str(response.get("state", "unknown"))
        code = response.get("code")
        reason = str(response.get("reason", ""))
        value = response.get("value")
        raw_code = code if isinstance(code, str) else None
        is_v11 = kind in V11_REQUEST_KINDS
        if state == "empty":
            raw_code = None
        if raw_code in _NOT_FOUND_LOCAL or (state == "unknown" and raw_code is None):
            if is_v11:
                raw_code = "E_NOT_FOUND"
                if value is None:
                    reason, value = "not found", None
            else:
                return self._not_found(node_key, signal)
        if state not in ("ok", "stale", "unreachable", "empty", "unknown", "stopped"):
            state = "unknown"
            raw_code = "E_INTERNAL"
        if node_state == "revoked":
            return self._envelope(node_key, signal, None, "unknown", "E_REVOKED", "node revoked")
        if node_state == "incompatible":
            return self._envelope(
                node_key,
                signal,
                None,
                "unknown",
                "E_PROTOCOL_VERSION_MISMATCH",
                "no common protocol version",
            )
        if node_state in ("stale", "unreachable") and state != "ok":
            state = node_state
            reason = "node state is " + node_state
            if is_v11:
                value = None
        has_more = bool(response.get("has_more", False))
        truncated = bool(response.get("truncated", False))
        node_next = response.get("next_cursor")
        next_token: str | None = None
        if has_more and isinstance(node_next, str) and node_next and state == "ok":
            if kind in V11_LISTING_KINDS:
                consumer_id = self.hub.consumer_identity(self._token)
                next_token = self.hub.issue_cursor(
                    consumer_id,
                    node_key=node_key,
                    kind=kind,
                    params=dict(params),
                    limit=limit,
                    node_cursor=node_next,
                    profile=params.get("profile")
                    if isinstance(params.get("profile"), str)
                    else None,
                    board=params.get("board") if isinstance(params.get("board"), str) else None,
                )
            else:
                next_token = encode_continuation(
                    self._token, node_key=node_key, kind=kind, params=params, node_cursor=node_next
                )
        else:
            has_more = False
        if state == "unknown" and raw_code is None:
            raw_code = "E_NOT_FOUND"
            reason = "not found"
            value = None
        final_code = raw_code if raw_code in ERROR_CODES else None
        if state in ("stale", "unreachable", "unknown") and final_code is None:
            final_code = {
                "stale": "E_STALE_BUDGET",
                "unreachable": "E_TRANSPORT_UNAVAILABLE",
                "unknown": "E_INTERNAL",
            }[state]
        if state in ("stale", "unreachable", "unknown") and is_v11 and node_state != "connected":
            value = None
            has_more = False
            next_token = None
        if state == "stopped":
            final_code = None
            has_more = False
            next_token = None
        out_value: Any = value
        if isinstance(out_value, dict) and not is_v11:
            out_value = dict(out_value)
            out_value["node_key"] = node_key
            out_value["has_more"] = has_more
            out_value["next_cursor"] = next_token
            out_value["truncated"] = truncated
            out_value.pop("next_offset", None)
        extra: dict[str, Any] = {
            "node_state": node_state,
            "last_good_at": last_good,
            "via": "hub",
        }
        if is_v11:
            extra["live"] = node_state == "connected" and state in ("ok", "empty", "stopped")
            if state == "stopped" and isinstance(response.get("stop_evidence"), dict):
                extra["stop_evidence"] = response["stop_evidence"]
            if isinstance(response.get("worker_state"), str):
                extra["worker_state"] = response["worker_state"]
        return self._envelope(
            node_key,
            signal,
            out_value,
            state,
            final_code,
            reason,
            has_more=has_more,
            next_cursor=next_token,
            truncated=truncated,
            extra=extra,
        )

    def _unavailable(self, node_key: str, tool: str, kind: str) -> dict[str, Any]:
        signal = _SIGNALS[tool]
        status = self.hub.node_status(node_key)
        node_state = str(status.get("state", "unknown"))
        last_good = status.get("last_good_at")
        snap = self.hub.node_snapshot(node_key)
        last_good_view = None
        if snap.get("revision") is not None:
            last_good_view = {
                "revision": snap.get("revision"),
                "received_at": snap.get("received_at"),
                "age_s": snap.get("age_s"),
                "state": snap.get("state"),
                "sections": snap.get("sections") or {},
            }
        value: Any = {
            "node_key": node_key,
            "last_good_at": last_good,
            "last_good": last_good_view,
        }
        is_v11 = kind in V11_REQUEST_KINDS
        if is_v11:
            value = None
        if node_state == "revoked":
            state, code, reason = "unknown", "E_REVOKED", "node revoked"
        elif node_state == "incompatible":
            state, code, reason = (
                "unknown",
                "E_PROTOCOL_VERSION_MISMATCH",
                "no common protocol version",
            )
        elif node_state == "stale":
            state, code, reason = "stale", "E_STALE_BUDGET", "node is stale"
        elif node_state in ("unreachable", "enrolling", "connected", "unknown"):
            state = "unreachable"
            code = "E_TRANSPORT_TIMEOUT"
            reason = "node did not answer before deadline"
        else:
            state, code, reason = "unknown", "E_INTERNAL", "node state unavailable"
        extra: dict[str, Any] = {
            "node_state": node_state,
            "last_good_at": last_good,
            "via": "hub",
        }
        if is_v11:
            extra["live"] = False
        return self._envelope(
            node_key,
            signal,
            value,
            state,
            code,
            reason,
            extra=extra,
        )

    def _not_found(self, node_key: str, signal: str) -> dict[str, Any]:
        return self._envelope(node_key, signal, None, "unknown", "E_NOT_FOUND", "not found")

    def _envelope(
        self,
        node_key: str,
        signal: str,
        value: Any,
        state: str,
        code: str | None,
        reason: str,
        *,
        has_more: bool = False,
        next_cursor: str | None = None,
        truncated: bool = False,
        extra: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        out: dict[str, Any] = {
            "schema_version": 1,
            "signal": signal,
            "value": value,
            "state": state,
            "code": code,
            "reason": reason,
            "source": f"hub/{node_key}" if node_key else "hub/",
            "read_at": self.hub.now(),
            "node_key": node_key,
            "via": "hub",
            "has_more": has_more,
            "next_cursor": next_cursor,
            "truncated": truncated,
        }
        if extra:
            out.update(dict(extra))
        return out
