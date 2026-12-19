"""Manual-start federation CLI commands (inert unless explicitly invoked).

Commands refuse to run without an explicit config file and never read Hermes profiles or
ambient environment configuration.  Diagnostic/demo/keyring commands never bind a
listening socket; only the explicit foreground ``federation serve`` command opens a
Hub listener, and it requires explicit mode-0600 key/TLS paths, mutual TLS, and
loopback binding by default (non-loopback is refused unless ``--allow-non-loopback``).
Service-unit templates are rendered to stdout as text only: nothing is installed and
no service command is ever executed.  The synthetic demo uses in-memory SQLite and
synthetic Ed25519 keys only; it is a protocol walkthrough, not a production enrollment
tool.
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
        dest="federation_command",
        metavar="{status,demo,doctor,keyring,serve,template,hub-init,node-init,invite,join,node-run,revoke}",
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
    serve = group.add_parser(
        "serve",
        aliases=["hub"],
        help="run the Hub HTTPS/mTLS listener in the foreground (manual start only)",
        description=(
            "Explicit foreground Hub listener with mandatory mutual TLS. Binds loopback "
            "by default; non-loopback requires --allow-non-loopback. Never installs a "
            "service or a background daemon."
        ),
    )
    serve.add_argument("--config", metavar="PATH", help="explicit JSON config file (required)")
    serve.add_argument(
        "--allow-non-loopback",
        action="store_true",
        dest="allow_non_loopback",
        help="explicitly allow binding a non-loopback listen address",
    )
    serve.add_argument("--json", action="store_true", dest="json_output")
    template = group.add_parser(
        "template",
        aliases=["service-template"],
        help="render a launchd/systemd user service-unit TEMPLATE text (never installed)",
        description=(
            "Render a service-unit template to stdout only. No file is written, no service "
            "command is run, and nothing is installed."
        ),
    )
    template.add_argument("--config", metavar="PATH", help="explicit JSON config file (required)")
    template.add_argument(
        "--format",
        choices=("launchd", "systemd"),
        required=True,
        dest="template_format",
        help="unit template format",
    )
    template.add_argument(
        "--executable",
        default="hermes-fleetwatch",
        help="executable name/path written into the rendered unit (default: hermes-fleetwatch)",
    )
    template.add_argument(
        "--label",
        default="com.fleetwatch.federation.hub",
        help="launchd Label (default: com.fleetwatch.federation.hub)",
    )
    template.add_argument("--stdout", default=None, dest="stdout_path", help="launchd log path")
    template.add_argument("--stderr", default=None, dest="stderr_path", help="launchd log path")
    template.add_argument(
        "--working-directory", default=None, dest="working_directory", help="working directory"
    )
    template.add_argument("--json", action="store_true", dest="json_output")

    hub_init = group.add_parser(
        "hub-init",
        help="write an explicit Hub config, key, keyring, consumer auth and local TLS (0600)",
        description=(
            "Manual setup helper. Writes only to the explicit paths supplied; refuses to "
            "overwrite existing files; never installs packages or starts a service."
        ),
    )
    hub_init.add_argument("--config", metavar="PATH", required=True, help="new Hub config (0600)")
    hub_init.add_argument("--state-dir", metavar="DIR", required=True, help="new/explicit 0700 dir")
    hub_init.add_argument("--hub-id", metavar="ID", required=True)
    hub_init.add_argument("--listen-host", default="127.0.0.1", metavar="HOST")
    hub_init.add_argument("--listen-port", type=int, required=True, metavar="PORT")
    hub_init.add_argument("--consumer-id", metavar="ID", required=True)
    hub_init.add_argument(
        "--node-key",
        action="append",
        default=[],
        dest="node_keys",
        metavar="HEX32",
        help="authorized node_key (repeatable)",
    )
    hub_init.add_argument(
        "--board",
        action="append",
        default=[],
        dest="boards",
        metavar="SLUG",
        help="consumer/node board scope (repeatable)",
    )
    hub_init.add_argument(
        "--profile",
        action="append",
        default=[],
        dest="profiles",
        metavar="SLUG",
        help="consumer/node profile scope (repeatable)",
    )
    hub_init.add_argument(
        "--kind",
        action="append",
        default=[],
        dest="kinds",
        metavar="KIND",
        help="override export/consumer kinds (default: all request kinds)",
    )
    hub_init.add_argument("--tls-dir", metavar="DIR", required=True, help="new/explicit TLS dir")
    hub_init.add_argument(
        "--tls-hostname",
        action="append",
        default=[],
        dest="tls_hostnames",
        metavar="DNS",
        help="extra DNS SAN for the generated server cert (repeatable)",
    )
    hub_init.add_argument(
        "--consumer-hub-url",
        default=None,
        metavar="URL",
        help="https:// URL under /v1 written into consumer auth (default loopback:port/v1)",
    )
    hub_init.add_argument(
        "--consumer-rate-limit",
        type=int,
        default=None,
        dest="consumer_rate_limit_per_min",
        metavar="N",
        help="consumer requests per rolling 60s (contract default 30; pilot may use 240)",
    )
    hub_init.add_argument("--json", action="store_true", dest="json_output")

    node_init_parser = group.add_parser(
        "node-init",
        help="write one explicit node federation config and core config (0600)",
        description="Manual node setup helper; writes only explicit paths and refuses overwrite.",
    )
    node_init_parser.add_argument("--config", metavar="PATH", required=True)
    node_init_parser.add_argument("--core-config", metavar="PATH", required=True)
    node_init_parser.add_argument("--identity", metavar="PATH", required=True)
    node_init_parser.add_argument("--node-key", metavar="HEX32", required=True)
    node_init_parser.add_argument("--home-rel", metavar="REL", required=True)
    node_init_parser.add_argument("--hub-url", metavar="URL", required=True)
    node_init_parser.add_argument("--hub-fingerprint", metavar="FP", required=True)
    node_init_parser.add_argument("--hub-id", metavar="ID", default=None)
    node_init_parser.add_argument("--home", metavar="HERMES_HOME", required=True)
    node_init_parser.add_argument("--board", action="append", default=[], dest="boards")
    node_init_parser.add_argument("--profile", action="append", default=[], dest="profiles")
    node_init_parser.add_argument("--kind", action="append", default=[], dest="kinds")
    node_init_parser.add_argument("--heartbeat-interval-s", type=int, default=None)
    node_init_parser.add_argument("--json", action="store_true", dest="json_output")

    invite = group.add_parser(
        "invite",
        help="create one single-use invite and write it to an explicit mode-0600 file",
        description="Manual Hub-side invite helper. The token is written only to --out.",
    )
    invite.add_argument("--config", metavar="PATH", required=True)
    invite.add_argument("--out", metavar="PATH", required=True)
    invite.add_argument("--node-key", metavar="HEX32", default=None)
    invite.add_argument("--home-rel", metavar="REL", default=None)
    invite.add_argument("--ttl-s", type=int, default=None)
    invite.add_argument("--json", action="store_true", dest="json_output")

    join = group.add_parser(
        "join",
        help="enroll one node over explicit mutual TLS and write its 0600 identity",
        description="Manual node-side join helper. No listener is opened; no services.",
    )
    join.add_argument("--config", metavar="PATH", required=True)
    join.add_argument("--invite-file", metavar="PATH", required=True)
    join.add_argument("--ca-file", metavar="PATH", required=True)
    join.add_argument("--cert-file", metavar="PATH", required=True)
    join.add_argument("--key-file", metavar="PATH", required=True)
    join.add_argument("--hostname", metavar="NAME", default="fleetwatch-node")
    join.add_argument("--json", action="store_true", dest="json_output")

    node_run = group.add_parser(
        "node-run",
        help="run one foreground node loop (hello, heartbeat, poll; no listener)",
        description=(
            "Manual foreground node loop. Reads local homes from --core-config and answers "
            "Hub on-demand requests within the configured export allowlist; Ctrl-C stops it."
        ),
    )
    node_run.add_argument("--config", metavar="PATH", required=True)
    node_run.add_argument("--core-config", metavar="PATH", required=True)
    node_run.add_argument("--ca-file", metavar="PATH", required=True)
    node_run.add_argument("--cert-file", metavar="PATH", required=True)
    node_run.add_argument("--key-file", metavar="PATH", required=True)
    node_run.add_argument("--json", action="store_true", dest="json_output")

    revoke = group.add_parser(
        "revoke",
        help="revoke one Hub-side node, credential or consumer at the explicit Hub state path",
        description="Manual Hub-side revocation helper; writes only the Hub's SQLite state.",
    )
    revoke.add_argument("--config", metavar="PATH", required=True)
    revoke.add_argument("--node-key", metavar="HEX32", default=None)
    revoke.add_argument("--credential-id", metavar="ID", default=None)
    revoke.add_argument("--consumer-id", metavar="ID", default=None)
    revoke.add_argument("--reason", metavar="TEXT", default="revoked")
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


def _serve_command(args: argparse.Namespace) -> int:
    from .serve import create_hub_server

    cfg = _load_config(getattr(args, "config", None))
    cfg.require_enabled()
    hub, server = create_hub_server(
        cfg,
        allow_non_loopback=bool(getattr(args, "allow_non_loopback", False)),
    )
    try:
        server.start()
        startup = {
            "schema_version": 1,
            "service": "hub",
            "listening": True,
            "host": server.host,
            "port": server.port,
            "loopback": server.host.startswith("127."),
            "tls": "mutual",
            "hub_id": hub.hub_id,
            "hub_fingerprint": hub.hub_fingerprint,
            "consumer_id": (
                load_consumer_auth(cfg.consumer_auth_file).consumer_id
                if cfg.consumer_auth_file
                else None
            ),
        }
        print(
            json.dumps(
                startup,
                sort_keys=True,
                indent=None if getattr(args, "json_output", False) else 2,
            ),
            flush=True,
        )
        server.serve_forever()
    finally:
        server.stop()
        hub.close()
    return EXIT_OK


def run_service_template(args: argparse.Namespace) -> dict[str, Any]:
    """Render one service-unit template text; never writes or installs anything."""
    from .templates import (
        render_launchd_plist,
        render_systemd_user_unit,
        service_command,
    )

    raw_config = getattr(args, "config", None)
    if not raw_config or not isinstance(raw_config, str) or not raw_config.startswith("/"):
        raise ConfigError("--config PATH must be an explicit absolute path for service templates")
    if ".." in raw_config.split("/"):
        raise ConfigError("--config PATH must not contain '..'")
    cfg = _load_config(raw_config)
    cfg.require_enabled()
    command = service_command(
        raw_config, executable=getattr(args, "executable", None) or "hermes-fleetwatch"
    )
    fmt = getattr(args, "template_format", None)
    if fmt == "launchd":
        unit = render_launchd_plist(
            command,
            label=getattr(args, "label", "com.fleetwatch.federation.hub"),
            stdout_path=getattr(args, "stdout_path", None),
            stderr_path=getattr(args, "stderr_path", None),
            working_directory=getattr(args, "working_directory", None),
        )
    elif fmt == "systemd":
        unit = render_systemd_user_unit(
            command,
            working_directory=getattr(args, "working_directory", None),
        )
    else:
        raise ConfigError("--format must be launchd or systemd")
    return {
        "schema_version": 1,
        "format": fmt,
        "installed": False,
        "unit": unit,
    }


def run(args: argparse.Namespace) -> int:
    command = getattr(args, "federation_command", None)
    if command not in {
        "status",
        "demo",
        "doctor",
        "keyring",
        "serve",
        "hub",
        "template",
        "service-template",
        "hub-init",
        "node-init",
        "invite",
        "join",
        "node-run",
        "revoke",
    }:
        print(
            "error: federation needs one of status|demo|doctor|keyring|serve|template|"
            "hub-init|node-init|invite|join|node-run|revoke",
            file=sys.stderr,
        )
        return EXIT_CONFIG
    try:
        if command in {"serve", "hub"}:
            return _serve_command(args)
        if command in {"template", "service-template"}:
            template_doc = run_service_template(args)
            if getattr(args, "json_output", False):
                print(json.dumps(template_doc, sort_keys=True, indent=2))
            else:
                print(template_doc["unit"], end="")
            return EXIT_OK
        if command == "hub-init":
            from .provision import init_hub

            document = init_hub(
                config_path=args.config,
                state_dir=args.state_dir,
                hub_id=args.hub_id,
                listen_host=args.listen_host,
                listen_port=args.listen_port,
                consumer_id=args.consumer_id,
                node_keys=args.node_keys,
                boards=args.boards,
                profiles=args.profiles,
                kinds=args.kinds or None,
                tls_dir=args.tls_dir,
                tls_hostnames=args.tls_hostnames,
                consumer_hub_url=args.consumer_hub_url,
                consumer_rate_limit_per_min=args.consumer_rate_limit_per_min,
            )
        elif command == "node-init":
            from .provision import node_init

            document = node_init(
                config_path=args.config,
                core_config_path=args.core_config,
                identity_path=args.identity,
                node_key=args.node_key,
                home_rel=args.home_rel,
                hub_url=args.hub_url,
                hub_fingerprint=args.hub_fingerprint,
                home=args.home,
                boards=args.boards,
                profiles=args.profiles,
                kinds=args.kinds or None,
                hub_id=args.hub_id,
                heartbeat_interval_s=args.heartbeat_interval_s,
            )
        elif command == "invite":
            from .provision import create_invite

            document = create_invite(
                args.config,
                args.out,
                node_key=args.node_key,
                home_rel=args.home_rel,
                ttl_s=args.ttl_s,
            )
        elif command == "join":
            from .provision import join_node

            document = join_node(
                args.config,
                invite_file=args.invite_file,
                ca_file=args.ca_file,
                cert_file=args.cert_file,
                key_file=args.key_file,
                hostname=args.hostname,
            )
        elif command == "node-run":
            from .provision import run_node

            document = run_node(
                args.config,
                args.core_config,
                ca_file=args.ca_file,
                cert_file=args.cert_file,
                key_file=args.key_file,
            )
        elif command == "revoke":
            from .provision import revoke

            document = revoke(
                args.config,
                node_key=args.node_key,
                credential_id=args.credential_id,
                consumer_id=args.consumer_id,
                reason=args.reason,
            )
        elif command == "doctor":
            config_path = getattr(args, "config", None)
            if config_path:
                _load_config(config_path)
            document = doctor_document()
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
