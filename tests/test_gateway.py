"""§5.1 gateway liveness: consensus, topology, and never trusting a literal state."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from hermes_fleetwatch.core.config import Config
from hermes_fleetwatch.core.gateway import collect_gateway


def _cfg(home: Path) -> Config:
    return Config.from_mapping({"homes": [str(home)], "boards": {"include": ["*"]}})


def test_root_pid_file_is_live(home: Path, tmp_path: Path) -> None:
    gw = collect_gateway(home, _cfg(home), now=int(time.time()), tmp_root=tmp_path / "s")
    pid = gw["gateway.pid"]
    assert pid["state"] == "ok"
    assert pid["value"]["alive"] is True
    assert pid["value"]["pid"] == os.getpid()


def test_dead_profile_lock_is_reported_not_alive(
    home: Path, tmp_path: Path, seeded_dead_pid: int
) -> None:
    gw = collect_gateway(home, _cfg(home), now=int(time.time()), tmp_root=tmp_path / "s")
    locks = gw["gateway.locks"]["value"]
    assert [row["label"] for row in locks] == ["maint"]
    assert locks[0]["pid"] == seeded_dead_pid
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
    # No freshness budget on boot artifacts (RV-M1 R-B3-1): the record is attested by
    # the live pid and its recorded start time, not by mtime.
    assert gw["gateway.lifecycle"]["value"]["alive"] is True
    assert gw["gateway.lifecycle"]["value"]["start_time_match"] is True
    assert gw["gateway.lifecycle"]["state"] == "ok"


def _rewrite(path: Path, **fields: object) -> None:
    data = json.loads(path.read_text(encoding="utf-8"))
    data.update(fields)
    path.write_text(json.dumps(data), encoding="utf-8")


def _age(path: Path, hours: float = 48.0) -> None:
    stamp = time.time() - hours * 3600
    os.utime(path, (stamp, stamp))


def test_boot_artifacts_are_not_mtime_aged(home: Path, tmp_path: Path) -> None:
    """RV-M1 R-B3-1: pid/lock/lifecycle are judged by liveness, never by file age."""
    _age(home / "gateway.pid")
    _age(home / "state" / "gateway.lifecycle.json")
    gw = collect_gateway(home, _cfg(home), now=int(time.time()), tmp_root=tmp_path / "s")
    assert gw["gateway.pid"]["state"] == "ok"
    assert gw["gateway.pid"]["value"]["verdict"] == "live"
    assert gw["gateway.lifecycle"]["state"] == "ok"
    # The age is still reported, it just carries no verdict.
    assert gw["gateway.lifecycle"]["value"]["file_age_s"] > 47 * 3600


def test_heartbeat_is_still_mtime_aged(home: Path, tmp_path: Path) -> None:
    """Only the *derived* heartbeat artefacts keep a freshness budget."""
    _rewrite(home / "state" / "gateway.heartbeat", updated_at=int(time.time()) - 48 * 3600)
    gw = collect_gateway(home, _cfg(home), now=int(time.time()), tmp_root=tmp_path / "s")
    beat = gw["gateway.heartbeat"]
    assert beat["state"] == "stale"
    assert beat["code"] == "E_STALE_BUDGET"


def test_pid_reuse_is_unknown_not_healthy(home: Path, tmp_path: Path) -> None:
    """A live pid whose recorded start time differs is a different process entirely."""
    _rewrite(home / "gateway.pid", start_time=1_000_000_000.0)
    _rewrite(
        home / "profiles" / "maint" / "gateway.lock",
        pid=os.getpid(),
        start_time=1_000_000_000.0,
    )
    gw = collect_gateway(home, _cfg(home), now=int(time.time()), tmp_root=tmp_path / "s")
    pid = gw["gateway.pid"]
    assert pid["state"] == "unknown"
    assert pid["code"] == "E_SCHEMA_MISMATCH"
    assert pid["value"]["start_time_match"] is False
    assert pid["value"]["verdict"] == "reused"
    locks = gw["gateway.locks"]
    assert locks["state"] == "unknown"
    assert locks["code"] == "E_SCHEMA_MISMATCH"
    assert locks["value"][0]["verdict"] == "reused"


def test_lifecycle_for_dead_pid_is_unknown(tmp_path: Path) -> None:
    """Phase evidence is only evidence while the pid it names is alive."""
    from tests.fixtures import build_hermes_home, spawn_and_reap_pid

    home = build_hermes_home(tmp_path, now=int(time.time()))
    _rewrite(home / "state" / "gateway.lifecycle.json", pid=spawn_and_reap_pid())
    gw = collect_gateway(home, _cfg(home), now=int(time.time()), tmp_root=tmp_path / "s")
    life = gw["gateway.lifecycle"]
    assert life["state"] == "unknown"
    assert life["code"] == "E_NOT_FOUND"
    assert life["value"]["alive"] is False


def test_start_time_probe_uses_the_proc_seam(home: Path, tmp_path: Path) -> None:
    """``ps -o lstart= -p <pid>`` goes through the injected read-only seam."""
    from hermes_fleetwatch.core.gateway import _local_lstart, _normalize_lstart

    recorded = json.loads((home / "gateway.pid").read_text(encoding="utf-8"))["start_time"]
    expected = _normalize_lstart(_local_lstart(recorded))
    seen: list[list[str]] = []

    def fake_run(argv: list[str]) -> tuple[int, str]:
        seen.append(list(argv))
        return 0, expected + "\n"

    gw = collect_gateway(
        home, _cfg(home), now=int(time.time()), tmp_root=tmp_path / "s", run=fake_run
    )
    assert gap_ok(seen)
    assert gw["gateway.pid"]["value"]["start_time_match"] is True


def gap_ok(seen: list[list[str]]) -> bool:
    return bool(seen) and seen[0][:3] == ["ps", "-o", "lstart="] and seen[0][3] == "-p"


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
    # No recorded start_time on purpose: this test is about topology, and a start-time
    # comparison would run a real ``ps`` against pids that may or may not exist on the
    # runner (pid 111/222 are often taken), making the test host-dependent. With no
    # recorded start time the verdict is pid-alive only, which the seam controls.
    home = tmp_path / "h"
    for profile in ("p1", "p2"):
        (home / "profiles" / profile).mkdir(parents=True)
        (home / "profiles" / profile / "gateway.lock").write_text(
            json.dumps({"pid": 222, "kind": "gateway"}), encoding="utf-8"
        )
    (home / "gateway.pid").write_text(json.dumps({"pid": 111, "kind": "gateway"}), encoding="utf-8")
    gw = collect_gateway(
        home,
        _cfg(home),
        now=int(time.time()),
        tmp_root=tmp_path / "s",
        pid_alive=lambda pid: pid in (111, 222),
        run=lambda argv: (1, ""),
    )
    topo = gw["gateway.topology"]["value"]
    assert topo["mode"] == "multi-gateway"
    assert topo["live_pids"] == [111, 222]
    # Consensus stays per-pid; it never merges claims across gateways.
    claims = gw["gateway.consensus"]["value"]["claims"]
    assert set(claims) == {"111", "222"}


def _retarget(home: Path, pid: int) -> None:
    """Point every pid-bearing gateway artefact at ``pid`` (fixture surgery)."""
    for rel in (
        "gateway.pid",
        "state/gateway.heartbeat",
        "state/gateway.lifecycle.json",
    ):
        path = home / rel
        data = json.loads(path.read_text(encoding="utf-8"))
        data["pid"] = pid
        path.write_text(json.dumps(data), encoding="utf-8")


def _two_gateway_home(tmp_path: Path, *, extra_lock: bool = True) -> Path:
    from tests.fixtures import build_hermes_home

    home = build_hermes_home(tmp_path / "h", now=int(time.time()))
    _retarget(home, 111)
    (home / "profiles" / "maint" / "gateway.lock").write_text(
        json.dumps({"pid": 222, "kind": "gateway", "start_time": 1}), encoding="utf-8"
    )
    if extra_lock:
        (home / "profiles" / "chief").mkdir(parents=True, exist_ok=True)
        (home / "profiles" / "chief" / "gateway.lock").write_text(
            json.dumps({"pid": 222, "kind": "gateway", "start_time": 1}),
            encoding="utf-8",
        )
    return home


def _collect_two(tmp_path: Path, home: Path, pids: tuple[int, ...] = (111, 222)) -> dict[str, Any]:
    return collect_gateway(
        home,
        _cfg(home),
        now=int(time.time()),
        tmp_root=tmp_path / "s",
        pid_alive=lambda pid: pid in pids,
        run=lambda argv: (1, ""),
    )


def test_consensus_is_per_gateway_and_all_must_agree(tmp_path: Path) -> None:
    """RV-M1 R-B3-2: two live gateways, both confirmed, is ok — not a blanket unknown."""
    home = _two_gateway_home(tmp_path)
    consensus = _collect_two(tmp_path, home)["gateway.consensus"]
    assert consensus["state"] == "ok", consensus["reason"]
    per = consensus["value"]["per_gateway"]
    assert set(per) == {"111", "222"}
    assert per["111"]["verdict"] == "running"
    assert per["222"]["verdict"] == "running"
    assert per["222"]["signals"] == ["gateway.lock:chief", "gateway.lock:maint"]
    assert per["111"]["fresh_count"] >= 2
    # Multi-gateway: no single pid represents the host.
    assert consensus["value"]["pid"] is None
    assert consensus["value"]["topology"] == "multi-gateway"


def test_consensus_names_the_failing_gateway(tmp_path: Path) -> None:
    """One gateway at consensus, one silent => not ok, and the silent pid is named."""
    home = _two_gateway_home(tmp_path, extra_lock=False)
    consensus = _collect_two(tmp_path, home)["gateway.consensus"]
    assert consensus["state"] == "unknown"
    per = consensus["value"]["per_gateway"]
    assert per["111"]["verdict"] == "running"
    assert per["222"]["verdict"] == "insufficient-signals"
    assert per["222"]["fresh_count"] == 1
    assert "222" in consensus["reason"]
    assert consensus["code"] == "E_PARSE"


def test_consensus_counts_only_fresh_signals(tmp_path: Path, seeded_dead_pid: int) -> None:
    """A stale heartbeat drops out of the per-gateway evidence instead of counting."""
    home = _two_gateway_home(tmp_path)
    beat = home / "state" / "gateway.heartbeat"
    data = json.loads(beat.read_text(encoding="utf-8"))
    data["updated_at"] = int(time.time()) - 48 * 3600
    beat.write_text(json.dumps(data), encoding="utf-8")
    consensus = _collect_two(tmp_path, home)["gateway.consensus"]
    signals = consensus["value"]["per_gateway"]["111"]["signals"]
    assert "gateway.heartbeat" not in signals
    assert consensus["state"] == "ok"  # still >= 2 fresh signals
    # The dead-on-arrival lock pid never becomes a gateway.
    assert str(seeded_dead_pid) not in consensus["value"]["per_gateway"]


def test_no_live_pid_is_topology_none(tmp_path: Path) -> None:
    home = tmp_path / "h"
    home.mkdir()
    gw = collect_gateway(
        home, _cfg(home), now=int(time.time()), tmp_root=tmp_path / "s", pid_alive=lambda pid: False
    )
    assert gw["gateway.topology"]["state"] == "unknown"
    assert gw["gateway.topology"]["value"]["mode"] == "none"
    assert gw["gateway.consensus"]["state"] == "unknown"


def test_missing_gateway_inputs_are_unreachable_not_found(tmp_path: Path) -> None:
    """RV-M1 R-B3-3: absent inputs on a scanned home are unreachable, not unknown."""
    home = tmp_path / "h"
    home.mkdir()
    gw = collect_gateway(
        home,
        _cfg(home),
        now=int(time.time()),
        tmp_root=tmp_path / "s",
        pid_alive=lambda pid: False,
    )
    for signal_name in (
        "gateway.pid",
        "gateway.heartbeat",
        "gateway.lifecycle",
        "gateway.state",
        "gateway.heartbeats",
    ):
        assert gw[signal_name]["state"] == "unreachable", signal_name
        assert gw[signal_name]["code"] == "E_NOT_FOUND", signal_name


def test_malformed_gateway_json_stays_unknown_parse(home: Path, tmp_path: Path) -> None:
    """A present-but-broken record is a read-time fault: unknown + E_PARSE."""
    (home / "state" / "gateway.lifecycle.json").write_text("{not json", encoding="utf-8")
    gw = collect_gateway(home, _cfg(home), now=int(time.time()), tmp_root=tmp_path / "s")
    life = gw["gateway.lifecycle"]
    assert life["state"] == "unknown"
    assert life["code"] == "E_PARSE"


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
