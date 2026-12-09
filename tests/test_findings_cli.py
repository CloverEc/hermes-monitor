"""End-to-end M2a findings: snapshot section, CLI contract, schema, secrecy."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from hermes_fleetwatch.__main__ import EXIT_CONFIG, EXIT_OK, EXIT_PARTIAL, main
from hermes_fleetwatch.core.config import Config
from hermes_fleetwatch.core.snapshot import collect_local
from tests.fixtures import build_hermes_home

SCHEMA = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "hermes_fleetwatch"
    / "schema"
    / "core"
    / "finding.schema.json"
)
FORBIDDEN = ("auth.json", "token", "password", "secret", "api_key", "cron_key")


@pytest.fixture()
def home(tmp_path: Path) -> Path:
    return build_hermes_home(tmp_path)


def _cfg(home: Path) -> Config:
    return Config.from_mapping({"homes": [str(home)], "boards": {"include": ["*"]}})


def _findings(home: Path, tmp_path: Path) -> list[dict[str, Any]]:
    snap = collect_local(_cfg(home), tmp_root=tmp_path / "scratch")
    assert not isinstance(snap, list)
    assert not hasattr(snap, "nodes")
    return snap.findings


def _schema() -> dict[str, Any]:
    return json.loads(SCHEMA.read_text(encoding="utf-8"))


def _assert_valid(item: dict[str, Any], schema: dict[str, Any]) -> None:
    assert set(schema["required"]) <= set(item)
    for key in ("detector",):
        assert item[key] in schema["properties"][key]["enum"]
    for key in ("severity", "state"):
        assert item[key] in schema["properties"][key]["enum"]
    assert isinstance(item["finding_id"], str) and len(item["finding_id"]) == 16
    assert isinstance(item["evidence"], list) and item["evidence"]
    for entry in item["evidence"]:
        assert set(entry) == {"path", "value"}
        assert isinstance(entry["path"], str) and entry["path"]
    assert isinstance(item["first_seen"], int) and isinstance(item["last_seen"], int)
    if item["state"] == "insufficient_evidence":
        assert item["reason"]


def test_snapshot_carries_findings_section(home: Path, tmp_path: Path) -> None:
    findings = _findings(home, tmp_path)
    assert findings
    assert {item["detector"] for item in findings} == {"N1", "N2", "N3", "N4"}


def test_snapshot_unwraps_worktrees_for_n4(home: Path, tmp_path: Path) -> None:
    # collect_worktrees returns {"worktrees": <envelope>}; N4 must judge the envelope,
    # not degrade to insufficient because of the wrapper (regression: live smoke).
    n4 = [item for item in _findings(home, tmp_path) if item["detector"] == "N4"]
    assert n4
    assert any(item["state"] == "firing" for item in n4)


def test_every_finding_validates_against_the_schema(home: Path, tmp_path: Path) -> None:
    schema = _schema()
    assert schema["$schema"].endswith("2020-12/schema")
    for item in _findings(home, tmp_path):
        _assert_valid(item, schema)


def test_findings_are_secret_free(home: Path, tmp_path: Path) -> None:
    text = json.dumps(_findings(home, tmp_path)).lower()
    # Hermetic tmp paths embed the test name ("..._secret_free0"), which is harness
    # noise, not payload content; strip them before scanning for real secrets.
    text = text.replace(str(tmp_path).lower(), "<tmp>")
    for needle in FORBIDDEN:
        assert needle not in text


def test_cli_findings_default_hides_ok_and_exits_partial(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rc = main(["findings", "--homes", str(home), "--board", "*", "--json"])
    doc = json.loads(capsys.readouterr().out)
    assert rc == EXIT_PARTIAL == 3
    assert doc["findings"]
    assert all(item["state"] != "ok" for item in doc["findings"])
    assert any(item["state"] == "firing" for item in doc["findings"])


def test_cli_findings_all_includes_ok(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    main(["findings", "--homes", str(home), "--board", "*", "--json"])
    default = json.loads(capsys.readouterr().out)["findings"]
    main(["findings", "--homes", str(home), "--board", "*", "--all", "--json"])
    everything = json.loads(capsys.readouterr().out)["findings"]
    assert any(item["state"] == "ok" for item in everything)
    assert len(everything) > len(default)


def test_cli_findings_board_scope_excludes_other_boards(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    main(["findings", "--homes", str(home), "--board", "default", "--all", "--json"])
    out = capsys.readouterr().out
    findings = json.loads(out)["findings"]
    assert findings
    assert all(item["board"] in (None, "default") for item in findings)
    assert "alpha" not in out


def test_cli_findings_missing_home_is_config_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rc = main(["findings", "--homes", str(tmp_path / "nope"), "--json"])
    assert rc == EXIT_CONFIG == 4
    assert "does not exist" in capsys.readouterr().err


def test_cli_findings_pretty_output_parses(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rc = main(["findings", "--homes", str(home), "--board", "*"])
    out = capsys.readouterr().out
    assert rc in (EXIT_OK, EXIT_PARTIAL)
    assert json.loads(out)["findings"]
