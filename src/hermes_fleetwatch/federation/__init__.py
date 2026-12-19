"""M5 federation core (protocol v1.0, synthetic loopback only).

This package is standard-library only on import.  Ed25519 operations live behind the
optional ``cryptography`` extra (``hermes-fleetwatch[federation]``) and are loaded
lazily by :mod:`hermes_fleetwatch.federation.crypto`.  The plugin/core paths never
import this package, so a missing extra only disables federation
(``E_FEDERATION_DISABLED``) and leaves local monitoring unchanged.
"""

from __future__ import annotations

from .clock import Clock, FakeClock, SystemClock
from .config import ConfigError, FederationConfig
from .errors import FederationError
from .hub import HubCore
from .node import NodeAllowlist, NodeClient, NodeIdentity, NodeStatus, synthetic_identity
from .transport import HttpRequest, HttpResponse, InProcessTransport, Transport

__all__ = [
    "Clock",
    "ConfigError",
    "FakeClock",
    "FederationConfig",
    "FederationError",
    "HttpRequest",
    "HttpResponse",
    "HubCore",
    "InProcessTransport",
    "NodeAllowlist",
    "NodeClient",
    "NodeIdentity",
    "NodeStatus",
    "SystemClock",
    "Transport",
    "synthetic_identity",
]
