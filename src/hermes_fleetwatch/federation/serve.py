"""Manual-start Hub HTTPS/mTLS listener (M5c slice 5, synthetic loopback only).

This module is the explicit foreground serving entry for the Hub.  It is never
imported by core/plugin code, never starts automatically, and requires explicit
absolute paths in configuration for the Hub signing key and all TLS material
(server cert/key, client CA).  The default bind is loopback ``127.0.0.1``; a
non-loopback bind is refused unless the caller passes ``allow_non_loopback=True``
(the CLI exposes this as ``--allow-non-loopback``).  Mutual TLS is mandatory:
there is no plain-HTTP or client-cert-optional mode.

The consumer bridge endpoint ``POST /v1/consumer/query`` is a local synthetic
bridge surface that authenticates a bearer consumer token issued through the
dedicated mode-0600 consumer-auth file and returns one ordinary M5c envelope.
It is NOT part of the frozen node<->Hub wire contract.  Node protocol routes
(``/v1/join`` .. ``/v1/poll``) are delegated unchanged to :class:`HubCore`.
"""

from __future__ import annotations

import ipaddress
import json
import os
import ssl
import stat
import threading
import time
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

from .config import ConfigError, FederationConfig
from .consumer_auth import load_consumer_auth
from .crypto import KeyPair, crypto_available, disabled_reason, keypair_from_seed
from .errors import FederationError, error_payload
from .hub import HubCore
from .limits import CONSUMER_RATE_LIMIT, MAX_REQUEST_BODY_BYTES
from .query import HubQueryClient
from .transport import HttpRequest, HttpResponse

__all__ = [
    "HUB_FINGERPRINT_HEADER",
    "HubServeServer",
    "build_server_tls_context",
    "create_hub_server",
    "load_hub_keypair",
    "validate_bind_host",
]

HUB_FINGERPRINT_HEADER = "X-FleetWatch-Hub-Fingerprint"
_CONSUMER_QUERY_PATH = "/v1/consumer/query"
_MAX_CONSUMER_BODY = 512 * 1024
_MAX_KEY_FILE_BYTES = 4096


def _explicit_regular_file(path: str, label: str) -> Path:
    """Require one explicit absolute regular file; reject symlinks and traversal."""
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
    if st.st_nlink != 1:
        raise ConfigError(f"{label} must have a single link")
    if st.st_uid != os.geteuid():
        raise ConfigError(f"{label} owner is invalid")
    return target


def load_hub_keypair(path: str) -> KeyPair:
    """Load one explicit mode-0600 Hub signing seed file (JSON ``{\"seed\": hex64}``).

    No generation, discovery or implicit path fallback is performed.  Errors are
    generic and never echo key material.
    """
    if not crypto_available():
        raise FederationError(
            "E_FEDERATION_DISABLED", disabled_reason() or "cryptography extra unavailable"
        )
    target = _explicit_regular_file(path, "$.federation.hub.key_file")
    try:
        st = os.lstat(target)
    except OSError as exc:  # pragma: no cover - checked above
        raise ConfigError("$.federation.hub.key_file is missing or unreadable") from exc
    if stat.S_IMODE(st.st_mode) != 0o600:
        raise ConfigError("$.federation.hub.key_file mode must be 0600")
    try:
        parent = os.lstat(target.parent)
    except OSError as exc:
        raise ConfigError("$.federation.hub.key_file parent is invalid") from exc
    if not stat.S_ISDIR(parent.st_mode):
        raise ConfigError("$.federation.hub.key_file parent is invalid")
    if stat.S_IMODE(parent.st_mode) & 0o022:
        raise ConfigError("$.federation.hub.key_file parent directory is group/world writable")
    if st.st_size > _MAX_KEY_FILE_BYTES:
        raise ConfigError("$.federation.hub.key_file is too large")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(target, flags)
    except OSError as exc:
        raise ConfigError("$.federation.hub.key_file is unreadable") from exc
    try:
        fst = os.fstat(fd)
        if (fst.st_dev, fst.st_ino) != (st.st_dev, st.st_ino):
            raise ConfigError("$.federation.hub.key_file changed during validation")
        if stat.S_IMODE(fst.st_mode) != 0o600 or fst.st_uid != os.geteuid():
            raise ConfigError("$.federation.hub.key_file mode must be 0600")
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            raw = handle.read(_MAX_KEY_FILE_BYTES + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > _MAX_KEY_FILE_BYTES:
        raise ConfigError("$.federation.hub.key_file is too large")
    try:
        obj = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise ConfigError("$.federation.hub.key_file is not valid JSON") from exc
    if not isinstance(obj, dict) or set(obj) != {"seed"}:
        raise ConfigError("$.federation.hub.key_file must contain exactly one 'seed' key")
    seed = obj.get("seed")
    if (
        not isinstance(seed, str)
        or len(seed) != 64
        or any(ch not in "0123456789abcdef" for ch in seed)
    ):
        raise ConfigError("$.federation.hub.key_file seed must be 64 lowercase hex characters")
    return keypair_from_seed(bytes.fromhex(seed))


def build_server_tls_context(cert_file: str, key_file: str, client_ca_file: str) -> ssl.SSLContext:
    """Build a mandatory mutual-TLS server context from explicit paths."""
    cert = _explicit_regular_file(cert_file, "$.federation.hub.tls_cert_file")
    key = _explicit_regular_file(key_file, "$.federation.hub.tls_key_file")
    ca = _explicit_regular_file(client_ca_file, "$.federation.hub.tls_client_ca_file")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    try:
        ctx.load_cert_chain(str(cert), str(key))
        ctx.load_verify_locations(cafile=str(ca))
    except (OSError, ssl.SSLError) as exc:
        raise ConfigError(f"invalid Hub TLS material: {type(exc).__name__}") from exc
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.check_hostname = False
    return ctx


def validate_bind_host(host: str, *, allow_non_loopback: bool = False) -> str:
    """Validate a bind host; loopback is the default and non-loopback needs a flag."""
    if not isinstance(host, str) or not host or host != host.strip():
        raise ConfigError("$.federation.hub.listen_host must be a non-empty host")
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in host):
        raise ConfigError("$.federation.hub.listen_host contains control characters")
    normalized = "127.0.0.1" if host == "localhost" else host
    try:
        parsed = ipaddress.ip_address(normalized)
    except ValueError as exc:
        raise ConfigError(
            "$.federation.hub.listen_host must be an IP address or 'localhost'"
        ) from exc
    if parsed.version == 6:
        if not parsed.is_loopback:
            if not allow_non_loopback:
                raise ConfigError(
                    "refusing to bind a non-loopback address without --allow-non-loopback"
                )
            raise ConfigError("IPv6 listen addresses are not supported by this server")
        raise ConfigError("IPv6 loopback bind is not supported; use 127.0.0.1")
    if not parsed.is_loopback and not allow_non_loopback:
        raise ConfigError(
            f"refusing to bind a non-loopback address without --allow-non-loopback ({host})"
        )
    return str(parsed)


class _HubThreadingServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        address: tuple[str, int],
        *,
        hub: HubCore,
        query_timeout_s: float,
    ) -> None:
        self.hub = hub
        self.query_timeout_s = query_timeout_s
        super().__init__(address, _ServeHandler)


class _ServeHandler(BaseHTTPRequestHandler):
    server_version = "FleetWatchHubServe/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # Never log request headers or bodies: consumer bearer tokens must not leak.
        return

    def _server(self) -> _HubThreadingServer:
        return cast(_HubThreadingServer, self.server)

    def _require_client_certificate(self) -> bool:
        try:
            peer = self.connection.getpeercert()
        except Exception:
            peer = None
        if not peer:
            self._respond(403, {"error": "E_AUTH_DENIED", "reason": "client certificate required"})
            return False
        return True

    def _respond(
        self,
        status: int,
        document: Mapping[str, Any],
        *,
        extra_headers: Mapping[str, str] | None = None,
    ) -> None:
        body = json.dumps(
            dict(document), sort_keys=True, separators=(",", ":"), ensure_ascii=True
        ).encode("utf-8")
        self._respond_bytes(
            status,
            body,
            headers={"Content-Type": "application/json", **(extra_headers or {})},
        )

    def _respond_bytes(
        self,
        status: int,
        body: bytes,
        *,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _read_body(self, limit: int) -> bytes | None:
        raw_len = self.headers.get("Content-Length", "0")
        try:
            length = int(raw_len)
        except ValueError:
            self._respond(400, {"error": "E_SCHEMA_MISMATCH", "reason": "invalid content length"})
            return None
        if length < 0 or length > limit:
            self._respond(413, {"error": "E_BODY_TOO_LARGE", "reason": "body too large"})
            return None
        return self.rfile.read(length) if length else b""

    def _dispatch_hub(self, method: str) -> None:
        body = self._read_body(MAX_REQUEST_BODY_BYTES)
        if body is None:
            return
        headers = {key: value for key, value in self.headers.items()}
        source = self.client_address[0] if self.client_address else "127.0.0.1"
        hub = self._server().hub
        response: HttpResponse = hub.handle(
            HttpRequest(
                method=method,
                path=self.path,
                headers=headers,
                body=body,
                source_key=source,
            )
        )
        payload_headers = dict(response.headers)
        payload_headers[HUB_FINGERPRINT_HEADER] = hub.hub_fingerprint
        self._respond_bytes(response.status, response.body, headers=payload_headers)

    @staticmethod
    def _bearer_token(value: str) -> str | None:
        parts = value.split(None, 1)
        if len(parts) != 2 or parts[0].lower() != "bearer":
            return None
        token = parts[1].strip()
        return token or None

    def _handle_consumer_query(self) -> None:
        body = self._read_body(_MAX_CONSUMER_BODY)
        if body is None:
            return
        hub = self._server().hub
        token = self._bearer_token(self.headers.get("Authorization", ""))
        if token is None:
            self._respond(401, {"error": "E_AUTH_DENIED", "reason": "missing consumer token"})
            return
        try:
            hub.consumer_identity(token)
        except FederationError as exc:
            status = exc.status if exc.status in (401, 403) else 401
            self._respond(status, error_payload(exc.code, "authentication failed"))
            return
        except Exception:
            self._respond(401, {"error": "E_AUTH_DENIED", "reason": "authentication failed"})
            return
        try:
            obj = json.loads(body.decode("utf-8"))
        except Exception:
            self._respond(400, {"error": "E_SCHEMA_MISMATCH", "reason": "invalid JSON body"})
            return
        if not isinstance(obj, dict) or set(obj) - {"tool", "node_key", "args"}:
            self._respond(
                400, {"error": "E_SCHEMA_MISMATCH", "reason": "body must be one request object"}
            )
            return
        tool = obj.get("tool")
        node_key = obj.get("node_key")
        args = obj.get("args", {})
        if not isinstance(tool, str) or not tool or not isinstance(node_key, str) or not node_key:
            self._respond(
                400,
                {
                    "error": "E_SCHEMA_MISMATCH",
                    "reason": "tool and node_key must be non-empty strings",
                },
            )
            return
        if not isinstance(args, dict):
            self._respond(400, {"error": "E_SCHEMA_MISMATCH", "reason": "args must be an object"})
            return
        client = HubQueryClient(hub, token, timeout_s=self._server().query_timeout_s)
        envelope = client.query(tool, node_key, args)
        self._respond(
            200,
            envelope,
            extra_headers={HUB_FINGERPRINT_HEADER: hub.hub_fingerprint},
        )

    def do_GET(self) -> None:  # noqa: N802
        if not self._require_client_certificate():
            return
        if urlsplit(self.path).path == _CONSUMER_QUERY_PATH:
            self._respond(405, {"error": "E_REQUEST_UNKNOWN", "reason": "method not allowed"})
            return
        self._dispatch_hub("GET")

    def do_POST(self) -> None:  # noqa: N802
        if not self._require_client_certificate():
            return
        if urlsplit(self.path).path == _CONSUMER_QUERY_PATH:
            self._handle_consumer_query()
            return
        self._dispatch_hub("POST")


class HubServeServer:
    """Foreground HTTPS/mTLS Hub server; explicit start/stop, never auto-started."""

    def __init__(
        self,
        hub: HubCore,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        ssl_context: ssl.SSLContext,
        query_timeout_s: float = 30.0,
        allow_non_loopback: bool = False,
    ) -> None:
        self.hub = hub
        self.bind_host = validate_bind_host(host, allow_non_loopback=allow_non_loopback)
        if isinstance(port, bool) or not isinstance(port, int) or not 0 <= port <= 65535:
            raise ConfigError("$.federation.hub.listen_port must be an integer in 0..65535")
        if ssl_context is None or ssl_context.verify_mode != ssl.CERT_REQUIRED:
            raise ConfigError("Hub serve requires a mutual-TLS context with CERT_REQUIRED")
        if query_timeout_s <= 0:
            raise ConfigError("query timeout must be positive")
        self.port = port
        self._ssl_context = ssl_context
        self._query_timeout_s = float(query_timeout_s)
        self._server: _HubThreadingServer | None = None
        self._thread: threading.Thread | None = None
        self.host = self.bind_host

    @property
    def started(self) -> bool:
        return self._server is not None

    @property
    def base_url(self) -> str:
        if self._server is None:
            raise RuntimeError("Hub server is not started")
        return f"https://{self.host}:{self.port}"

    def start(self) -> HubServeServer:
        if self._server is not None:
            return self
        server = _HubThreadingServer(
            (self.bind_host, self.port),
            hub=self.hub,
            query_timeout_s=self._query_timeout_s,
        )
        server.socket = self._ssl_context.wrap_socket(server.socket, server_side=True)
        self.port = int(server.server_address[1])
        thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.05},
            name="fleetwatch-hub-serve",
            daemon=True,
        )
        thread.start()
        self._server = server
        self._thread = thread
        return self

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

    def serve_forever(self) -> None:
        if not self.started:
            self.start()
        server = self._server
        if server is None:
            return
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            pass
        finally:
            self.stop()

    def __enter__(self) -> HubServeServer:
        return self.start()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop()


def create_hub_server(
    cfg: FederationConfig,
    *,
    allow_non_loopback: bool = False,
    hub_keypair: KeyPair | None = None,
    store_path: str | Path | None = None,
    clock: Any = None,
    query_timeout_s: float | None = None,
) -> tuple[HubCore, HubServeServer]:
    """Build the Hub + server from explicit config; the caller owns start/stop/close."""
    cfg.require_enabled()
    if not crypto_available():
        raise FederationError(
            "E_FEDERATION_DISABLED", disabled_reason() or "cryptography extra unavailable"
        )
    if hub_keypair is None:
        if not cfg.hub_key_file:
            raise ConfigError("$.federation.hub.key_file is required for Hub serve")
        hub_keypair = load_hub_keypair(cfg.hub_key_file)
    missing_tls = [
        name
        for name, value in (
            ("tls_cert_file", cfg.hub_tls_cert_file),
            ("tls_key_file", cfg.hub_tls_key_file),
            ("tls_client_ca_file", cfg.hub_tls_client_ca_file),
        )
        if not value
    ]
    if missing_tls:
        raise ConfigError(
            "$.federation.hub." + missing_tls[0] + " is required for Hub serve (mutual TLS)"
        )
    ssl_context = build_server_tls_context(
        cfg.hub_tls_cert_file, cfg.hub_tls_key_file, cfg.hub_tls_client_ca_file
    )
    host = validate_bind_host(cfg.listen_host, allow_non_loopback=allow_non_loopback)
    if not cfg.consumer_auth_file:
        raise ConfigError("$.federation.consumer.auth_file is required for Hub serve")
    try:
        consumer_auth = load_consumer_auth(cfg.consumer_auth_file)
    except FederationError as exc:
        raise ConfigError(f"consumer auth invalid: {exc.code}: {exc.reason}") from exc
    scopes = cfg.hub_consumers.get(consumer_auth.consumer_id)
    if scopes is None:
        raise ConfigError(
            "$.federation.hub.consumers must define scopes for consumer "
            f"{consumer_auth.consumer_id}"
        )
    hub = HubCore.from_config(
        cfg,
        hub_keypair=hub_keypair,
        store_path=store_path,
        clock=clock,
        poll_waiter=time.sleep,
    )
    try:
        rate = scopes.get("rate_limit_per_min", CONSUMER_RATE_LIMIT)
        hub.register_consumer(
            consumer_auth.consumer_id,
            consumer_auth.token,
            dict(scopes),
            rate_limit_per_min=int(rate),
        )
        timeout = float(cfg.query_timeout_s if query_timeout_s is None else query_timeout_s)
        server = HubServeServer(
            hub,
            host=host,
            port=cfg.listen_port,
            ssl_context=ssl_context,
            query_timeout_s=timeout,
            allow_non_loopback=allow_non_loopback,
        )
    except Exception:
        hub.close()
        raise
    return hub, server
