"""Manual-start federation CLI commands (inert unless explicitly invoked).

Commands refuse to run without an explicit config file.  They never install a service,
never bind a listening socket, and never read Hermes profiles or ambient environment
configuration.  The synthetic demo uses in-memory SQLite and synthetic Ed25519 keys
only; it is a protocol walkthrough, not a production enrollment tool.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .config import ConfigError, FederationConfig
from .consumer_auth import ConsumerAuth, load_consumer_auth
from .crypto import crypto_available, disabled_reason, keypair_from_seed, public_key_b64url
from .cursor import CursorKeyring, load_keyring_file, save_keyring_file
from .errors import FederationError
from .hub import HubCore
from .node import NodeClient, synthetic_identity
from .transport import InProcessTransport

__all__ = ["add_parser", "doctor_document", "run", "run_demo"]

EXIT_OK = 0
EXIT_PARTIAL = 3
EXIT_CONFIG = 4


def add_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    federation = sub.add_parser(
        "federation",
        help="manual-start M5 federation commands (inert unless invoked with --config)",
        description=(
            "Manual-start federation diagnostics and synthetic loopback demo. "
            "No background service or listener is created."
        ),
    )
    group = federation.add_subparsers(
        dest="federation_command", metavar="{status,demo,doctor,keyring}"
    )
    status = group.add_parser(
        "status", help="validate explicit federation config and crypto availability"
    )
    status.add_argument("--config", metavar="PATH", help="explicit JSON config file (required)")
    status.add_argument("--json", action="store_true", dest="json_output")
    demo = group.add_parser("demo", help="run the in-memory synthetic loopback demo")
    demo.add_argument("--config", metavar="PATH", help="explicit JSON config file (required)")
    demo.add_argument("--json", action="store_true", dest="json_output")
    doctor = group.add_parser(
        "doctor",
        help="report federation crypto availability (separate from the plugin doctor)",
    )
    doctor.add_argument(
        "--config",
        metavar="PATH",
        help="optional JSON config file; validated when given",
    )
    doctor.add_argument("--json", action="store_true", dest="json_output")
    keyring = group.add_parser(
        "keyring",
        help="rotate or revoke keys in the explicit mode-0600 Hub cursor keyring",
    )
    keyring_group = keyring.add_subparsers(dest="keyring_command", metavar="{rotate,revoke}")
    rotate = keyring_group.add_parser(
        "rotate", help="create a new active key; previous active becomes verify-only"
    )
    rotate.add_argument("--config", metavar="PATH", help="explicit JSON config file (required)")
    rotate.add_argument("--json", action="store_true", dest="json_output")
    revoke = keyring_group.add_parser(
        "revoke", help="immediately remove a cursor key (outstanding tokens fail closed)"
    )
    revoke.add_argument("--config", metavar="PATH", help="explicit JSON config file (required)")
    revoke.add_argument("--kid", metavar="KID", required=True, help="cursor key id to revoke")
    revoke.add_argument("--json", action="store_true", dest="json_output")


def _load_config(path: str | None) -> FederationConfig:
    if not path:
        raise ConfigError("--config PATH is required; federation refuses to guess configuration")
    file_path = Path(path).expanduser()
    try:
        raw = json.loads(file_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ConfigError(f"cannot read config file {file_path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ConfigError(f"config file is not valid JSON: {exc}") from exc
    try:
        return FederationConfig.from_mapping(raw)
    except ConfigError:
        raise
    except Exception as exc:
        raise ConfigError(f"invalid federation config: {exc}") from exc


def doctor_document() -> dict[str, Any]:
    """Report whether the optional federation dependency is usable."""
    if crypto_available():
        return {
            "enabled": True,
            "state": "ok",
            "code": None,
            "detail": "cryptography available; federation can be enabled explicitly",
        }
    return {
        "enabled": False,
        "state": "unknown",
        "code": "E_FEDERATION_DISABLED",
        "detail": disabled_reason() or "optional 'cryptography' extra is not installed",
    }


def run_status(config_path: str | None) -> dict[str, Any]:
    cfg = _load_config(config_path)
    report = doctor_document()
    consumer_auth: ConsumerAuth | None = None
    if cfg.consumer_auth_file:
        consumer_auth = load_consumer_auth(cfg.consumer_auth_file)
    keyring: CursorKeyring | None = None
    if cfg.cursor_keyring_file:
        try:
            keyring = load_keyring_file(cfg.cursor_keyring_file)
        except ValueError as exc:
            raise ConfigError(f"invalid cursor keyring: {exc}") from exc
    out = {
        "schema_version": 1,
        "federation": "disabled" if not report["enabled"] else "available",
        "config_enabled": cfg.enabled,
        "hub_id_configured": bool(cfg.hub_id),
        "hub_fingerprint_configured": bool(cfg.hub_fingerprint),
        "hub_url_configured": bool(cfg.hub_url),
        "state_dir_configured": bool(cfg.state_dir),
        "consumer_auth_configured": bool(cfg.consumer_auth_file),
        "consumer_auth_valid": consumer_auth is not None,
        "consumer_auth_consumer_id": consumer_auth.consumer_id if consumer_auth else None,
        "cursor_keyring_configured": bool(cfg.cursor_keyring_file),
        "cursor_keyring_valid": keyring is not None,
        "cursor_keyring_active_kid": (
            next(
                (key.kid for key in keyring.keys.values() if key.state == "active"),
                None,
            )
            if keyring is not None
            else None
        ),
        "export": {
            "boards": list(cfg.export_boards),
            "sessions": list(cfg.export_sessions),
            "kinds": list(cfg.export_kinds),
        },
        "doctor": report,
    }
    if not report["enabled"]:
        out["code"] = "E_FEDERATION_DISABLED"
        out["reason"] = report["detail"]
    return out


def _require_keyring_path(cfg: FederationConfig) -> str:
    if not cfg.cursor_keyring_file:
        raise ConfigError("$.federation.hub.cursor_keyring_file is required for keyring commands")
    return cfg.cursor_keyring_file


def _load_keyring(cfg: FederationConfig) -> CursorKeyring:
    path = _require_keyring_path(cfg)
    try:
        return load_keyring_file(path)
    except ValueError as exc:
        raise ConfigError(f"invalid cursor keyring: {exc}") from exc


def _save_keyring(cfg: FederationConfig, keyring: CursorKeyring) -> None:
    try:
        save_keyring_file(keyring, _require_keyring_path(cfg))
    except ValueError as exc:
        raise ConfigError(f"invalid cursor keyring: {exc}") from exc


def _keyring_summary(keyring: CursorKeyring) -> dict[str, Any]:
    keys = [
        {"kid": key.kid, "state": key.state}
        for key in sorted(keyring.keys.values(), key=lambda item: item.kid)
    ]
    active = [key.kid for key in keyring.keys.values() if key.state == "active"]
    return {"keys": keys, "active_kid": active[0] if active else None}


def run_keyring_rotate(config_path: str | None) -> dict[str, Any]:
    cfg = _load_config(config_path)
    cfg.require_enabled()
    keyring = _load_keyring(cfg)
    new_key = keyring.rotate()
    _save_keyring(cfg, keyring)
    document: dict[str, Any] = {
        "schema_version": 1,
        "rotated": True,
        "new_kid": new_key.kid,
    }
    document.update(_keyring_summary(keyring))
    return document


def run_keyring_revoke(config_path: str | None, kid: str) -> dict[str, Any]:
    cfg = _load_config(config_path)
    cfg.require_enabled()
    keyring = _load_keyring(cfg)
    try:
        keyring.revoke(kid)
    except ValueError as exc:
        raise ConfigError("unknown cursor key id") from exc
    _save_keyring(cfg, keyring)
    document: dict[str, Any] = {
        "schema_version": 1,
        "revoked_kid": kid,
    }
    document.update(_keyring_summary(keyring))
    return document


def _synthetic_key(seed_label: str) -> Any:
    # Synthetic demo/test key only: deterministic, never persisted, never for production.
    import hashlib

    return keypair_from_seed(hashlib.sha256(seed_label.encode("utf-8")).digest())


def run_demo(config_path: str | None) -> dict[str, Any]:
    """Run the synthetic loopback demo entirely in memory."""
    cfg = _load_config(config_path)
    cfg.require_enabled()
    if not crypto_available():
        raise FederationError(
            "E_FEDERATION_DISABLED", disabled_reason() or "cryptography extra unavailable"
        )
    hub_kp = _synthetic_key("fleetwatch-synthetic-demo-hub")
    node_seed = __import__("hashlib").sha256(b"fleetwatch-synthetic-demo-node").digest()
    identity = synthetic_identity(
        node_key="0123456789abcdef0123456789abcdef",
        home_rel="synthetic/home",
        seed=node_seed,
    )
    hub = HubCore(hub_keypair=hub_kp, store_path=":memory:")
    try:
        invite = hub.create_invite()
        node = NodeClient(
            identity=identity,
            transport=InProcessTransport(hub),
            hub_fingerprint=hub.hub_fingerprint,
        )
        node.enroll(invite)
        hello = node.hello()
        heartbeat = node.heartbeat()
        snapshot = node.send_snapshot(
            {"kanban": {"state": "ok", "code": None, "value": {"boards": []}}},
            revision=1,
        )
        poll = node.poll(wait_s=0)
        request_id = hub.enqueue_request(
            "0123456789abcdef0123456789abcdef",
            "task_detail",
            {"board": "synthetic"},
        )
        delivered = node.poll(wait_s=0)
        response = hub.get_response(request_id)
        return {
            "schema_version": 1,
            "synthetic": True,
            "hub_id": hub.hub_id,
            "hub_fingerprint": hub.hub_fingerprint,
            "hub_public_key": public_key_b64url(hub_kp.public_bytes),
            "node_key": identity.node_key,
            "config_enabled": cfg.enabled,
            "steps": {
                "join": "join_ack",
                "hello": hello.get("type"),
                "session_id": hello.get("session_id"),
                "heartbeat": heartbeat.get("type"),
                "snapshot": snapshot.get("type"),
                "idle_poll": poll,
                "delivered": delivered.get("type") if isinstance(delivered, dict) else None,
                "response": response,
            },
            "note": "synthetic in-memory demo only; no credentials persisted",
        }
    finally:
        hub.close()


def run(args: argparse.Namespace) -> int:
    command = getattr(args, "federation_command", None)
    if command not in {"status", "demo", "doctor", "keyring"}:
        print(
            "error: federation needs one of status|demo|doctor|keyring",
            file=sys.stderr,
        )
        return EXIT_CONFIG
    try:
        if command == "doctor":
            config_path = getattr(args, "config", None)
            if config_path:
                _load_config(config_path)
            document: dict[str, Any] = doctor_document()
        elif command == "status":
            document = run_status(getattr(args, "config", None))
        elif command == "keyring":
            keyring_command = getattr(args, "keyring_command", None)
            if keyring_command == "rotate":
                document = run_keyring_rotate(getattr(args, "config", None))
            elif keyring_command == "revoke":
                document = run_keyring_revoke(
                    getattr(args, "config", None), getattr(args, "kid", "")
                )
            else:
                print("error: federation keyring needs rotate|revoke", file=sys.stderr)
                return EXIT_CONFIG
        else:
            document = run_demo(getattr(args, "config", None))
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    except FederationError as exc:
        print(json.dumps({"error": exc.code, "reason": exc.reason}, sort_keys=True))
        return EXIT_PARTIAL if exc.code != "E_FEDERATION_DISABLED" else EXIT_CONFIG
    print(
        json.dumps(
            document,
            sort_keys=True,
            indent=None if getattr(args, "json_output", False) else 2,
        )
    )
    if command in {"status", "doctor"} and document.get("code") == "E_FEDERATION_DISABLED":
        return EXIT_PARTIAL
    return EXIT_OK
