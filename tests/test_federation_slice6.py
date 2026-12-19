"""M5c slice 6: cross-host synthetic E2E (Mac + Omarchy) and minimal setup helpers.

Everything in this module is synthetic-loopback only: throwaway TLS certificates,
synthetic Ed25519 keys, temporary HERMES_HOME fixtures under ``tmp_path`` and
ephemeral 127.0.0.1 sockets.  No real host, real credential, ``~/.hermes`` path or
service is touched, and no external network install is performed.
"""

from __future__ import annotations

import json
import socket
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from hermes_fleetwatch import __main__ as entry
from hermes_fleetwatch.federation.bridge import build_http_bridge
from hermes_fleetwatch.federation.config import FederationConfig
from hermes_fleetwatch.federation.consumer_auth import load_consumer_auth
from hermes_fleetwatch.federation.limits import CONSUMER_RATE_LIMIT
from hermes_fleetwatch.federation.node import NodeIdentity
from hermes_fleetwatch.federation.provision import run_node
from hermes_fleetwatch.federation.serve import create_hub_server
from hermes_fleetwatch.mcp_server import server as server_mod
from tests.test_federation_query import NODE_A, NODE_B, SECRET, _build_env
from tests.test_mcp_server import _run

CONSUMER_ID = "slice6-demo-consumer"
MAC_HOME_REL = "mac/home"
OMARCHY_HOME_REL = "omarchy/home"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _cli(
    args: list[str], capsys: pytest.CaptureFixture[str]
) -> tuple[int, dict[str, Any], str, str]:
    rc = entry.main(args)
    captured = capsys.readouterr()
    document = json.loads(captured.out) if captured.out.strip().startswith("{") else {}
    return rc, document, captured.out, captured.err


def _distinguish_home(
    tmp_path: Path, marker: str, *, stopped_run: bool = False
) -> tuple[Any, Path]:
    cfg, home, _api = _build_env(tmp_path)
    boards = home / "kanban" / "boards" / "alpha"
    kdb = sqlite3.connect(boards / "kanban.db")
    try:
        kdb.execute("UPDATE tasks SET title = title || ? WHERE id = 't1'", (f" {marker}",))
        if stopped_run:
            kdb.execute("ALTER TABLE task_runs ADD COLUMN started_at INTEGER")
            kdb.execute("ALTER TABLE task_runs ADD COLUMN ended_at INTEGER")
            kdb.execute(
                "INSERT INTO task_runs (task_id, profile, status, started_at, ended_at) "
                "VALUES (?,?,?,?,?)",
                ("t1", "alpha", "completed", 1796700000, 1796700100),
            )
        kdb.commit()
    finally:
        kdb.close()
    state_db = home / "profiles" / "alpha" / "state.db"
    sdb = sqlite3.connect(state_db)
    try:
        sdb.execute("UPDATE sessions SET title = title || ? WHERE id = 's1'", (f" {marker}",))
        sdb.commit()
    finally:
        sdb.close()
    return cfg, home


def _wait_connected(hub: Any, node_key: str, *, timeout_s: float = 5.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if hub.node_status(node_key).get("state") == "connected":
            return
        time.sleep(0.05)
    raise AssertionError(f"node {node_key} did not become connected: {hub.node_status(node_key)}")


def _strip_volatile(value: Any) -> Any:
    volatile = {
        "read_at",
        "generated_at",
        "now",
        "age_s",
        "staleness_s",
        "last_activity_at",
        "period",
    }
    if isinstance(value, dict):
        return {
            k: _strip_volatile(v)
            for k, v in value.items()
            if k not in volatile and not k.endswith("_age_s")
        }
    if isinstance(value, list):
        return [_strip_volatile(item) for item in value]
    return value


class _ForbiddenProvider:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    def query(self, tool: str, node_key: str, args: Any) -> dict[str, Any]:
        self.calls.append((tool, node_key, dict(args)))
        raise AssertionError("local no-node_key read reached the Hub provider")


@pytest.mark.federation
def test_crosshost_mac_omarchy_synthetic_e2e_through_mcp_tools(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    port = _free_port()
    hub_config = str(tmp_path / "hub.json")
    tls_dir = str(tmp_path / "tls")
    state_dir = str(tmp_path / "hub-state")

    rc, hub_summary, out, err = _cli(
        [
            "federation",
            "hub-init",
            "--config",
            hub_config,
            "--state-dir",
            state_dir,
            "--hub-id",
            "hub-m5c-s6-synthetic",
            "--listen-port",
            str(port),
            "--consumer-id",
            CONSUMER_ID,
            # Synthetic E2E issues many queries in quick succession, like the documented
            # two-node pilot override in docs/runbook-two-node.md (contract default is 30).
            "--consumer-rate-limit",
            "240",
            "--node-key",
            NODE_A,
            "--node-key",
            NODE_B,
            "--board",
            "alpha",
            "--board",
            "beta",
            "--profile",
            "alpha",
            "--tls-dir",
            tls_dir,
            "--json",
        ],
        capsys,
    )
    assert rc == 0, err
    token = json.loads(Path(hub_summary["consumer_auth_file"]).read_text(encoding="utf-8"))["token"]
    assert token not in out and token not in err
    assert "seed" not in out.lower()
    assert hub_summary["hub_fingerprint"].startswith("sha256:")
    assert load_consumer_auth(hub_summary["consumer_auth_file"]).consumer_id == CONSUMER_ID
    for key in ("config", "key_file", "cursor_keyring_file", "consumer_auth_file"):
        assert Path(hub_summary[key]).stat().st_mode & 0o777 == 0o600
    for path in hub_summary["tls"].values():
        assert Path(path).stat().st_mode & 0o777 == 0o600
    for directory in (state_dir, tls_dir):
        assert Path(directory).stat().st_mode & 0o777 == 0o700

    # Overwrite refusal: helper never clobbers existing explicit files.
    rc_again, _, _, err_again = _cli(
        [
            "federation",
            "hub-init",
            "--config",
            hub_config,
            "--state-dir",
            state_dir,
            "--hub-id",
            "hub-m5c-s6-synthetic",
            "--listen-port",
            str(port),
            "--consumer-id",
            CONSUMER_ID,
            "--tls-dir",
            tls_dir,
        ],
        capsys,
    )
    assert rc_again == 4 and "already exists" in err_again

    # Two distinct synthetic homes: Mac has a durable stopped run, Omarchy does not.
    cfg_mac, home_mac = _distinguish_home(tmp_path / "mac", "MACNODE", stopped_run=True)
    _cfg_omarchy, home_omarchy = _distinguish_home(tmp_path / "omarchy", "OMARCHYNODE")

    invite_mac = str(tmp_path / "invite-mac.json")
    invite_omarchy = str(tmp_path / "invite-omarchy.json")
    for out_path, node_key, home_rel in (
        (invite_mac, NODE_A, MAC_HOME_REL),
        (invite_omarchy, NODE_B, OMARCHY_HOME_REL),
    ):
        rc, invite_summary, out, err = _cli(
            [
                "federation",
                "invite",
                "--config",
                hub_config,
                "--out",
                out_path,
                "--node-key",
                node_key,
                "--home-rel",
                home_rel,
                "--json",
            ],
            capsys,
        )
        assert rc == 0, err
        invite_doc = json.loads(Path(out_path).read_text(encoding="utf-8"))
        assert invite_doc["invite_token"] not in out and invite_doc["invite_token"] not in err
        assert Path(out_path).stat().st_mode & 0o777 == 0o600
        assert invite_summary["invite_file"] == out_path

    fed_cfg = FederationConfig.from_mapping(
        json.loads(Path(hub_config).read_text(encoding="utf-8"))
    )
    hub, server = create_hub_server(fed_cfg, query_timeout_s=2.0)
    server.start()
    stop_events: list[threading.Event] = []
    threads: list[threading.Thread] = []
    node_errors: list[BaseException] = []
    try:
        base_url = server.base_url + "/v1"
        tls = hub_summary["tls"]
        nodes: dict[str, dict[str, str]] = {}
        for label, node_key, home_rel, invite, home, home_rel_expected in (
            ("mac", NODE_A, MAC_HOME_REL, invite_mac, home_mac, MAC_HOME_REL),
            ("omarchy", NODE_B, OMARCHY_HOME_REL, invite_omarchy, home_omarchy, OMARCHY_HOME_REL),
        ):
            node_cfg = str(tmp_path / f"{label}-node.json")
            core_cfg = str(tmp_path / f"{label}-core.json")
            identity = str(tmp_path / f"{label}-identity.json")
            rc, summary, out, err = _cli(
                [
                    "federation",
                    "node-init",
                    "--config",
                    node_cfg,
                    "--core-config",
                    core_cfg,
                    "--identity",
                    identity,
                    "--node-key",
                    node_key,
                    "--home-rel",
                    home_rel,
                    "--hub-url",
                    base_url,
                    "--hub-fingerprint",
                    hub_summary["hub_fingerprint"],
                    "--home",
                    str(home),
                    "--board",
                    "alpha",
                    "--profile",
                    "alpha",
                    "--json",
                ],
                capsys,
            )
            assert rc == 0, err
            assert summary["home_rel"] == home_rel_expected
            assert Path(node_cfg).stat().st_mode & 0o777 == 0o600
            assert Path(core_cfg).stat().st_mode & 0o777 == 0o600
            rc, joined, out, err = _cli(
                [
                    "federation",
                    "join",
                    "--config",
                    node_cfg,
                    "--invite-file",
                    invite,
                    "--ca-file",
                    tls["ca"],
                    "--cert-file",
                    tls["client_cert"],
                    "--key-file",
                    tls["client_key"],
                    "--json",
                ],
                capsys,
            )
            assert rc == 0, err
            assert joined["node_key"] == node_key and joined["protocol_version"] == "1.1"
            ident_doc = json.loads(Path(identity).read_text(encoding="utf-8"))
            assert ident_doc["private_key"] not in out and ident_doc["private_key"] not in err
            assert Path(identity).stat().st_mode & 0o777 == 0o600
            assert NodeIdentity.load(identity).credential_id is not None
            _wait_connected(hub, node_key)
            nodes[label] = {
                "node_key": node_key,
                "node_cfg": node_cfg,
                "core_cfg": core_cfg,
                "identity": identity,
                "home": str(home),
            }

        # Reuse of a single-use invite fails closed with a coded error.
        rc_reuse, _, _, err_reuse = _cli(
            [
                "federation",
                "join",
                "--config",
                nodes["mac"]["node_cfg"],
                "--invite-file",
                invite_mac,
                "--ca-file",
                tls["ca"],
                "--cert-file",
                tls["client_cert"],
                "--key-file",
                tls["client_key"],
            ],
            capsys,
        )
        # The MAC identity is already enrolled locally, so join refuses before any
        # network attempt (single-use invites are still enforced at the Hub when a
        # fresh identity file reuses one).
        assert rc_reuse == 4 and "already enrolled" in err_reuse

        for label in ("mac", "omarchy"):
            event = threading.Event()
            stop_events.append(event)
            info = nodes[label]

            def worker(info: dict[str, str] = info, event: threading.Event = event) -> None:
                try:
                    run_node(
                        info["node_cfg"],
                        info["core_cfg"],
                        ca_file=tls["ca"],
                        cert_file=tls["client_cert"],
                        key_file=tls["client_key"],
                        stop_event=event,
                        poll_wait_s=0,
                    )
                except BaseException as exc:  # pragma: no cover - surfaced below
                    node_errors.append(exc)

            thread = threading.Thread(target=worker, daemon=True, name=f"node-{label}")
            thread.start()
            threads.append(thread)
        for node_key in (NODE_A, NODE_B):
            _wait_connected(hub, node_key)
        time.sleep(0.2)
        assert not node_errors, [repr(e) for e in node_errors]

        auth = load_consumer_auth(hub_summary["consumer_auth_file"])
        bridge = build_http_bridge(
            auth,
            ca_file=tls["ca"],
            cert_file=tls["client_cert"],
            key_file=tls["client_key"],
            timeout_s=3.0,
        )
        assert bridge.tls_ready is True
        assert token not in json.dumps(bridge.summary(), sort_keys=True)

        # Local baseline before/after: a provider-less server and the bridged server
        # must produce identical no-node_key documents, and the provider is never called.
        local_calls: list[tuple[str, dict[str, Any]]] = [
            ("fleet_boards", {}),
            ("fleet_tasks", {"board": "alpha"}),
            ("fleet_task_detail", {"board": "alpha", "task_id": "t1"}),
            ("fleet_agents", {}),
            ("fleet_sessions", {"profile": "alpha"}),
            ("fleet_session_messages", {"profile": "alpha", "session": "s1"}),
            ("fleet_session_search", {"profile": "alpha", "query": "needle"}),
            ("fleet_session_relations", {"profile": "alpha", "session": "s1"}),
            ("fleet_workers", {"board": "alpha"}),
        ]
        before_server = server_mod.build_server(cfg_mac, tmp_root=tmp_path / "scratch-before")
        before: dict[str, Any] = {}
        for tool, args in local_calls:
            is_error, doc, _text = _run(before_server, tool, dict(args))
            assert is_error is False, doc
            before[tool] = _strip_volatile(doc)

        forbidden = _ForbiddenProvider()
        forbidden_server = server_mod.build_server(
            cfg_mac, tmp_root=tmp_path / "scratch-forbidden", hub_query=forbidden
        )
        for tool, args in local_calls:
            is_error, doc, _text = _run(forbidden_server, tool, dict(args))
            assert is_error is False, doc
            assert forbidden.calls == []
            assert doc.get("via") is None
            assert not str(doc.get("source", "")).startswith("hub/")

        mcp = server_mod.build_server(cfg_mac, tmp_root=tmp_path / "scratch", hub_query=bridge)
        after: dict[str, Any] = {}
        for tool, args in local_calls:
            is_error, doc, _text = _run(mcp, tool, dict(args))
            assert is_error is False, doc
            after[tool] = _strip_volatile(doc)
        assert after == before
        assert forbidden.calls == []

        # Default-off still refuses node_key instead of falling back to a local read.
        no_hub_doc = _run(before_server, "fleet_boards", {"node_key": NODE_A})[1]
        assert no_hub_doc["state"] == "unknown"
        assert no_hub_doc["code"] == "E_FEDERATION_DISABLED"
        assert no_hub_doc["value"] is None

        # Read boards/tasks/task detail/agents/sessions list+detail from BOTH nodes
        # through the existing 18 MCP tools with node_key over Hub serve + mTLS bridge.
        for label, node_key, marker in (
            ("mac", NODE_A, "MACNODE"),
            ("omarchy", NODE_B, "OMARCHYNODE"),
        ):
            is_error, boards, text = _run(mcp, "fleet_boards", {"node_key": node_key})
            assert is_error is False and boards["state"] == "ok", boards
            assert boards["via"] == "hub" and boards["node_key"] == node_key
            assert boards["source"] == f"hub/{node_key}"
            slugs = {row.get("board") for row in boards["value"]["boards"] if isinstance(row, dict)}
            assert "alpha" in slugs
            assert SECRET not in text and nodes[label]["home"] not in text

            is_error, tasks, text = _run(
                mcp, "fleet_tasks", {"board": "alpha", "node_key": node_key}
            )
            assert is_error is False and tasks["state"] == "ok", tasks
            assert tasks["via"] == "hub" and tasks["node_key"] == node_key
            ids = {row.get("id") for row in tasks["value"]["tasks"] if isinstance(row, dict)}
            assert {"t1", "t2"} <= ids
            assert SECRET not in text and nodes[label]["home"] not in text

            is_error, detail, text = _run(
                mcp,
                "fleet_task_detail",
                {"board": "alpha", "task_id": "t1", "node_key": node_key},
            )
            assert is_error is False and detail["state"] == "ok", detail
            task = detail["value"].get("task")
            assert isinstance(task, dict) and task["id"] == "t1"
            assert marker in str(task.get("title", ""))
            assert SECRET not in text and nodes[label]["home"] not in text

            is_error, comments, text = _run(
                mcp,
                "fleet_task_comments",
                {"board": "alpha", "task_id": "t1", "node_key": node_key},
            )
            assert is_error is False and comments["state"] in ("ok", "empty"), comments
            assert SECRET not in text and nodes[label]["home"] not in text

            is_error, events, text = _run(
                mcp,
                "fleet_task_events",
                {"board": "alpha", "task_id": "t1", "node_key": node_key},
            )
            assert is_error is False and events["state"] in ("ok", "empty"), events
            assert SECRET not in text and nodes[label]["home"] not in text

            is_error, agents, text = _run(mcp, "fleet_agents", {"node_key": node_key})
            assert is_error is False and agents["state"] in ("ok", "empty"), agents
            assert agents["via"] == "hub" and agents["node_key"] == node_key
            assert SECRET not in text and nodes[label]["home"] not in text

            is_error, sessions, text = _run(
                mcp, "fleet_sessions", {"profile": "alpha", "node_key": node_key}
            )
            assert is_error is False and sessions["state"] == "ok", sessions
            rows = sessions["value"].get("sessions")
            assert isinstance(rows, list) and rows, sessions
            assert any(marker in str(row.get("title", "")) for row in rows if isinstance(row, dict))
            assert SECRET not in text and nodes[label]["home"] not in text

            is_error, messages, text = _run(
                mcp,
                "fleet_session_messages",
                {"profile": "alpha", "session": "s1", "node_key": node_key},
            )
            assert is_error is False and messages["state"] == "ok", messages
            assert messages["via"] == "hub" and messages["node_key"] == node_key
            assert SECRET not in text and nodes[label]["home"] not in text

            is_error, search, text = _run(
                mcp,
                "fleet_session_search",
                {"profile": "alpha", "query": "needle", "node_key": node_key},
            )
            assert is_error is False and search["state"] in ("ok", "empty"), search
            assert SECRET not in text and nodes[label]["home"] not in text

            is_error, relations, text = _run(
                mcp,
                "fleet_session_relations",
                {"profile": "alpha", "session": "s1", "node_key": node_key},
            )
            assert is_error is False and relations["state"] == "ok", relations
            assert relations["via"] == "hub" and relations["node_key"] == node_key
            assert "messages" not in json.dumps(relations)
            assert SECRET not in text and nodes[label]["home"] not in text

            is_error, workers, text = _run(
                mcp, "fleet_workers", {"board": "alpha", "node_key": node_key}
            )
            assert is_error is False and workers["state"] in ("ok", "empty"), workers
            assert workers["via"] == "hub" and workers["node_key"] == node_key
            assert SECRET not in text and nodes[label]["home"] not in text

        # Denied == not_found (no-oracle): "beta" is allowed by the consumer scope
        # but denied by the node export allowlist; "gamma" does not exist at all.
        for node_key in (NODE_A, NODE_B):
            denied = _run(mcp, "fleet_tasks", {"board": "beta", "node_key": node_key})[1]
            missing = _run(mcp, "fleet_tasks", {"board": "gamma", "node_key": node_key})[1]
            assert denied["state"] == "unknown" and denied["code"] == "E_NOT_FOUND"
            assert denied["value"] is None
            assert (denied["state"], denied["code"], denied["reason"], denied["value"]) == (
                missing["state"],
                missing["code"],
                missing["reason"],
                missing["value"],
            )
            assert "ALLOWLIST" not in json.dumps(denied, sort_keys=True)

        # Worker-stopped requires targeted durable evidence (task_id) on v1.1.
        # The frozen 18-tool fleet_workers schema exposes no task_id parameter, so the
        # targeted query goes through the same bridge provider directly; the connected
        # worker still returns every ordinary MCP tool read above.
        stopped = bridge.query("fleet_workers", NODE_A, {"board": "alpha", "task_id": "t1"})
        assert stopped["state"] == "stopped", json.dumps(stopped)
        assert stopped["code"] is None and stopped["live"] is True
        assert stopped["value"]["workers"][0]["worker_state"] == "stopped"
        assert stopped.get("stop_evidence") or stopped["value"]["workers"][0]["stop_evidence"]
        unfiltered = _run(mcp, "fleet_workers", {"board": "alpha", "node_key": NODE_A})[1]
        assert unfiltered["state"] != "stopped"

        # Disconnect Omarchy: the same reads become unreachable, never empty/stopped;
        # Mac stays connected and readable.
        stop_events[1].set()
        threads[1].join(timeout=6.0)
        lost_omarchy = _run(mcp, "fleet_boards", {"node_key": NODE_B})[1]
        assert lost_omarchy["state"] == "unreachable", json.dumps(lost_omarchy)
        assert lost_omarchy["code"] == "E_TRANSPORT_TIMEOUT"
        assert lost_omarchy["value"] is None and lost_omarchy["live"] is False
        assert lost_omarchy["state"] not in ("empty", "stopped")
        mac_still = _run(mcp, "fleet_boards", {"node_key": NODE_A})[1]
        assert mac_still["state"] == "ok", mac_still
        assert lost_omarchy["node_key"] == NODE_B and mac_still["node_key"] == NODE_A

        # Disconnect Mac too: durable stopped evidence is NOT reported while the host
        # is unreachable (worker-stopped vs host-unreachable).
        stop_events[0].set()
        threads[0].join(timeout=6.0)
        lost_stopped = bridge.query("fleet_workers", NODE_A, {"board": "alpha", "task_id": "t1"})
        assert lost_stopped["state"] == "unreachable", json.dumps(lost_stopped)
        assert lost_stopped["code"] == "E_TRANSPORT_TIMEOUT"
        assert lost_stopped["value"] is None and lost_stopped["live"] is False
        assert lost_stopped["state"] not in ("stopped", "empty")

        # Revoked consumer fails closed through the MCP tool surface; local reads stay.
        rc_revoke, revoked, out, err = _cli(
            [
                "federation",
                "revoke",
                "--config",
                hub_config,
                "--consumer-id",
                CONSUMER_ID,
                "--json",
            ],
            capsys,
        )
        assert rc_revoke == 0, err
        assert revoked["revoked"] == "consumer" and revoked["changed"] >= 1
        assert CONSUMER_ID not in json.dumps(revoked) or revoked["consumer_id"] == CONSUMER_ID
        revoked_env = _run(mcp, "fleet_boards", {"node_key": NODE_A})[1]
        assert revoked_env["state"] == "unknown", json.dumps(revoked_env)
        assert revoked_env["code"] in ("E_AUTH_DENIED", "E_CONSUMER_REVOKED")
        assert revoked_env["value"] is None and revoked_env["via"] == "hub"
        local_after_revoke = _run(mcp, "fleet_boards", {})[1]
        assert local_after_revoke["state"] == "ok"
        assert local_after_revoke.get("via") is None

        # Hub down: the bridge fails closed as unreachable, never empty or local.
        server.stop()
        down = _run(mcp, "fleet_boards", {"node_key": NODE_A})[1]
        assert down["state"] == "unreachable", json.dumps(down)
        assert down["code"] == "E_TRANSPORT_UNAVAILABLE"
        assert down["value"] is None
        assert down["state"] != "empty"
        assert not node_errors, node_errors
    finally:
        for event in stop_events:
            event.set()
        for thread in threads:
            thread.join(timeout=6.0)
        server.stop()
        hub.close()


@pytest.mark.federation
def test_revoke_node_helper_is_recorded_in_hub_state(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    port = _free_port()
    hub_config = str(tmp_path / "hub.json")
    rc, summary, _, err = _cli(
        [
            "federation",
            "hub-init",
            "--config",
            hub_config,
            "--state-dir",
            str(tmp_path / "state"),
            "--hub-id",
            "hub-revoke-synthetic",
            "--listen-port",
            str(port),
            "--consumer-id",
            "revoke-consumer",
            "--node-key",
            NODE_A,
            "--board",
            "alpha",
            "--profile",
            "alpha",
            "--tls-dir",
            str(tmp_path / "tls"),
        ],
        capsys,
    )
    assert rc == 0, err
    invite_path = str(tmp_path / "invite.json")
    rc, _, _, err = _cli(
        [
            "federation",
            "invite",
            "--config",
            hub_config,
            "--out",
            invite_path,
            "--node-key",
            NODE_A,
        ],
        capsys,
    )
    assert rc == 0, err
    fed_cfg = FederationConfig.from_mapping(
        json.loads(Path(hub_config).read_text(encoding="utf-8"))
    )
    hub, server = create_hub_server(fed_cfg, query_timeout_s=0.5)
    server.start()
    try:
        node_cfg = str(tmp_path / "node.json")
        core_cfg = str(tmp_path / "core.json")
        identity = str(tmp_path / "identity.json")
        rc, _, _, err = _cli(
            [
                "federation",
                "node-init",
                "--config",
                node_cfg,
                "--core-config",
                core_cfg,
                "--identity",
                identity,
                "--node-key",
                NODE_A,
                "--home-rel",
                "mac/home",
                "--hub-url",
                server.base_url + "/v1",
                "--hub-fingerprint",
                summary["hub_fingerprint"],
                "--home",
                str(tmp_path / "home"),
                "--board",
                "alpha",
                "--profile",
                "alpha",
            ],
            capsys,
        )
        assert rc == 0, err
        rc, joined, _, err = _cli(
            [
                "federation",
                "join",
                "--config",
                node_cfg,
                "--invite-file",
                invite_path,
                "--ca-file",
                summary["tls"]["ca"],
                "--cert-file",
                summary["tls"]["client_cert"],
                "--key-file",
                summary["tls"]["client_key"],
            ],
            capsys,
        )
        assert rc == 0, err
        assert joined["state"] == "connected"
        _wait_connected(hub, NODE_A)
    finally:
        server.stop()
        hub.close()

    rc, revoked, _, err = _cli(
        [
            "federation",
            "revoke",
            "--config",
            hub_config,
            "--node-key",
            NODE_A,
            "--json",
        ],
        capsys,
    )
    assert rc == 0, err
    assert revoked["revoked"] == "node" and revoked["changed"] >= 1

    restored_cfg = FederationConfig.from_mapping(
        json.loads(Path(hub_config).read_text(encoding="utf-8"))
    )
    from hermes_fleetwatch.federation.hub import HubCore
    from hermes_fleetwatch.federation.serve import load_hub_keypair

    restored = HubCore.from_config(
        restored_cfg, hub_keypair=load_hub_keypair(restored_cfg.hub_key_file)
    )
    try:
        assert restored.node_status(NODE_A)["state"] == "revoked"
    finally:
        restored.close()


@pytest.mark.federation
def test_helper_writes_reject_relative_and_group_writable_paths(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rc, _, _, err = _cli(
        [
            "federation",
            "hub-init",
            "--config",
            "relative.json",
            "--state-dir",
            str(tmp_path / "state"),
            "--hub-id",
            "hub-bad",
            "--listen-port",
            "8787",
            "--consumer-id",
            "consumer-bad",
            "--tls-dir",
            str(tmp_path / "tls"),
        ],
        capsys,
    )
    assert rc == 4 and "absolute" in err

    loose = tmp_path / "loose"
    loose.mkdir()
    loose.chmod(0o777)
    rc, _, _, err = _cli(
        [
            "federation",
            "hub-init",
            "--config",
            str(loose / "hub.json"),
            "--state-dir",
            str(tmp_path / "state2"),
            "--hub-id",
            "hub-bad",
            "--listen-port",
            "8787",
            "--consumer-id",
            "consumer-bad",
            "--tls-dir",
            str(tmp_path / "tls2"),
        ],
        capsys,
    )
    assert rc == 4 and "world-writable" in err
    loose.chmod(0o700)


@pytest.mark.federation
def test_hub_init_consumer_rate_limit_default_and_override(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def init(name: str, extra: list[str]) -> tuple[int, dict[str, Any], str, str]:
        return _cli(
            [
                "federation",
                "hub-init",
                "--config",
                str(tmp_path / f"{name}-hub.json"),
                "--state-dir",
                str(tmp_path / f"{name}-state"),
                "--hub-id",
                "hub-rate-limit",
                "--listen-port",
                str(_free_port()),
                "--consumer-id",
                CONSUMER_ID,
                "--node-key",
                NODE_A,
                "--board",
                "alpha",
                "--profile",
                "alpha",
                "--tls-dir",
                str(tmp_path / f"{name}-tls"),
                "--json",
                *extra,
            ],
            capsys,
        )

    rc, summary, _, err = init("default", [])
    assert rc == 0, err
    default_cfg = json.loads(Path(summary["config"]).read_text(encoding="utf-8"))
    default_limit = default_cfg["federation"]["hub"]["consumers"][CONSUMER_ID]["rate_limit_per_min"]
    assert CONSUMER_RATE_LIMIT == 30
    assert default_limit == CONSUMER_RATE_LIMIT
    assert summary["consumer_rate_limit_per_min"] == CONSUMER_RATE_LIMIT

    rc, summary, _, err = init("pilot", ["--consumer-rate-limit", "240"])
    assert rc == 0, err
    pilot_cfg = json.loads(Path(summary["config"]).read_text(encoding="utf-8"))
    pilot_limit = pilot_cfg["federation"]["hub"]["consumers"][CONSUMER_ID]["rate_limit_per_min"]
    assert pilot_limit == 240
    assert summary["consumer_rate_limit_per_min"] == 240

    rc, _, _, err = init("invalid", ["--consumer-rate-limit", "0"])
    assert rc == 4 and "positive" in err


@pytest.mark.federation
def test_join_fingerprint_comparison_normalizes_sha256_prefix(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    hub_config = str(tmp_path / "hub.json")
    rc, summary, _, err = _cli(
        [
            "federation",
            "hub-init",
            "--config",
            hub_config,
            "--state-dir",
            str(tmp_path / "state"),
            "--hub-id",
            "hub-fp-prefix",
            "--listen-port",
            str(_free_port()),
            "--consumer-id",
            CONSUMER_ID,
            "--node-key",
            NODE_A,
            "--node-key",
            NODE_B,
            "--board",
            "alpha",
            "--profile",
            "alpha",
            "--tls-dir",
            str(tmp_path / "tls"),
            "--json",
        ],
        capsys,
    )
    assert rc == 0, err
    pinned_prefixed = summary["hub_fingerprint"]
    assert pinned_prefixed.startswith("sha256:")
    pinned_unprefixed = pinned_prefixed.removeprefix("sha256:")

    invite_a = str(tmp_path / "invite-a.json")
    invite_b = str(tmp_path / "invite-b.json")
    for out_path, node_key in ((invite_a, NODE_A), (invite_b, NODE_B)):
        rc, _, _, err = _cli(
            [
                "federation",
                "invite",
                "--config",
                hub_config,
                "--out",
                out_path,
                "--node-key",
                node_key,
                "--home-rel",
                f"{node_key[:4]}/home",
            ],
            capsys,
        )
        assert rc == 0, err

    # Prefix normalization direction 1: invite unprefixed, node config pinned with sha256:.
    invite_doc = json.loads(Path(invite_a).read_text(encoding="utf-8"))
    invite_doc["hub_fingerprint"] = invite_doc["hub_fingerprint"].removeprefix("sha256:")
    Path(invite_a).write_text(json.dumps(invite_doc), encoding="utf-8")

    fed_cfg = FederationConfig.from_mapping(
        json.loads(Path(hub_config).read_text(encoding="utf-8"))
    )
    hub, server = create_hub_server(fed_cfg, query_timeout_s=2.0)
    server.start()
    try:

        def prepare_and_join(
            label: str,
            node_key: str,
            hub_fingerprint: str,
            invite_file: str,
            home_rel: str,
        ) -> tuple[int, dict[str, Any], str, str]:
            node_cfg = str(tmp_path / f"{label}-node.json")
            core_cfg = str(tmp_path / f"{label}-core.json")
            identity = str(tmp_path / f"{label}-identity.json")
            rc, _, _, err = _cli(
                [
                    "federation",
                    "node-init",
                    "--config",
                    node_cfg,
                    "--core-config",
                    core_cfg,
                    "--identity",
                    identity,
                    "--node-key",
                    node_key,
                    "--home-rel",
                    home_rel,
                    "--hub-url",
                    server.base_url + "/v1",
                    "--hub-fingerprint",
                    hub_fingerprint,
                    "--home",
                    str(tmp_path / f"{label}-home"),
                    "--board",
                    "alpha",
                    "--profile",
                    "alpha",
                ],
                capsys,
            )
            assert rc == 0, err
            rc, joined, _, err = _cli(
                [
                    "federation",
                    "join",
                    "--config",
                    node_cfg,
                    "--invite-file",
                    invite_file,
                    "--ca-file",
                    summary["tls"]["ca"],
                    "--cert-file",
                    summary["tls"]["client_cert"],
                    "--key-file",
                    summary["tls"]["client_key"],
                    "--json",
                ],
                capsys,
            )
            return rc, joined, identity, err

        rc, joined, _, err = prepare_and_join(
            "a", NODE_A, pinned_prefixed, invite_a, f"{NODE_A[:4]}/home"
        )
        assert rc == 0, (err, joined)
        assert joined["state"] == "connected"
        _wait_connected(hub, NODE_A)

        # Prefix normalization direction 2: invite prefixed, node config pinned unprefixed.
        rc, joined, _, err = prepare_and_join(
            "b", NODE_B, pinned_unprefixed, invite_b, f"{NODE_B[:4]}/home"
        )
        assert rc == 0, err
        assert joined["state"] == "connected"
        _wait_connected(hub, NODE_B)

        # A genuine mismatch still aborts before any identity is written.
        rc, _, identity_mismatch, err = prepare_and_join(
            "mismatch",
            NODE_A,
            "sha256:" + "0" * 64,
            invite_a,
            f"{NODE_A[:4]}/home",
        )
        assert rc == 4 and "does not match" in err
        assert not Path(identity_mismatch).exists()
    finally:
        server.stop()
        hub.close()
