"""Multi-home snapshot assembly and exit-status mapping."""

from __future__ import annotations

from pathlib import Path

from hermes_fleetwatch.core import ENVELOPE_STATES
from hermes_fleetwatch.core.config import Config
from hermes_fleetwatch.core.snapshot import (
    LocalFleetSnapshot,
    NodeSnapshot,
    collect_local,
    exit_status,
)


def _cfg(*homes: Path) -> Config:
    return Config.from_mapping(
        {"homes": [str(home) for home in homes], "boards": {"include": ["*"]}}
    )


def test_single_home_returns_node_snapshot(home: Path, tmp_path: Path) -> None:
    snap = collect_local(_cfg(home), tmp_root=tmp_path / "s")
    assert isinstance(snap, NodeSnapshot)
    doc = snap.to_dict()
    assert doc["home"] == str(home)
    assert doc["node"]["value"]["hostname"]


def test_multi_home_returns_fleet_snapshot(home: Path, tmp_path: Path) -> None:
    second = tmp_path / "other"
    second.mkdir()
    snap = collect_local(_cfg(home, second), tmp_root=tmp_path / "s")
    assert isinstance(snap, LocalFleetSnapshot)
    doc = snap.to_dict()
    assert [item["home"] for item in doc["homes"]] == [str(home), str(second)]
    assert doc["homes"][0]["node"]["state"] == "ok"
    assert set(doc["homes"][0]["boards"]) == {"default", "alpha"}


def test_every_section_present_per_home(home: Path, tmp_path: Path) -> None:
    doc = collect_local(_cfg(home), tmp_root=tmp_path / "s").to_dict()
    for section in (
        "gateway",
        "profiles",
        "goals",
        "loops",
        "cron",
        "dispatch_guard",
        "worktrees",
        "logs",
    ):
        assert section in doc


def test_sections_are_envelopes(home: Path, tmp_path: Path) -> None:
    doc = collect_local(_cfg(home), tmp_root=tmp_path / "s").to_dict()
    assert doc["profiles"]["profiles"]["state"] in ENVELOPE_STATES
    assert doc["goals"]["state"] in ENVELOPE_STATES
    assert doc["loops"]["state"] in ENVELOPE_STATES
    assert doc["cron"]["state"] in ENVELOPE_STATES
    for env in doc["gateway"].values():
        assert env["state"] in ENVELOPE_STATES


def test_exit_status_zero_when_all_reachable(home: Path, tmp_path: Path) -> None:
    snap = collect_local(_cfg(home), tmp_root=tmp_path / "s")
    assert exit_status(snap) == 0


def test_exit_status_three_on_unreachable(tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    snap = collect_local(_cfg(empty), tmp_root=tmp_path / "s")
    assert exit_status(snap) == 3


def test_nodes_keep_home_identity(home: Path, tmp_path: Path) -> None:
    second = tmp_path / "second"
    second.mkdir()
    docs = collect_local(_cfg(home, second), tmp_root=tmp_path / "s").to_dict()["homes"]
    assert docs[0]["node"]["value"]["install_id"]
    assert docs[1]["node"]["value"]["install_id"] is None
    assert docs[0]["node"]["source"].startswith(str(home))


def test_local_fleet_config_echo(home: Path, tmp_path: Path) -> None:
    doc = collect_local(_cfg(home), tmp_root=tmp_path / "s").to_dict()
    assert doc["config_echo"]["homes"] == [str(home)]
    assert doc["schema_version"] == 1
