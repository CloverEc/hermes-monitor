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
from .crypto import crypto_available, disabled_reason, keypair_from_seed, public_key_b64url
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
    group = federation.add_subparsers(dest="federation_command", metavar="{status,demo,doctor}")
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
    out = {
        "schema_version": 1,
        "federation": "disabled" if not report["enabled"] else "available",
        "config_enabled": cfg.enabled,
        "hub_id_configured": bool(cfg.hub_id),
        "hub_fingerprint_configured": bool(cfg.hub_fingerprint),
        "hub_url_configured": bool(cfg.hub_url),
        "state_dir_configured": bool(cfg.state_dir),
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
    if command not in {"status", "demo", "doctor"}:
        print("error: federation needs one of status|demo|doctor", file=sys.stderr)
        return EXIT_CONFIG
    try:
        if command == "doctor":
            config_path = getattr(args, "config", None)
            if config_path:
                _load_config(config_path)
            document: dict[str, Any] = doctor_document()
        elif command == "status":
            document = run_status(getattr(args, "config", None))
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
