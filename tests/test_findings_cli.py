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
    # QA-001: nothing is profile-scoped unless allowlisted; ``"default"`` is the literal
    # name for the host-level rows the fixture seeds at the home root.
    return Config.from_mapping(
        {
            "homes": [str(home)],
            "boards": {"include": ["*"]},
            "sessions": {"allow_profiles": ["default", "maint", "chief"]},
        }
    )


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
    # m2d-03: optional, but when present it must be well-formed ids.
    for ref in item.get("related_finding", []):
        assert isinstance(ref, str) and len(ref) == 16
        assert all(ch in "0123456789abcdef" for ch in ref)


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


# --- m2d-03: --no-suppressed (opt-in collapse of the duplicate liveness pair) -------

_TICKER_ID = "0123456789abcdef"
_ALIVE_ID = "fedcba9876543210"


class _Stub:
    """Minimal stand-in for NodeSnapshot: _print_findings only needs these two."""

    def __init__(self, findings: list[dict[str, Any]]) -> None:
        self.read_at = 1_800_000_000
        self.findings = findings


def _liveness_pair() -> list[dict[str, Any]]:
    def verdict(rule: str, fid: str, related: str) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "finding_id": fid,
            "detector": "N2",
            "rule": rule,
            "severity": "warning",
            "state": "firing",
            "node": "n1",
            "board": None,
            "profile": "maint",
            "subject": "profile:maint",
            "evidence": [
                {"path": "cron.value.cron[0].ticker_heartbeat.content_age_s", "value": 900}
            ],
            "first_seen": 1,
            "last_seen": 1,
            "reason": "stale",
            "related_finding": [related],
        }

    return [
        verdict("ticker_silent", _TICKER_ID, _ALIVE_ID),
        verdict("scheduler_alive", _ALIVE_ID, _TICKER_ID),
    ]


@pytest.fixture()
def stubbed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "hermes_fleetwatch.__main__.collect_local", lambda cfg: _Stub(_liveness_pair())
    )


def test_m2d03_cli_default_keeps_both_liveness_rows(
    home: Path, stubbed: None, capsys: pytest.CaptureFixture[str]
) -> None:
    rc = main(["findings", "--homes", str(home), "--json"])
    doc = json.loads(capsys.readouterr().out)
    assert rc == EXIT_PARTIAL
    assert [item["rule"] for item in doc["findings"]] == ["ticker_silent", "scheduler_alive"]
    assert "findings_suppressed" not in doc


def test_m2d03_cli_no_suppressed_drops_the_narrow_row_auditably(
    home: Path, stubbed: None, capsys: pytest.CaptureFixture[str]
) -> None:
    rc = main(["findings", "--homes", str(home), "--no-suppressed", "--json"])
    doc = json.loads(capsys.readouterr().out)
    assert rc == EXIT_PARTIAL
    assert [item["rule"] for item in doc["findings"]] == ["scheduler_alive"]
    assert doc["findings_suppressed"] == [{"finding_id": _TICKER_ID, "rule": "ticker_silent"}]


def test_m2d03_cli_no_suppressed_is_a_noop_without_a_pair(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    lonely = _liveness_pair()[:1]
    lonely[0]["related_finding"] = []
    monkeypatch.setattr("hermes_fleetwatch.__main__.collect_local", lambda cfg: _Stub(lonely))
    rc = main(["findings", "--homes", str(home), "--no-suppressed", "--json"])
    doc = json.loads(capsys.readouterr().out)
    assert rc == EXIT_PARTIAL
    assert [item["rule"] for item in doc["findings"]] == ["ticker_silent"]
    assert doc["findings_suppressed"] == []
