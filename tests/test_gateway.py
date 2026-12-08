"""§5.1 gateway liveness: consensus, topology, and never trusting a literal state."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

from hermes_fleetwatch.core.config import Config
from hermes_fleetwatch.core.gateway import collect_gateway


def _cfg(home: Path) -> Config:
    return Config.from_mapping({"homes": [str(home)]})


def test_root_pid_file_is_live(home: Path, tmp_path: Path) -> None:
    gw = collect_gateway(home, _cfg(home), now=int(time.time()), tmp_root=tmp_path / "s")
    pid = gw["gateway.pid"]
    assert pid["state"] == "ok"
    assert pid["value"]["alive"] is True
    assert pid["value"]["pid"] == os.getpid()


def test_dead_profile_lock_is_reported_not_alive(home: Path, tmp_path: Path) -> None:
    gw = collect_gateway(home, _cfg(home), now=int(time.time()), tmp_root=tmp_path / "s")
    locks = gw["gateway.locks"]["value"]
    assert [row["label"] for row in locks] == ["maint"]
    assert locks[0]["pid"] == 999999
    assert locks[0]["alive"] is False


def test_consensus_needs_two_agreeing_signals(home: Path, tmp_path: Path) -> None:
    gw = collect_gateway(home, _cfg(home), now=int(time.time()), tmp_root=tmp_path / "s")
    consensus = gw["gateway.consensus"]
    assert consensus["state"] == "ok"
    assert consensus["value"]["state"] == "running"
    assert consensus["value"]["signal_count"] >= 2
    assert str(os.getpid()) in consensus["value"]["claims"]


def test_heartbeat_and_lifecycle_are_read(home: Path, tmp_path: Path) -> None:
    gw = collect_gateway(home, _cfg(home), now=int(time.time()), tmp_root=tmp_path / "s")
    assert gw["gateway.heartbeat"]["value"]["pid"] == os.getpid()
    assert gw["gateway.heartbeat"]["value"]["fresh"] is True
    assert gw["gateway.lifecycle"]["value"]["phase"] == "running"
    assert gw["gateway.lifecycle"]["value"]["fresh"] is True


def test_gateway_state_platforms_are_nested(home: Path, tmp_path: Path) -> None:
    gw = collect_gateway(home, _cfg(home), now=int(time.time()), tmp_root=tmp_path / "s")
    value = gw["gateway.state"]["value"]
    assert value["served_profiles"] == ["chief", "maint"]
    assert value["session_store_status"] == "ok"
    assert value["code_sha"] == "deadbeefcafe1234"
    assert len(value["platforms"]) == 1
    row = value["platforms"][0]
    assert row["age_s"] <= 2
    assert {key: item for key, item in row.items() if key != "age_s"} == {
        "profile": "chief",
        "platform": "discord",
        "literal_state": "running",
        "effective_state": "running",
        "error_code": None,
        "error_message_present": False,
        "needs_attention": False,
        "retrying_since": None,
        "fresh": True,
        "auth_anomaly": False,
    }


def test_heartbeats_table_rows_are_read(home: Path, tmp_path: Path) -> None:
    gw = collect_gateway(home, _cfg(home), now=int(time.time()), tmp_root=tmp_path / "s")
    rows = gw["gateway.heartbeats"]["value"]["rows"]
    assert len(rows) == 1
    assert rows[0]["profile"] == "maint"
    assert rows[0]["fresh"] is True


def test_heartbeats_table_stale_row_is_stale(tmp_path: Path) -> None:
    home = tmp_path / "h"
    home.mkdir()
    from tests.fixtures import _write_state_db

    now = int(time.time())
    _write_state_db(
        home / "state.db",
        goals=[],
        loops=[],
        heartbeats=[
            {
                "backend_id": "default@host:42:deadbeef",
                "pid": 42,
                "started_at": float(now - 90_000),
                "last_heartbeat": float(now - 90_000),
                "profile": "p",
                "host": "host",
            }
        ],
    )
    gw = collect_gateway(home, _cfg(home), now=now, tmp_root=tmp_path / "s")
    rows = gw["gateway.heartbeats"]["value"]["rows"]
    assert rows[0]["fresh"] is False
    assert rows[0]["age_s"] >= 90_000
    # Row-level staleness is a fact; the read itself succeeded.
    assert gw["gateway.heartbeats"]["state"] == "ok"


def test_literal_running_is_not_trusted(tmp_path: Path) -> None:
    home = tmp_path / "h"
    home.mkdir()
    now = int(time.time())
    (home / "gateway_state.json").write_text(
        json.dumps(
            {
                "gateway_state": "running",
                "updated_at": now - 86_400,
                "platforms": {
                    "chief": {"discord": {"state": "running", "updated_at": now - 86_400}}
                },
            }
        ),
        encoding="utf-8",
    )
    gw = collect_gateway(home, _cfg(home), now=now, tmp_root=tmp_path / "s")
    state = gw["gateway.state"]
    assert state["state"] == "stale"
    assert state["value"]["literal_state"] == "running"
    assert state["value"]["effective_state"] == "stale"
    assert state["value"]["fresh"] is False
    # A stale literal plus zero live pids cannot produce a running consensus.
    assert gw["gateway.consensus"]["state"] == "unknown"
    assert gw["gateway.consensus"]["value"]["state"] == "unknown"
    assert gw["gateway.consensus"]["value"]["signal_count"] == 0


def test_topology_multiplex_for_one_shared_pid(home: Path, tmp_path: Path) -> None:
    gw = collect_gateway(home, _cfg(home), now=int(time.time()), tmp_root=tmp_path / "s")
    topo = gw["gateway.topology"]["value"]
    assert topo["mode"] == "multiplex"
    assert topo["live_pids"] == [os.getpid()]
    assert topo["served_profiles"] == ["chief", "maint"]


def test_topology_multi_gateway_for_distinct_pids(tmp_path: Path) -> None:
    home = tmp_path / "h"
    for profile in ("p1", "p2"):
        (home / "profiles" / profile).mkdir(parents=True)
        (home / "profiles" / profile / "gateway.lock").write_text(
            json.dumps({"pid": 222, "kind": "gateway", "start_time": 1}), encoding="utf-8"
        )
    (home / "gateway.pid").write_text(
        json.dumps({"pid": 111, "kind": "gateway", "start_time": 1}), encoding="utf-8"
    )
    gw = collect_gateway(
        home,
        _cfg(home),
        now=int(time.time()),
        tmp_root=tmp_path / "s",
        pid_alive=lambda pid: pid in (111, 222),
    )
    topo = gw["gateway.topology"]["value"]
    assert topo["mode"] == "multi-gateway"
    assert topo["live_pids"] == [111, 222]
    # Consensus stays per-pid; it never merges claims across gateways.
    claims = gw["gateway.consensus"]["value"]["claims"]
    assert set(claims) == {"111", "222"}


def test_no_live_pid_is_topology_none(tmp_path: Path) -> None:
    home = tmp_path / "h"
    home.mkdir()
    gw = collect_gateway(
        home, _cfg(home), now=int(time.time()), tmp_root=tmp_path / "s", pid_alive=lambda pid: False
    )
    assert gw["gateway.topology"]["state"] == "unknown"
    assert gw["gateway.topology"]["value"]["mode"] == "none"
    assert gw["gateway.consensus"]["state"] == "unknown"


def test_gateway_signals_are_all_envelopes(home: Path, tmp_path: Path) -> None:
    from hermes_fleetwatch.core import ENVELOPE_STATES

    gw = collect_gateway(home, _cfg(home), now=int(time.time()), tmp_root=tmp_path / "s")
    assert set(gw) == {
        "gateway.pid",
        "gateway.locks",
        "gateway.heartbeat",
        "gateway.lifecycle",
        "gateway.state",
        "gateway.heartbeats",
        "gateway.topology",
        "gateway.consensus",
    }
    for item in gw.values():
        assert item["state"] in ENVELOPE_STATES
        assert item["schema_version"] == 1
        if item["state"] != "ok":
            assert item["code"] and item["reason"]
