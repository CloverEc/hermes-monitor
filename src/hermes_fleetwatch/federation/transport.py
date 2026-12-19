"""Injectable transport primitives and in-process synthetic transport."""

from __future__ import annotations

import http.client
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol
from urllib.parse import urlsplit


@dataclass(frozen=True)
class HttpRequest:
    method: str
    path: str
    headers: dict[str, str]
    body: bytes
    source_key: str = "127.0.0.1"


@dataclass
class HttpResponse:
    status: int
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""


class Transport(Protocol):
    def send(
        self, method: str, path: str, headers: Mapping[str, str], body: bytes
    ) -> HttpResponse: ...


class InProcessTransport:
    """Calls a Hub's handle() directly; no sockets, no network, synthetic loopback."""

    def __init__(self, hub: Any, *, source_key: str = "127.0.0.1") -> None:
        self.hub = hub
        self.source_key = source_key
        self.requests: list[tuple[str, str, dict[str, str], bytes]] = []
        self.responses: list[HttpResponse] = []

    def send(self, method: str, path: str, headers: Mapping[str, str], body: bytes) -> HttpResponse:
        hdrs = dict(headers)
        self.requests.append((method, path, hdrs, bytes(body)))
        response = self.hub.handle(
            HttpRequest(
                method=method.upper(),
                path=path,
                headers=hdrs,
                body=bytes(body),
                source_key=self.source_key,
            )
        )
        self.responses.append(response)
        return response


class HttpsTransport:
    """Explicit HTTPS client transport for one pinned Hub origin (no discovery).

    The caller supplies the TLS context (mutual TLS with an explicit CA pin built by
    :func:`hermes_fleetwatch.federation.bridge.build_client_tls_context`).  This
    transport never listens and never follows redirects.  It is used by the manual
    node-side helpers (``federation join`` / ``federation node-run``) and by synthetic
    loopback tests; URL validation is limited to an explicit ``https://`` origin with
    an optional ``/v1`` base path.
    """

    def __init__(self, base_url: str, *, ssl_context: Any, timeout: float = 35.0) -> None:
        parsed = urlsplit(base_url)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or parsed.path not in ("", "/", "/v1")
        ):
            raise ValueError("https transport requires an explicit https://host[:port][/v1] URL")
        self.host = parsed.hostname
        self.port = int(parsed.port or 443)
        self._ssl_context = ssl_context
        self.timeout = float(timeout)
        self.requests: list[tuple[str, str]] = []

    def send(self, method: str, path: str, headers: Mapping[str, str], body: bytes) -> HttpResponse:
        if not isinstance(path, str) or not path.startswith("/"):
            raise ValueError("request path must start with '/'")
        self.requests.append((method.upper(), path))
        conn = http.client.HTTPSConnection(
            self.host, self.port, timeout=self.timeout, context=self._ssl_context
        )
        try:
            conn.request(method.upper(), path, body=bytes(body), headers=dict(headers))
            response = conn.getresponse()
            payload = response.read()
            resp_headers = {key: value for key, value in response.getheaders()}
            return HttpResponse(status=int(response.status), headers=resp_headers, body=payload)
        finally:
            conn.close()
