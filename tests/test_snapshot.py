"""Snapshot assembly and CLI contract tests (DESIGN §3.2, §6.3, §11 M1)."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path

import pytest

from hermes_fleetwatch.__main__ import EXIT_CONFIG, EXIT_PARTIAL, main
from hermes_fleetwatch.core import ENVELOPE_STATES, envelope, legal_states
from hermes_fleetwatch.core.config import Config
from hermes_fleetwatch.core.evidence import resolve
from hermes_fleetwatch.core.snapshot import (
    BOARD_SIGNALS,
    EXIT_OK,
    LocalFleetSnapshot,
    NodeSnapshot,
    collect_local,
    envelope_states,
    exit_status,
    has_unreachable,
    iter_envelopes,
)
from tests.fixtures import build_hermes_home


@pytest.fixture()
def home(tmp_path: Path) -> Path:
    return build_hermes_home(tmp_path)


def _cfg(home: Path, **extra: object) -> Config:
    data: dict[str, object] = {
        "homes": [str(home)],
        "boards": {"include": ["*"]},
        "sessions": {"allow_profiles": ["maint", "chief"]},
    }
    data.update(extra)
    return Config.from_mapping(data)


def _fake_snapshot(state: str) -> NodeSnapshot:
    code = {
        "unreachable": "E_NOT_FOUND",
        "unknown": "E_PARSE",
        "stale": "E_STALE_BUDGET",
    }.get(state)
    shared = envelope("kanban.tasks", value=[], state=state, reason="test", code=code)
    board = {signal: shared for signal in BOARD_SIGNALS}
    return NodeSnapshot(
        node=envelope("node.identity", state="ok", value={}),
        boards={"default": board},
        gateway={
            "gateway.consensus": envelope(
                "gateway.consensus", state="unknown", code="E_PLATFORM_UNSUPPORTED"
            )
        },
        profiles={
            "profiles.status": envelope("profiles.status", state="unknown", code="E_NOT_FOUND")
        },
        config_echo={},
        home="/tmp/hermes",
        read_at=1,
    )


def test_snapshot_shape(home: Path, tmp_path: Path) -> None:
    snap = collect_local(_cfg(home), tmp_root=tmp_path / "scratch", now=1_000_000)
    doc = snap.to_dict()
    assert doc["schema_version"] == 1
    assert doc["home"] == str(home)
    assert doc["read_at"] == 1_000_000
    assert set(doc["boards"]) == {"default", "alpha"}
    for slug, board in doc["boards"].items():
        assert set(board) == set(BOARD_SIGNALS), slug
    assert doc["node"]["state"] == "ok"
    assert doc["node"]["value"]["install_id"] == "0123456789abcdef0123456789abcdef"


def test_gateway_and_profiles_sections_are_collected(home: Path, tmp_path: Path) -> None:
    doc = collect_local(_cfg(home), tmp_root=tmp_path / "scratch").to_dict()
    assert doc["gateway"]["gateway.consensus"]["state"] in ENVELOPE_STATES
    assert doc["gateway"]["gateway.pid"]["state"] == "ok"
    assert doc["gateway"]["gateway.pid"]["value"]["pid"] == os.getpid()
    assert doc["profiles"]["profiles"]["state"] == "ok"
    assert set(doc["goals"]) and set(doc["loops"]) and set(doc["cron"])
    assert "claim_without_assign" in doc["dispatch_guard"]
    assert "worktrees" in doc["worktrees"]
    assert set(doc["logs"]) == {"files", "anomalies"}


def test_m2c01_profile_rules_fire_through_the_production_adapter(tmp_path: Path) -> None:
    """m2c-01 regression: the adapter must hand rules the envelope, not the section wrapper.

    A bare-envelope unit test masked this: in production ``collect_profiles`` returns
    ``{"profiles": envelope}``, ``_value`` saw no ``state`` and both profile-dependent
    rules degraded to ``insufficient_evidence`` forever. This drives ``collect_local``
    end to end against a fixture home and demands a real ``firing`` verdict.
    """

    now = int(time.time())
    home = build_hermes_home(tmp_path, now=now)
    maint = home / "profiles" / "maint"
    sessions_file = maint / "runtime" / "active_sessions.json"
    sessions_file.write_text(
        json.dumps({"sessions": [{"id": "s_other", "last_active": now - 5000}]}),
        encoding="utf-8",
    )
    # ``age_s`` is the marker file's mtime age (profiles._file_age), not the payload's
    # last_active: a quiet profile means a stale file.
    os.utime(sessions_file, (now - 5000, now - 5000))
    conn = sqlite3.connect(maint / "state.db")
    conn.execute("DELETE FROM state_meta WHERE key LIKE 'goal:%'")
    goals: dict[str, dict[str, object]] = {
        "goal:20261208_010000_ef56": {
            "goal": "running goal",
            "status": "running",
            "turns_used": 1,
            "max_turns": 4,
            "last_turn_at": now - 5000,
            "session_id": "20261208_010000_ef56",
        },
        "goal:20261208_020000_aa99": {
            "goal": "waiting goal",
            "status": "waiting",
            "turns_used": 1,
            "max_turns": 4,
            "waiting_until": now - 600,
            "last_verdict": "wait",
            "last_turn_at": now - 5000,
            "session_id": "20261208_020000_aa99",
        },
    }
    for key, payload in goals.items():
        conn.execute(
            "INSERT INTO state_meta (key, value) VALUES (?, ?)", (key, json.dumps(payload))
        )
    conn.commit()
    conn.close()

    doc = collect_local(_cfg(home), tmp_root=tmp_path / "scratch", now=now).to_dict(
        all_findings=True
    )
    # The published document still ships the section shape; only the rules get unwrapped.
    assert doc["profiles"]["profiles"]["state"] == "ok"
    by_rule = {f["rule"]: f for f in doc["findings"]}
    assert by_rule["continuation_stalled"]["state"] == "firing", by_rule["continuation_stalled"]
    assert by_rule["goal_resume_failed"]["state"] == "firing", by_rule["goal_resume_failed"]
    for rule in ("continuation_stalled", "goal_resume_failed"):
        for item in by_rule[rule]["evidence"]:
            resolve(doc, item["path"])


def test_every_snapshot_state_is_in_the_enum(home: Path, tmp_path: Path) -> None:
    snap = collect_local(_cfg(home), tmp_root=tmp_path / "scratch")
    states = envelope_states(snap)
    assert states
    assert states <= set(ENVELOPE_STATES)
    assert "ok" in states
    for item in iter_envelopes(snap):
        assert item["state"] in ENVELOPE_STATES
        # Envelope-level legality sweep (DESIGN §3.3, RV-M1 R-B2-2): every emitted pair
        # must be one the published matrix allows.
        assert item["state"] in legal_states(item["code"]), item


def test_healthy_snapshot_is_exit_zero(home: Path, tmp_path: Path) -> None:
    snap = collect_local(_cfg(home), tmp_root=tmp_path / "scratch")
    assert not has_unreachable(snap)
    assert exit_status(snap) == EXIT_OK == 0


def test_any_unreachable_makes_partial_exit(home: Path, tmp_path: Path) -> None:
    (home / "kanban" / "boards" / "alpha" / "kanban.db").unlink()
    snap = collect_local(_cfg(home), tmp_root=tmp_path / "scratch")
    assert has_unreachable(snap)
    assert exit_status(snap) == EXIT_PARTIAL == 3
    assert snap.boards["alpha"]["tasks"]["state"] == "unreachable"
    assert snap.boards["default"]["tasks"]["state"] == "ok"


def test_snapshot_multi_home(home: Path, tmp_path: Path) -> None:
    second = tmp_path / "other-home"
    second.mkdir()
    cfg = Config.from_mapping({"homes": [str(home), str(second)], "boards": {"include": ["*"]}})
    snap = collect_local(cfg, tmp_root=tmp_path / "scratch")
    assert isinstance(snap, LocalFleetSnapshot)
    assert len(snap.nodes) == 2
    assert set(snap.nodes[0].boards) == {"default", "alpha"}
    assert snap.nodes[1].boards == {"default": snap.nodes[1].boards["default"]}
    assert snap.config_echo["homes"] == [str(home), str(second)]
    doc = snap.to_dict()
    assert [item["home"] for item in doc["homes"]] == [str(home), str(second)]


def test_home_missing_yields_unknown_node_without_crash(tmp_path: Path) -> None:
    snap = collect_local(
        Config.from_mapping({"homes": [str(tmp_path / "nope")]}),
        tmp_root=tmp_path / "scratch",
    )
    assert snap.boards == {}
    assert snap.node["state"] == "unknown"


def test_config_echo_has_no_secrets(tmp_path: Path) -> None:
    cfg = Config.from_mapping(
        {
            "homes": ["/srv/hermes"],
            "nodes": [
                {
                    "name": "thinkpad",
                    "ssh_user": "ops",
                    "ssh_key": "/home/ops/.ssh/id_secret",
                    "enabled": True,
                }
            ],
            "redaction": {"extra_patterns": ["SUPER-SECRET-[0-9]+"]},
        }
    )
    echo = collect_local(cfg, tmp_root=tmp_path / "scratch").config_echo
    encoded = json.dumps(echo)
    assert "ssh_key" not in encoded
    assert "id_secret" not in encoded
    assert "SUPER-SECRET" not in encoded
    assert echo["nodes"] == [{"name": "thinkpad", "enabled": True}]
    assert echo["redaction"]["extra_patterns_count"] == 1


def test_snapshot_to_json_roundtrips(home: Path, tmp_path: Path) -> None:
    snap = collect_local(_cfg(home), tmp_root=tmp_path / "scratch", now=123)
    parsed = json.loads(snap.to_json())
    assert parsed["read_at"] == 123
    assert parsed["schema_version"] == 1


def test_node_snapshot_exit_helpers_ignore_unknown() -> None:
    assert exit_status(_fake_snapshot("unknown")) == EXIT_OK
    assert exit_status(_fake_snapshot("empty")) == EXIT_OK
    assert exit_status(_fake_snapshot("unreachable")) == EXIT_PARTIAL


def test_collect_local_leaves_no_temp_artifacts(home: Path, tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"
    collect_local(_cfg(home), tmp_root=scratch)
    assert list(scratch.iterdir()) == []


def test_cli_refuses_without_homes(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([]) == EXIT_CONFIG == 4
    assert "--homes" in capsys.readouterr().err


def test_out_of_scope_board_never_appears(home: Path, tmp_path: Path) -> None:
    """RV-M1 R-B4-1: a board that is not included leaves no trace in the snapshot."""
    cfg = Config.from_mapping({"homes": [str(home)], "boards": {"include": ["alpha"]}})
    snap = collect_local(cfg, tmp_root=tmp_path / "scratch")
    assert set(snap.boards) == {"alpha"}
    # The fixture's current pointer names `alpha`, which is in scope and echoed.
    assert snap.config_echo["current_board"] == "alpha"
    # Board *data* never mentions the out-of-scope slug; the effective scope is echoed
    # (include names alpha), which is config, not board content.
    for section in ("boards", "worktrees", "dispatch_guard"):
        assert "default" not in json.dumps(snap.to_dict()[section])
    assert snap.config_echo["boards"] == {"include": ["alpha"], "exclude": []}


def test_excluded_board_never_appears(home: Path, tmp_path: Path) -> None:
    cfg = Config.from_mapping(
        {"homes": [str(home)], "boards": {"include": ["*"], "exclude": ["alpha"]}}
    )
    snap = collect_local(cfg, tmp_root=tmp_path / "scratch")
    assert set(snap.boards) == {"default"}
    assert snap.config_echo["current_board"] is None
    assert "alpha" not in json.dumps(snap.boards)
    assert "alpha" not in json.dumps(snap.worktrees)
    assert "alpha" not in json.dumps(snap.dispatch_guard)


def test_cli_snapshot_homes(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["snapshot", "--homes", str(home), "--board", "*"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["node"]["state"] == "ok"
    assert set(payload["boards"]) == {"default", "alpha"}


def test_cli_without_a_board_scope_surfaces_no_boards(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """RV-M1 R-B4-1: an unnamed board is never read, so it cannot leak."""
    assert main(["snapshot", "--homes", str(home)]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["boards"] == {}
    assert payload["config_echo"]["boards"] == {"include": [], "exclude": []}


def test_cli_snapshot_json_is_compact(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["snapshot", "--homes", str(home), "--json"]) == 0
    out = capsys.readouterr().out.strip()
    assert "\n" not in out
    assert json.loads(out)["schema_version"] == 1


def test_cli_snapshot_out_file(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / "snapshot.json"
    assert main(["snapshot", "--homes", str(home), "--out", str(target)]) == 0
    assert capsys.readouterr().out == ""
    assert json.loads(target.read_text(encoding="utf-8"))["home"] == str(home)


def test_cli_snapshot_from_config(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"homes": [str(home)]}), encoding="utf-8")
    assert main(["snapshot", "--config", str(config)]) == EXIT_OK
    assert json.loads(capsys.readouterr().out)["home"] == str(home)


def test_cli_missing_home_is_config_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["snapshot", "--homes", str(tmp_path / "nope")]) == EXIT_CONFIG
    assert "does not exist" in capsys.readouterr().err


def test_cli_bad_config_is_config_error(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config = tmp_path / "config.json"
    config.write_text("{not json", encoding="utf-8")
    assert main(["snapshot", "--config", str(config)]) == EXIT_CONFIG
    assert "invalid JSON" in capsys.readouterr().err


def test_cli_partial_exit(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (home / "kanban" / "boards" / "alpha" / "kanban.db").unlink()
    assert main(["snapshot", "--homes", str(home), "--json", "--board", "*"]) == EXIT_PARTIAL
    payload = json.loads(capsys.readouterr().out)
    assert payload["boards"]["alpha"]["tasks"]["state"] == "unreachable"


def test_out_inside_a_home_is_refused(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """RV-M1 R-B1-3: the one write must not land inside a read-only home."""
    target = home / "snapshot.json"
    assert main(["snapshot", "--homes", str(home), "--out", str(target)]) == EXIT_CONFIG
    assert not target.exists()
    err = capsys.readouterr().err
    assert "refusing to write --out inside a configured HERMES_HOME" in err
    assert "--force" in err


def test_out_inside_a_home_needs_force(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = home / "snapshot.json"
    assert main(["snapshot", "--homes", str(home), "--out", str(target), "--force"]) == 0
    assert json.loads(target.read_text(encoding="utf-8"))["schema_version"] == 1


def test_out_outside_the_homes_still_writes(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / "elsewhere" / "snapshot.json"
    target.parent.mkdir()
    assert main(["snapshot", "--homes", str(home), "--out", str(target), "--board", "*"]) == 0
    assert target.exists()


def test_collect_local_sweeps_stale_scratch(home: Path, tmp_path: Path) -> None:
    """RV-M1 R-B5-2: each run reclaims crashed runs' scratch and leaves none of its own."""
    from hermes_fleetwatch.core.sqlite_ro import TEMP_DIR_PREFIX

    root = tmp_path / "scratch"
    root.mkdir()
    stale = root / f"{TEMP_DIR_PREFIX}crashed"
    stale.mkdir()
    os.utime(stale, (1_000_000, 1_000_000))

    cfg = Config.from_mapping(
        {
            "homes": [str(home)],
            "boards": {"include": ["*"]},
            "sessions": {"allow_profiles": ["maint", "chief"]},
        }
    )
    collect_local(cfg, tmp_root=root)

    assert not stale.exists()
    leftovers = [entry.name for entry in root.iterdir()]
    assert leftovers == [], f"collect_local left scratch behind: {leftovers}"


def test_node_identity_carries_the_live_code_sha(home: Path, tmp_path: Path) -> None:
    """RV-M1 R-B6-2: a fresh gateway_state.json supplies the version component."""
    cfg = Config.from_mapping(
        {
            "homes": [str(home)],
            "boards": {"include": ["*"]},
            "sessions": {"allow_profiles": ["maint", "chief"]},
        }
    )
    snap = collect_local(cfg, tmp_root=tmp_path / "scratch")
    identity = snap.node["value"]
    assert identity["version"] == "deadbeefcafe1234"
    assert identity["node_id"].endswith("|deadbeefcafe1234")
    assert identity["node_id"].count("|") == 2


def test_node_identity_drops_a_stale_code_sha(home: Path, tmp_path: Path) -> None:
    """A stale state record describes a build that may not be running: stay noversion."""
    state = json.loads((home / "gateway_state.json").read_text(encoding="utf-8"))
    state["updated_at"] = int(time.time()) - 48 * 3600
    (home / "gateway_state.json").write_text(json.dumps(state), encoding="utf-8")

    cfg = Config.from_mapping(
        {
            "homes": [str(home)],
            "boards": {"include": ["*"]},
            "sessions": {"allow_profiles": ["maint", "chief"]},
        }
    )
    snap = collect_local(cfg, tmp_root=tmp_path / "scratch")
    identity = snap.node["value"]
    assert identity["version"] is None
    assert identity["node_id"].endswith("|noversion")


def test_snapshot_findings_default_to_firing_and_insufficient(home: Path, tmp_path: Path) -> None:
    """§6: the published document must not flood ``findings`` with ok verdicts."""

    from hermes_fleetwatch.core.config import Config
    from hermes_fleetwatch.core.snapshot import collect_local

    cfg = Config.from_mapping({"homes": [str(home)]})
    snapshot = collect_local(cfg, tmp_root=tmp_path / "scratch", now=1_800_000_000)
    node = snapshot if not hasattr(snapshot, "nodes") else snapshot.nodes[0]
    doc = node.to_dict()
    assert all(item["state"] != "ok" for item in doc["findings"])
    assert doc["findings_ok_count"] >= 1

    audit = node.to_dict(all_findings=True)
    assert len(audit["findings"]) == len(node.findings)
    assert any(item["state"] == "ok" for item in audit["findings"])
