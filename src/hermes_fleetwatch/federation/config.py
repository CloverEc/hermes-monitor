"""Explicit federation configuration (M5 contract §8; M5b node/Hub core).

Configuration is refused unless the caller passes an explicit mapping with
``enabled: true``.  Nothing here reads environment variables or discovers Hermes
profiles implicitly.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from .errors import FederationError
from .limits import (
    BACKOFF_CAP_S,
    DEFAULT_BUDGET_BYTES,
    HEARTBEAT_INTERVAL_S,
    INVITE_TTL_S,
    MAX_NODES,
    PAGE_MAX_ITEMS,
    SNAPSHOT_MAX_BYTES,
    SNAPSHOT_TTL_S,
    SUPPORTED_PROTOCOL_VERSIONS,
)
from .schemas import protocol_range

_ALLOWED_TOP = {"enabled", "consumer", "hub", "node", "export", "limits", "storage"}
_ALLOWED_CONSUMER = {"auth_file"}
_ALLOWED_HUB = {
    "id",
    "hub_id",
    "url",
    "listen",
    "listen_host",
    "listen_port",
    "state_dir",
    "data_dir",
    "hub_fingerprint",
    "max_nodes",
    "snapshot_ttl_s",
    "audit_retention_days",
    "consumers",
    "cursor_keyring_file",
    "protocol_versions",
    # M5c slice 5: explicit serve paths and bridge timeout (no implicit discovery).
    "key_file",
    "tls_cert_file",
    "tls_key_file",
    "tls_client_ca_file",
    "query_timeout_s",
}
_ALLOWED_NODE = {
    "node_key",
    "home_rel",
    "identity_path",
    "hub_url",
    "hub_id",
    "hub_fingerprint",
    "heartbeat_interval_s",
    "allow_insecure_loopback",
}
_ALLOWED_EXPORT = {"boards", "sessions", "kinds", "budgets"}
_ALLOWED_BUDGETS = {"snapshot_bytes", "page_bytes", "page_items"}


class ConfigError(ValueError):
    pass


def _mapping(value: Any, path: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ConfigError(f"{path} must be an object")
    return dict(value)


def _reject_unknown(data: Mapping[str, Any], allowed: set[str], path: str) -> None:
    extra = sorted(set(data) - allowed)
    if extra:
        raise ConfigError(f"{path} contains unknown key(s): {', '.join(extra)}")


def _str_list(value: Any, path: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, Mapping):
        value = value.get("include", value.get("allow_profiles", []))
    if not isinstance(value, list) or any(not isinstance(x, str) or not x for x in value):
        raise ConfigError(f"{path} must be a list of non-empty strings")
    return tuple(value)


def _hub_consumers(value: Any, path: str) -> dict[str, dict[str, Any]]:
    """Validate explicit consumer scope map: consumer_id -> narrow scope object."""
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ConfigError(f"{path} must be an object")
    allowed_scope = {
        "nodes",
        "boards",
        "profiles",
        "kinds",
        "max_detail",
        "rate_limit_per_min",
    }
    out: dict[str, dict[str, Any]] = {}
    for raw_id, raw_scope in value.items():
        if (
            not isinstance(raw_id, str)
            or not raw_id
            or len(raw_id) > 64
            or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw_id)
        ):
            raise ConfigError(f"{path} keys must be non-empty consumer ids")
        scope = _mapping(raw_scope, f"{path}.{raw_id}")
        _reject_unknown(scope, allowed_scope, f"{path}.{raw_id}")
        clean: dict[str, Any] = {}
        for list_key in ("nodes", "boards", "profiles", "kinds"):
            if list_key in scope:
                clean[list_key] = list(_str_list(scope[list_key], f"{path}.{raw_id}.{list_key}"))
        if "max_detail" in scope:
            detail = scope["max_detail"]
            if isinstance(detail, bool) or not isinstance(detail, (str, int)):
                raise ConfigError(
                    f"{path}.{raw_id}.max_detail must be a string or positive integer"
                )
            if isinstance(detail, str) and detail not in ("summary", "detail", "on-demand"):
                raise ConfigError(
                    f"{path}.{raw_id}.max_detail must be summary, detail or on-demand"
                )
            if isinstance(detail, int) and detail <= 0:
                raise ConfigError(f"{path}.{raw_id}.max_detail must be positive")
            clean["max_detail"] = detail
        if "rate_limit_per_min" in scope:
            rate = scope["rate_limit_per_min"]
            if isinstance(rate, bool) or not isinstance(rate, int) or rate <= 0:
                raise ConfigError(f"{path}.{raw_id}.rate_limit_per_min must be positive")
            clean["rate_limit_per_min"] = rate
        out[raw_id] = clean
    return out


@dataclass(frozen=True)
class FederationConfig:
    """Explicit, opt-in configuration for one node or Hub invocation."""

    enabled: bool = False
    hub_id: str = ""
    hub_url: str = ""
    hub_fingerprint: str = ""
    state_dir: str = ""
    listen_host: str = "127.0.0.1"
    listen_port: int = 0
    node_key: str = ""
    home_rel: str = ""
    identity_path: str = ""
    export_boards: tuple[str, ...] = ()
    export_sessions: tuple[str, ...] = ()
    export_kinds: tuple[str, ...] = ()
    snapshot_budget_bytes: int = SNAPSHOT_MAX_BYTES
    page_budget_bytes: int = DEFAULT_BUDGET_BYTES
    page_items: int = PAGE_MAX_ITEMS
    heartbeat_interval_s: int = HEARTBEAT_INTERVAL_S
    invite_ttl_s: int = INVITE_TTL_S
    backoff_cap_s: int = BACKOFF_CAP_S
    allow_insecure_loopback: bool = False
    max_nodes: int = MAX_NODES
    snapshot_ttl_s: int = SNAPSHOT_TTL_S
    audit_retention_days: int = 30
    consumer_auth_file: str = ""
    cursor_keyring_file: str = ""
    hub_key_file: str = ""
    hub_tls_cert_file: str = ""
    hub_tls_key_file: str = ""
    hub_tls_client_ca_file: str = ""
    query_timeout_s: int = 30
    hub_consumers: dict[str, dict[str, Any]] = field(default_factory=dict, repr=False)
    protocol_versions: tuple[str, str] = (
        SUPPORTED_PROTOCOL_VERSIONS[0],
        SUPPORTED_PROTOCOL_VERSIONS[-1],
    )
    hub_public_key: str = field(default="", repr=False)

    @classmethod
    def from_mapping(cls, data: Any) -> FederationConfig:
        root = _mapping(data, "$")
        if "federation" in root:
            _reject_unknown(root, {"federation"}, "$")
            section = _mapping(root.get("federation"), "$.federation")
            _reject_unknown(section, _ALLOWED_TOP, "$.federation")
        else:
            _reject_unknown(root, _ALLOWED_TOP, "$")
            section = root
        consumer = _mapping(section.get("consumer", {}), "$.federation.consumer")
        hub = _mapping(section.get("hub", {}), "$.federation.hub")
        node = _mapping(section.get("node", {}), "$.federation.node")
        export = _mapping(section.get("export", {}), "$.federation.export")
        limits = _mapping(section.get("limits", {}), "$.federation.limits")
        budgets = _mapping(export.get("budgets", {}), "$.federation.export.budgets")
        _reject_unknown(consumer, _ALLOWED_CONSUMER, "$.federation.consumer")
        _reject_unknown(hub, _ALLOWED_HUB, "$.federation.hub")
        _reject_unknown(node, _ALLOWED_NODE, "$.federation.node")
        _reject_unknown(export, _ALLOWED_EXPORT, "$.federation.export")
        _reject_unknown(budgets, _ALLOWED_BUDGETS, "$.federation.export.budgets")
        _reject_unknown(
            limits, {"heartbeat_interval_s", "invite_ttl_s", "backoff_cap_s"}, "$.federation.limits"
        )

        def _int(m: Mapping[str, Any], key: str, default: int, path: str) -> int:
            value = m.get(key, default)
            if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
                raise ConfigError(f"{path}.{key} must be a positive integer")
            return value

        def _abs_path(m: Mapping[str, Any], key: str, path: str) -> str:
            # Explicit absolute paths only: no ~ expansion, env lookup or relative guess.
            value = m.get(key)
            if value is None:
                return ""
            if not isinstance(value, str) or not value or not os.path.isabs(value):
                raise ConfigError(f"{path}.{key} must be an absolute path")
            if ".." in value.split("/"):
                raise ConfigError(f"{path}.{key} must not contain '..'")
            return value

        hub_id = str(hub.get("id", hub.get("hub_id", "")) or "")
        hub_url = str(node.get("hub_url", hub.get("url", "")) or "")
        node_key = str(node.get("node_key", "") or "")
        home_rel = str(node.get("home_rel", "") or "")
        state_dir = str(hub.get("state_dir", hub.get("data_dir", "")) or "")
        listen_host = str(hub.get("listen_host", "127.0.0.1") or "127.0.0.1")
        listen_port = int(hub.get("listen_port", 0) or 0)
        listen = hub.get("listen")
        if isinstance(listen, str) and listen:
            if ":" in listen and not listen.startswith("http"):
                host_part, _, port_part = listen.rpartition(":")
                listen_host = host_part or listen_host
                try:
                    listen_port = int(port_part)
                except ValueError as exc:
                    raise ConfigError("$.federation.hub.listen port must be an integer") from exc
            else:
                listen_host = listen
        if node_key and (len(node_key) != 32 or any(c not in "0123456789abcdef" for c in node_key)):
            raise ConfigError("$.federation.node.node_key must be 32 lowercase hex characters")
        if hub_url and not (
            hub_url.startswith("https://") or hub_url.startswith("http://127.0.0.1")
        ):
            raise ConfigError(
                "$.federation.node.hub_url must be https:// "
                "(plain http is allowed only on 127.0.0.1 test loopback)"
            )
        consumer_auth_file = _abs_path(consumer, "auth_file", "$.federation.consumer")
        cursor_keyring_file = _abs_path(hub, "cursor_keyring_file", "$.federation.hub")
        hub_key_file = _abs_path(hub, "key_file", "$.federation.hub")
        hub_tls_cert_file = _abs_path(hub, "tls_cert_file", "$.federation.hub")
        hub_tls_key_file = _abs_path(hub, "tls_key_file", "$.federation.hub")
        hub_tls_client_ca_file = _abs_path(hub, "tls_client_ca_file", "$.federation.hub")
        hub_consumers = _hub_consumers(hub.get("consumers"), "$.federation.hub.consumers")
        raw_versions = hub.get("protocol_versions")
        if raw_versions is None:
            versions = (
                SUPPORTED_PROTOCOL_VERSIONS[0],
                SUPPORTED_PROTOCOL_VERSIONS[-1],
            )
        else:
            try:
                versions = protocol_range(raw_versions, "protocol_versions")
            except FederationError as exc:
                raise ConfigError(
                    "$.federation.hub.protocol_versions must be [min, max] of known versions"
                ) from exc
        return cls(
            enabled=bool(section.get("enabled", False)),
            hub_id=hub_id,
            hub_url=hub_url,
            hub_fingerprint=str(node.get("hub_fingerprint", hub.get("hub_fingerprint", "")) or ""),
            state_dir=state_dir,
            listen_host=listen_host,
            listen_port=listen_port,
            node_key=node_key,
            home_rel=home_rel,
            identity_path=str(node.get("identity_path", "") or ""),
            export_boards=_str_list(export.get("boards", []), "$.federation.export.boards"),
            export_sessions=_str_list(export.get("sessions", []), "$.federation.export.sessions"),
            export_kinds=_str_list(export.get("kinds", []), "$.federation.export.kinds"),
            snapshot_budget_bytes=_int(
                budgets, "snapshot_bytes", SNAPSHOT_MAX_BYTES, "$.federation.export.budgets"
            ),
            page_budget_bytes=_int(
                budgets, "page_bytes", DEFAULT_BUDGET_BYTES, "$.federation.export.budgets"
            ),
            page_items=_int(budgets, "page_items", PAGE_MAX_ITEMS, "$.federation.export.budgets"),
            heartbeat_interval_s=_int(
                limits, "heartbeat_interval_s", HEARTBEAT_INTERVAL_S, "$.federation.limits"
            ),
            invite_ttl_s=_int(limits, "invite_ttl_s", INVITE_TTL_S, "$.federation.limits"),
            backoff_cap_s=_int(limits, "backoff_cap_s", BACKOFF_CAP_S, "$.federation.limits"),
            allow_insecure_loopback=bool(node.get("allow_insecure_loopback", False)),
            max_nodes=_int(hub, "max_nodes", MAX_NODES, "$.federation.hub"),
            snapshot_ttl_s=_int(hub, "snapshot_ttl_s", SNAPSHOT_TTL_S, "$.federation.hub"),
            audit_retention_days=_int(hub, "audit_retention_days", 30, "$.federation.hub"),
            consumer_auth_file=consumer_auth_file,
            cursor_keyring_file=cursor_keyring_file,
            hub_key_file=hub_key_file,
            hub_tls_cert_file=hub_tls_cert_file,
            hub_tls_key_file=hub_tls_key_file,
            hub_tls_client_ca_file=hub_tls_client_ca_file,
            query_timeout_s=_int(hub, "query_timeout_s", 30, "$.federation.hub"),
            hub_consumers=hub_consumers,
            protocol_versions=versions,
            hub_public_key="",
        )

    def require_enabled(self) -> None:
        if not self.enabled:
            raise FederationError(
                "E_FEDERATION_DISABLED", "federation is disabled by configuration"
            )
