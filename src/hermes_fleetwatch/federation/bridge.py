"""MCP-facing HTTP bridge to one manual-start Hub (M5c slice 5).

The bridge is the concrete ``hub_query`` provider injected into the existing MCP
server when a dedicated consumer-auth file is configured.  It sends one bounded
JSON request over HTTPS with mandatory mutual TLS to ``POST /v1/consumer/query``
on the explicit Hub URL, pin-checks the Hub signing-key fingerprint header, and
returns the Hub's ordinary envelope.

Fail-closed rule: any transport, TLS, auth or parse failure yields a coded
envelope with ``state="unreachable"`` (transport/timeout) or ``state="unknown"``
(auth/config/protocol) and ``value=None`` — never ``empty`` and never a local read.
The consumer token never appears in errors, summaries or output.
"""

from __future__ import annotations

import http.client
import json
import os
import ssl
import stat
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .config import ConfigError
from .consumer_auth import ConsumerAuth
from .errors import ERROR_CODES
from .query import _SIGNALS

__all__ = ["HubHttpBridge", "build_http_bridge", "build_client_tls_context"]

HUB_FINGERPRINT_HEADER = "X-FleetWatch-Hub-Fingerprint"
_MAX_RESPONSE_BYTES = 4 * 1024 * 1024


def _explicit_regular_file(path: str, label: str) -> Path:
    if not isinstance(path, str) or not path or not os.path.isabs(path):
        raise ConfigError(f"{label} must be an explicit absolute path")
    if ".." in path.split("/"):
        raise ConfigError(f"{label} must not contain '..'")
    target = Path(path)
    try:
        st = os.lstat(target)
    except OSError as exc:
        raise ConfigError(f"{label} is missing or unreadable") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise ConfigError(f"{label} must be a regular file")
    if st.st_uid != os.geteuid():
        raise ConfigError(f"{label} owner is invalid")
    return target


def build_client_tls_context(ca_file: str, cert_file: str, key_file: str) -> ssl.SSLContext:
    """Mutual-TLS client context from explicit CA / client cert / client key paths."""
    ca = _explicit_regular_file(ca_file, "consumer TLS CA file")
    cert = _explicit_regular_file(cert_file, "consumer TLS client cert file")
    key = _explicit_regular_file(key_file, "consumer TLS client key file")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.check_hostname = True
    try:
        ctx.load_verify_locations(cafile=str(ca))
        ctx.load_cert_chain(str(cert), str(key))
    except (OSError, ssl.SSLError) as exc:
        raise ConfigError(f"invalid consumer TLS material: {type(exc).__name__}") from exc
    return ctx


class HubHttpBridge:
    """Duck-typed Hub query provider: ``query(tool, node_key, args) -> envelope``."""

    def __init__(
        self,
        *,
        hub_url: str,
        hub_fingerprint: str,
        token: str,
        consumer_id: str = "",
        ssl_context: ssl.SSLContext | None = None,
        tls_error: str | None = None,
        timeout_s: float = 30.0,
    ) -> None:
        parsed = urlsplit(hub_url)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or not parsed.path.startswith("/v1")
        ):
            raise ConfigError("hub_url must be an explicit https:// URL under /v1")
        self.host = parsed.hostname
        self.port = parsed.port or 443
        self.query_path = parsed.path.rstrip("/") + "/consumer/query"
        self.hub_url = hub_url
        self.hub_fingerprint = hub_fingerprint
        self.consumer_id = consumer_id
        self._token = token
        self._ssl_context = ssl_context
        self.tls_error = tls_error
        self.timeout_s = float(timeout_s)
        self._tls_ready = ssl_context is not None and tls_error is None

    @property
    def tls_ready(self) -> bool:
        return self._tls_ready

    def summary(self) -> dict[str, Any]:
        return {
            "configured": True,
            "consumer_id": self.consumer_id or None,
            "tls_ready": self.tls_ready,
            "timeout_s": self.timeout_s,
            **({"refusal": self.tls_error} if self.tls_error else {}),
        }

    def _envelope(
        self,
        tool: str,
        node_key: str,
        state: str,
        code: str | None,
        reason: str,
        *,
        extra: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        out: dict[str, Any] = {
            "schema_version": 1,
            "signal": _SIGNALS.get(tool, "hub.query"),
            "value": None,
            "state": state,
            "code": code,
            "reason": reason,
            "source": f"hub/{node_key}" if node_key else "hub/",
            "read_at": int(time.time()),
            "node_key": node_key,
            "via": "hub",
            "has_more": False,
            "next_cursor": None,
            "truncated": False,
        }
        if extra:
            out.update(dict(extra))
        return out

    def query(self, tool: str, node_key: str, args: Mapping[str, Any]) -> dict[str, Any]:
        if not self._tls_ready or self._ssl_context is None:
            return self._envelope(
                tool,
                node_key,
                "unknown",
                "E_AUTH_CONFIG_INVALID",
                self.tls_error or "consumer TLS configuration is incomplete",
            )
        body = json.dumps(
            {"tool": tool, "node_key": node_key, "args": dict(args or {})},
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode("utf-8")
        if len(body) > 256 * 1024:
            return self._envelope(
                tool, node_key, "unknown", "E_BODY_TOO_LARGE", "query body exceeds 256 KiB"
            )
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self._token}",
            "Content-Length": str(len(body)),
        }
        try:
            conn = http.client.HTTPSConnection(
                self.host,
                self.port,
                timeout=self.timeout_s,
                context=self._ssl_context,
            )
            try:
                conn.request("POST", self.query_path, body=body, headers=headers)
                response = conn.getresponse()
                status = int(response.status)
                payload = response.read(_MAX_RESPONSE_BYTES + 1)
                response_headers = {key.lower(): value for key, value in response.getheaders()}
            finally:
                conn.close()
        except Exception:
            return self._envelope(
                tool,
                node_key,
                "unreachable",
                "E_TRANSPORT_UNAVAILABLE",
                "hub is unreachable",
            )
        if len(payload) > _MAX_RESPONSE_BYTES:
            return self._envelope(
                tool, node_key, "unknown", "E_BODY_TOO_LARGE", "hub response is too large"
            )
        fingerprint = response_headers.get(HUB_FINGERPRINT_HEADER.lower(), "")
        if fingerprint.removeprefix("sha256:") != self.hub_fingerprint.removeprefix("sha256:"):
            return self._envelope(
                tool,
                node_key,
                "unknown",
                "E_AUTH_DENIED",
                "hub fingerprint mismatch",
            )
        try:
            document = json.loads(payload.decode("utf-8"))
        except Exception:
            return self._envelope(
                tool, node_key, "unknown", "E_INTERNAL", "hub response is not valid JSON"
            )
        if status == 200 and isinstance(document, dict):
            state = document.get("state")
            if state in ("ok", "empty", "stopped", "stale", "unreachable", "unknown"):
                return document
            return self._envelope(
                tool, node_key, "unknown", "E_INTERNAL", "hub response envelope is invalid"
            )
        error_code = None
        if isinstance(document, dict) and isinstance(document.get("error"), str):
            error_code = document.get("error")
        elif isinstance(document, dict) and isinstance(document.get("code"), str):
            error_code = document.get("code")
        if error_code not in ERROR_CODES:
            error_code = "E_AUTH_DENIED" if status in (401, 403) else "E_INTERNAL"
        state = "unreachable" if status in (429, 503, 504) else "unknown"
        return self._envelope(tool, node_key, state, str(error_code), "hub query refused")


def build_http_bridge(
    auth: ConsumerAuth,
    *,
    ca_file: str | None = None,
    cert_file: str | None = None,
    key_file: str | None = None,
    timeout_s: float = 30.0,
) -> HubHttpBridge:
    """Construct the bridge provider; incomplete TLS fails closed on every query."""
    ssl_context: ssl.SSLContext | None = None
    tls_error: str | None = None
    if not (ca_file and cert_file and key_file):
        tls_error = "consumer TLS paths are required (CA, client cert, client key)"
    else:
        try:
            ssl_context = build_client_tls_context(ca_file, cert_file, key_file)
        except ConfigError as exc:
            tls_error = str(exc)
            ssl_context = None
    return HubHttpBridge(
        hub_url=auth.hub_url,
        hub_fingerprint=auth.hub_fingerprint,
        token=auth.token,
        consumer_id=auth.consumer_id,
        ssl_context=ssl_context,
        tls_error=tls_error,
        timeout_s=timeout_s,
    )
