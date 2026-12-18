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
from pathlib import Path
from typing import Any, Final

from hermes_fleetwatch.core.config import Config
from hermes_fleetwatch.core.kanban_ro import (
    KANBAN_SIGNAL_TASK_COMMENTS,
    KANBAN_SIGNAL_TASK_DETAIL,
    KANBAN_SIGNAL_TASK_EVENTS,
)
from hermes_fleetwatch.core.sessions import SIGNALS as SESSION_SIGNALS
from hermes_fleetwatch.mcp_server import tools as tool_impl

from .errors import ERROR_CODES, FederationError
from .hub import HubCore
from .limits import PAGE_MAX_BYTES, PAGE_MAX_ITEMS
from .schemas import REQUEST_KINDS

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
}

_SIGNALS: Final[dict[str, str]] = {
    "fleet_task_detail": KANBAN_SIGNAL_TASK_DETAIL,
    "fleet_task_comments": KANBAN_SIGNAL_TASK_COMMENTS,
    "fleet_task_events": KANBAN_SIGNAL_TASK_EVENTS,
    "fleet_sessions": SESSION_SIGNALS["list"],
    "fleet_session_messages": SESSION_SIGNALS["messages"],
    "fleet_session_search": SESSION_SIGNALS["search"],
    "fleet_session_relations": SESSION_SIGNALS["relations"],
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
    if state not in ("ok", "stale", "unreachable", "empty", "unknown"):
        state = "unknown"
    raw_code = code if isinstance(code, str) else None
    if state == "empty":
        return "empty", None, reason, value
    if raw_code in _NOT_FOUND_LOCAL:
        return "unknown", "E_NOT_FOUND", "not found", None
    if state == "unknown" and raw_code is None:
        return "unknown", "E_NOT_FOUND", "not found", None
    if state in ("ok", "empty"):
        return state, raw_code if raw_code in ERROR_CODES else None, reason, value
    if raw_code in ERROR_CODES:
        return state, raw_code, reason, value
    fallback = {
        "stale": "E_STALE_BUDGET",
        "unreachable": "E_TRANSPORT_UNAVAILABLE",
        "unknown": "E_INTERNAL",
    }[state]
    return state, fallback, reason or state, value if state != "unknown" else None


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
        raise _QueryError("E_REQUEST_UNKNOWN", "unknown request kind")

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
        reason = _scrub_strings(str(doc.get("reason", "")), self.home)
        state, code, reason, value = _safe_code(state, doc.get("code"), reason, value)
        next_cursor: str | None = None
        has_more = False
        truncated = bool(doc.get("truncated", False))
        if isinstance(value, dict):
            raw_next = value.get("next_cursor")
            if isinstance(raw_next, str) and raw_next:
                next_cursor = raw_next
            has_more = bool(value.get("has_more", False))
            if has_more and next_cursor is None:
                raw_offset = value.get("next_offset")
                if isinstance(raw_offset, int) and not isinstance(raw_offset, bool):
                    next_cursor = str(raw_offset)
            truncated = truncated or bool(value.get("truncated", False))
        if not has_more:
            next_cursor = None
        return {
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
        try:
            params, node_cursor, limit = self._build_query(tool, kind, args, node_key)
        except _QueryError as exc:
            return self._envelope(node_key, _SIGNALS[tool], None, "unknown", exc.code, exc.reason)
        except FederationError as exc:
            return self._envelope(node_key, _SIGNALS[tool], None, "unknown", exc.code, exc.reason)
        page = (
            None
            if node_cursor is None and tool in {"fleet_task_detail", "fleet_session_relations"}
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
        return self._render(node_key, tool, kind, params, response)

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
        raise _QueryError("E_REQUEST_UNKNOWN", "unknown tool")

    def _resolve_cursor(
        self,
        token_cursor: str | None,
        node_key: str,
        kind: str,
        params: Mapping[str, Any],
    ) -> str | None:
        if token_cursor is None:
            return None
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
        if state == "empty":
            raw_code = None
        if raw_code in _NOT_FOUND_LOCAL or (state == "unknown" and raw_code is None):
            return self._not_found(node_key, signal)
        if state not in ("ok", "stale", "unreachable", "empty", "unknown"):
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
                "E_PROTOCOL_UNSUPPORTED",
                "no common protocol version",
            )
        if node_state in ("stale", "unreachable") and state != "ok":
            state = node_state
            code = "E_STALE_BUDGET" if node_state == "stale" else "E_TRANSPORT_TIMEOUT"
            reason = "node state is " + node_state
        has_more = bool(response.get("has_more", False))
        truncated = bool(response.get("truncated", False))
        node_next = response.get("next_cursor")
        next_token: str | None = None
        if has_more and isinstance(node_next, str) and node_next:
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
        out_value: Any = value
        if isinstance(out_value, dict):
            out_value = dict(out_value)
            out_value["node_key"] = node_key
            out_value["has_more"] = has_more
            out_value["next_cursor"] = next_token
            out_value["truncated"] = truncated
            out_value.pop("next_offset", None)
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
            extra={"node_state": node_state, "last_good_at": last_good, "via": "hub"},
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
        value: dict[str, Any] = {
            "node_key": node_key,
            "last_good_at": last_good,
            "last_good": last_good_view,
        }
        if node_state == "revoked":
            state, code, reason = "unknown", "E_REVOKED", "node revoked"
        elif node_state == "incompatible":
            state, code, reason = "unknown", "E_PROTOCOL_UNSUPPORTED", "no common protocol version"
        elif node_state == "stale":
            state, code, reason = "stale", "E_STALE_BUDGET", "node is stale"
        elif node_state in ("unreachable", "enrolling", "connected", "unknown"):
            state = "unreachable"
            code = "E_TRANSPORT_TIMEOUT"
            reason = "node did not answer before deadline"
        else:
            state, code, reason = "unknown", "E_INTERNAL", "node state unavailable"
        return self._envelope(
            node_key,
            signal,
            value,
            state,
            code,
            reason,
            extra={"node_state": node_state, "last_good_at": last_good, "via": "hub"},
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
