"""Test-only stdlib loopback HTTP framing for the Hub core.

Nothing here listens until a caller explicitly constructs :class:`LoopbackHubServer`.
The server always binds ``127.0.0.1`` on an ephemeral port, and the client transport
refuses any host other than ``127.0.0.1``.  This validates HTTP/1.1 framing only; it is
not a deployment server (TLS/Serve/tailnet are M5d/M5e concerns).
"""

from __future__ import annotations

import http.client
import threading
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

from .transport import HttpRequest, HttpResponse

__all__ = ["LoopbackHttpTransport", "LoopbackHubServer"]

_ALLOWED_HOST = "127.0.0.1"
_MAX_LOOPBACK_BODY = 1024 * 1024


class _Handler(BaseHTTPRequestHandler):
    server_version = "FleetWatchLoopback/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _dispatch(self, method: str) -> None:
        raw_len = self.headers.get("Content-Length", "0")
        try:
            length = int(raw_len)
        except ValueError:
            self.send_error(400, "invalid Content-Length")
            return
        if length < 0 or length > _MAX_LOOPBACK_BODY:
            self.send_error(413, "body too large")
            return
        body = self.rfile.read(length) if length else b""
        headers = {key: value for key, value in self.headers.items()}
        source = self.client_address[0] if self.client_address else _ALLOWED_HOST
        hub = self.server.hub  # type: ignore[attr-defined]
        response: HttpResponse = hub.handle(
            HttpRequest(
                method=method.upper(),
                path=self.path,
                headers=headers,
                body=body,
                source_key=source,
            )
        )
        self.send_response(response.status)
        for key, value in response.headers.items():
            self.send_header(key, value)
        if response.status != 204:
            self.send_header("Content-Length", str(len(response.body)))
        else:
            self.send_header("Content-Length", "0")
        self.end_headers()
        if response.status != 204 and response.body:
            self.wfile.write(response.body)

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")


class _LoopbackServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], hub: Any) -> None:
        self.hub = hub
        super().__init__(address, _Handler)


class LoopbackHubServer:
    """Owns a 127.0.0.1-only ephemeral HTTP server for tests/manual synthetic demos."""

    def __init__(
        self,
        hub: Any,
        *,
        host: str = _ALLOWED_HOST,
        port: int = 0,
        ssl_context: Any = None,
    ) -> None:
        if host != _ALLOWED_HOST:
            raise ValueError("loopback server may bind only 127.0.0.1")
        if port != 0:
            # Ephemeral-only keeps parallel tests from colliding and avoids implying a service.
            raise ValueError("loopback server uses an ephemeral port (port=0)")
        self.hub = hub
        self._ssl_context = ssl_context
        self._server: _LoopbackServer | None = None
        self._thread: threading.Thread | None = None
        self.host = host
        self.port: int | None = None

    def start(self) -> LoopbackHubServer:
        if self._server is not None:
            return self
        server = _LoopbackServer((self.host, 0), self.hub)
        if self._ssl_context is not None:
            server.socket = self._ssl_context.wrap_socket(server.socket, server_side=True)
        self.port = int(server.server_address[1])
        thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.05},
            name="fleetwatch-loopback-hub",
            daemon=True,
        )
        thread.start()
        self._server = server
        self._thread = thread
        return self

    @property
    def base_url(self) -> str:
        if self.port is None:
            raise RuntimeError("loopback server is not started")
        scheme = "https" if self._ssl_context is not None else "http"
        return f"{scheme}://{self.host}:{self.port}"

    def stop(self) -> None:
        server = self._server
        thread = self._thread
        self._server = None
        self._thread = None
        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None:
            thread.join(timeout=5.0)
        self.port = None

    def __enter__(self) -> LoopbackHubServer:
        return self.start()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop()


class LoopbackHttpTransport:
    """HTTP/1.1 client transport restricted to a 127.0.0.1 loopback server."""

    def __init__(self, base_url: str, *, timeout: float = 35.0, ssl_context: Any = None) -> None:
        parsed = urlsplit(base_url)
        if parsed.scheme not in ("http", "https"):
            raise ValueError("loopback transport requires http(s)://127.0.0.1:<port>")
        if parsed.hostname != _ALLOWED_HOST:
            raise ValueError("loopback transport may connect only to 127.0.0.1")
        if parsed.port is None:
            raise ValueError("loopback transport requires an explicit port")
        self.scheme = parsed.scheme
        self._ssl_context = ssl_context
        self.host = _ALLOWED_HOST
        self.port = int(parsed.port)
        self.timeout = float(timeout)
        self.requests: list[tuple[str, str]] = []

    def send(self, method: str, path: str, headers: Mapping[str, str], body: bytes) -> HttpResponse:
        if not isinstance(path, str) or not path.startswith("/"):
            raise ValueError("request path must start with '/'")
        self.requests.append((method.upper(), path))
        if self.scheme == "https":
            conn: http.client.HTTPConnection = http.client.HTTPSConnection(
                self.host, self.port, timeout=self.timeout, context=self._ssl_context
            )
        else:
            conn = http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)
        try:
            conn.request(method.upper(), path, body=bytes(body), headers=dict(headers))
            response = conn.getresponse()
            payload = response.read()
            resp_headers = {key: value for key, value in response.getheaders()}
            return HttpResponse(status=int(response.status), headers=resp_headers, body=payload)
        finally:
            conn.close()
