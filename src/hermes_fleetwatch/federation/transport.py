"""Injectable transport primitives and in-process synthetic transport."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol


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
