"""Bearer-token gate for the optional StreamableHTTP transport (DESIGN §6.2).

Rules, in order:

1. The token is read from the environment variable named by ``http.auth_env`` (default
   ``HERMES_FLEETWATCH_TOKEN``). It is never read from a file, never logged, and
   ``auth.json`` is never opened.
2. Listing on a non-loopback host is refused unless a token *and* the explicit
   ``--i-know-this-is-public`` acknowledgement are both present — a typo must not silently
   publish a fleet reader on ``0.0.0.0``. Binding loopback without a token needs the
   ``--insecure`` flag, which is the local-development path.
3. When a token is configured, every request must carry ``Authorization: Bearer <token>``
   compared with :func:`hmac.compare_digest`; anything else gets ``401`` with no detail
   about whether the token was wrong or missing.

``stdio`` is unaffected: a process's stdin/stdout already belongs to the caller that
launched it, so there is nothing to authenticate.
"""

from __future__ import annotations

import hmac
import json
import os
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from typing import Any, Final

__all__ = [
    "AUTH_HEADER",
    "BearerAuthMiddleware",
    "HttpAuth",
    "is_loopback",
    "resolve_http_auth",
]

AUTH_HEADER: Final = b"authorization"
_LOOPBACK: Final = frozenset({"127.0.0.1", "::1", "localhost"})

Scope = dict[str, Any]
Message = dict[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]


def is_loopback(host: str) -> bool:
    """True for the loopback spellings we accept as "this machine"."""
    return host.strip().lower() in _LOOPBACK or host.strip().lower().startswith("127.")


@dataclass(frozen=True)
class HttpAuth:
    """Resolved HTTP listener decision: either a token, or an explicit unauthenticated local run."""

    token: str | None
    insecure: bool
    host: str

    @property
    def requires_token(self) -> bool:
        return self.token is not None


class HttpAuthError(Exception):
    """The configuration asks for a listener that cannot be started safely."""


def resolve_http_auth(
    host: str,
    auth_env: str,
    *,
    insecure: bool = False,
    allow_public: bool = False,
    environ: dict[str, str] | None = None,
) -> HttpAuth:
    """Decide whether the HTTP listener may start (see module docstring).

    Args:
        host: bind host.
        auth_env: environment variable holding the bearer token.
        insecure: permit an *unauthenticated* listener; loopback only.
        allow_public: the operator's explicit ``--i-know-this-is-public`` acknowledgement,
            required for any non-loopback bind (DESIGN §6.2).

    Raises:
        HttpAuthError: non-loopback bind without token or without acknowledgement, or a
            loopback bind with neither a token nor ``insecure``.
    """
    source = os.environ if environ is None else environ
    token = (source.get(auth_env) or "").strip() or None
    if token is not None:
        if not is_loopback(host) and not allow_public:
            raise HttpAuthError(
                f"refusing to listen on non-loopback host {host!r} without --i-know-this-is-public"
            )
        return HttpAuth(token=token, insecure=insecure, host=host)
    if is_loopback(host) and insecure:
        return HttpAuth(token=None, insecure=True, host=host)
    if not is_loopback(host):
        raise HttpAuthError(
            f"refusing to start the HTTP transport on non-loopback host {host!r} without a "
            f"bearer token: set {auth_env}"
        )
    raise HttpAuthError(
        f"refusing to start the HTTP transport without a bearer token: set {auth_env} "
        "(or pass --insecure to listen unauthenticated on loopback only)"
    )


def _unauthorized_headers() -> list[tuple[bytes, bytes]]:
    body = json.dumps({"error": "unauthorized"}).encode()
    return [
        (b"content-type", b"application/json"),
        (b"www-authenticate", b'Bearer realm="hermes-fleetwatch"'),
        (b"content-length", str(len(body)).encode()),
    ]


class BearerAuthMiddleware:
    """Minimal ASGI middleware; no framework types, so it is unit-testable as-is."""

    def __init__(self, app: ASGIApp, token: str) -> None:
        self.app = app
        self._token = token.encode()
        self._headers = _unauthorized_headers()
        self._body = json.dumps({"error": "unauthorized"}).encode()

    def _authorised(self, scope: Scope) -> bool:
        headers: Iterable[tuple[bytes, bytes]] = scope.get("headers") or ()
        presented = b""
        for name, value in headers:
            if name.lower() == AUTH_HEADER:
                presented = value
                break
        scheme, _, credentials = presented.partition(b" ")
        if scheme.lower() != b"bearer" or not credentials:
            return False
        # Constant-time compare: length differences still return False, but the timing of
        # a same-length near-miss does not leak how many bytes matched.
        return hmac.compare_digest(credentials, self._token)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http" or self._authorised(scope):
            await self.app(scope, receive, send)
            return
        await send(
            {
                "type": "http.response.start",
                "status": 401,
                "headers": self._headers,
            }
        )
        await send({"type": "http.response.body", "body": self._body})
