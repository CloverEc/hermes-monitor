"""§5.2 per-profile inventory: raw facts only (never auth.json)."""

from __future__ import annotations

import time
from pathlib import Path

from hermes_fleetwatch.core.config import Config
from hermes_fleetwatch.core.profiles import CRON_MARKERS, collect_profiles


def _rows(home: Path, tmp_path: Path) -> dict[str, dict]:
    env = collect_profiles(
        home,
        Config.from_mapping(
            {
                "homes": [str(home)],
                "boards": {"include": ["*"]},
                "sessions": {"allow_profiles": ["maint", "chief"]},
            }
        ),
        now=int(time.time()),
        tmp_root=tmp_path / "s",
    )
    assert env["profiles"]["state"] == "ok"
    return {row["name"]: row for row in env["profiles"]["value"]["profiles"]}


def test_tombstones_are_skipped(home: Path, tmp_path: Path) -> None:
    rows = _rows(home, tmp_path)
    assert set(rows) == {"chief", "maint"}


def test_active_sessions_set_activity(home: Path, tmp_path: Path) -> None:
    rows = _rows(home, tmp_path)
    assert rows["maint"]["active_sessions"]["exists"] is True
    assert rows["maint"]["active_sessions"]["session_count"] == 1
    assert rows["maint"]["activity"] == "busy"
    assert rows["maint"]["profile_verdict"] == {
        "activity": "busy",
        "basis": "runtime/active_sessions.json",
    }


def test_missing_active_sessions_is_unknown(home: Path, tmp_path: Path) -> None:
    rows = _rows(home, tmp_path)
    assert rows["chief"]["active_sessions"]["exists"] is False
    assert rows["chief"]["activity"] == "unknown"


def test_state_db_tier_is_probed(home: Path, tmp_path: Path) -> None:
    rows = _rows(home, tmp_path)
    assert rows["maint"]["state_db"]["readable"] is True
    assert rows["maint"]["state_db"]["tier"] in {"copy", "immutable", "ro"}
    assert rows["chief"]["state_db"]["readable"] is False
    assert rows["chief"]["state_db"]["reason"] == "state.db absent"
    # §3.2 optional artifact: absent is listed, never an error envelope.
    env = collect_profiles(
        home,
        Config.from_mapping(
            {
                "homes": [str(home)],
                "boards": {"include": ["*"]},
                "sessions": {"allow_profiles": ["maint", "chief"]},
            }
        ),
        now=int(time.time()),
        tmp_root=tmp_path / "s",
    )["profiles"]
    assert env["value"]["absent"] == ["chief"]
    assert env["state"] == "ok"


def test_logs_freshness_is_reported(home: Path, tmp_path: Path) -> None:
    rows = _rows(home, tmp_path)
    assert rows["maint"]["logs"]["exists"] is True
    assert rows["maint"]["logs"]["newest_age_s"] is not None
    names = [item["name"] for item in rows["maint"]["logs"]["files"]]
    assert names == ["errors.log", "gateway.log"]


def test_cron_markers_are_enumerated(home: Path, tmp_path: Path) -> None:
    rows = _rows(home, tmp_path)
    assert rows["maint"]["cron"]["exists"] is True
    assert set(rows["maint"]["cron"]["markers"]) == set(CRON_MARKERS)
    assert rows["maint"]["cron"]["markers"]["jobs.json"]["exists"] is True
    assert rows["maint"]["cron"]["markers"][".tick.lock"]["exists"] is True


def test_absent_cron_dir_is_facts_not_error(home: Path, tmp_path: Path) -> None:
    rows = _rows(home, tmp_path)
    assert rows["chief"]["cron"]["exists"] is False
    assert all(not marker["exists"] for marker in rows["chief"]["cron"]["markers"].values())


def test_auth_json_is_never_opened(home: Path, tmp_path: Path) -> None:
    secret = home / "profiles" / "maint" / "auth.json"
    secret.write_text('{"token": "do-not-read"}', encoding="utf-8")
    try:
        rows = _rows(home, tmp_path)
        assert "do-not-read" not in str(rows)
        assert "auth.json" not in str(rows["maint"])
        assert rows["maint"]["profile_verdict"]["basis"] == "runtime/active_sessions.json"
    finally:
        secret.unlink()
