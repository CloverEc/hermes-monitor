"""§5.4/§5.5 goal, loop and cron collection: raw signals, no rules."""

from __future__ import annotations

import time
from pathlib import Path

from hermes_fleetwatch.core.config import Config
from hermes_fleetwatch.core.state import collect_state


def _cfg(home: Path) -> Config:
    # ``"default"`` is the literal allowlist name for the host-level ``state.db``/``cron``
    # rows (QA-001); these tests exercise those root rows, so it is listed.
    return Config.from_mapping(
        {
            "homes": [str(home)],
            "sessions": {"allow_profiles": ["default", "maint", "chief"]},
        }
    )


def _collect(home: Path, tmp_path: Path, **kwargs):
    return collect_state(home, _cfg(home), now=int(time.time()), tmp_root=tmp_path / "s", **kwargs)


def test_goal_rows_are_parsed(home: Path, tmp_path: Path) -> None:
    state = _collect(home, tmp_path)
    assert state["goals"]["state"] == "ok"
    rows = state["goals"]["value"]["rows"]
    assert {row["key"] for row in rows} == {
        "goal:20261208_000000_ab12",
        "goal:20261208_010000_ef56",
    }
    main = next(row for row in rows if row["key"].endswith("ab12"))
    assert (main["status"], main["turns_used"], main["max_turns"]) == ("running", 2, 10)
    assert main["waiting_until_age_s"] > 0  # barrier expired: raw fact, no verdict
    assert main["last_verdict"] == "continue"


def test_loop_rows_are_parsed(home: Path, tmp_path: Path) -> None:
    state = _collect(home, tmp_path)
    rows = state["loops"]["value"]["rows"]
    assert {row["key"] for row in rows} == {
        "loop:20261208_000000_cd34",
        "loop:20261208_010000_9876",
    }
    assert all(row["next_due_age_s"] >= 0 for row in rows)
    assert {row["max_ticks"] for row in rows} == {5, 3}


def test_root_and_profile_state_dbs_are_scanned(home: Path, tmp_path: Path) -> None:
    state = _collect(home, tmp_path)
    profiles = {row["profile"] for row in state["goals"]["value"]["files"]}
    assert None in profiles
    assert "maint" in profiles
    assert "chief" in profiles


def test_cron_markers_and_counts(home: Path, tmp_path: Path) -> None:
    state = _collect(home, tmp_path)
    cron = state["cron"]["value"]["cron"]
    root = next(row for row in cron if row["profile"] is None)
    assert root["jobs"]["count"] == 1
    assert root["ticker_heartbeat"]["writer_pid"] is not None
    assert root["ticker_heartbeat"]["writer_alive"] is True
    assert root["ticker_last_success"]["content_epoch"] is not None
    assert root["executions"]["counts"] == {"ok": 2, "error": 1}
    assert root["locks"][".tick.lock"]["exists"] is True
    assert root["locks"][".jobs.lock"]["exists"] is False


def test_cron_locks_are_age_only(home: Path, tmp_path: Path) -> None:
    state = _collect(home, tmp_path)
    root = next(row for row in state["cron"]["value"]["cron"] if row["profile"] is None)
    assert set(root["locks"][".tick.lock"]) == {"exists", "age_s"}


def test_cron_dir_without_jobs_json_is_absent_not_unreachable(tmp_path: Path) -> None:
    """§3.2 optional-artifact rule (M1d F2): an unused cron subsystem is skippable."""
    home = tmp_path / "h"
    (home / "cron").mkdir(parents=True)
    state = collect_state(home, _cfg(home), now=int(time.time()), tmp_root=tmp_path / "s")
    cron = state["cron"]
    assert cron["state"] == "empty"
    assert cron["code"] is None
    assert cron["value"]["absent"] == [None]
    assert cron["value"]["count"] == 0


def test_cron_absent_on_some_profiles_is_ok_with_skipped_list(home: Path, tmp_path: Path) -> None:
    """One profile with cron + one without is ``ok`` with an ``absent`` list, not an error."""
    state = _collect(home, tmp_path)
    cron = state["cron"]
    assert cron["state"] == "ok"
    assert cron["code"] is None
    assert cron["value"]["absent"] == ["chief"]
    assert cron["value"]["count"] == 2  # root + maint profile


def test_tier4_large_db_without_shm_is_unreachable(home: Path, tmp_path: Path) -> None:
    big = tmp_path / "h"
    big.mkdir()
    (big / "state.db").write_bytes(b"x" * 256)
    state = collect_state(
        big,
        _cfg(big),
        now=int(time.time()),
        tmp_root=tmp_path / "s",
        copy_small_max_bytes=64,
    )
    env = state["goals"]
    assert env["state"] == "unreachable"
    assert env["code"] == "E_LOCK_ABSENT_RO_FAIL"
    assert "§3.4" in env["reason"]
    assert "never copied" in env["reason"]
    assert state["loops"]["state"] == "unreachable"


def test_absent_state_db_is_unreachable_not_found(tmp_path: Path) -> None:
    home = tmp_path / "h"
    home.mkdir()
    state = collect_state(home, _cfg(home), now=int(time.time()), tmp_root=tmp_path / "s")
    # No DB at all is not a successful zero-row read: empty is reserved for that, and
    # a missing input is unreachable + E_NOT_FOUND, never unknown + E_PARSE.
    assert state["goals"]["state"] == "unreachable"
    assert state["goals"]["code"] == "E_NOT_FOUND"
    assert state["goals"]["value"]["rows"] == []
    assert state["loops"]["state"] == "unreachable"


def test_malformed_goal_json_is_tolerated(tmp_path: Path) -> None:
    import sqlite3

    home = tmp_path / "h"
    home.mkdir()
    conn = sqlite3.connect(home / "state.db")
    conn.execute("CREATE TABLE state_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute("INSERT INTO state_meta VALUES ('goal:bad', '{not json')")
    conn.commit()
    conn.close()
    state = collect_state(home, _cfg(home), now=int(time.time()), tmp_root=tmp_path / "s")
    row = state["goals"]["value"]["rows"][0]
    assert row["parse_error"] is not None
    assert state["goals"]["state"] == "ok"


def test_missing_keys_feature_detect(tmp_path: Path) -> None:
    import json
    import sqlite3

    home = tmp_path / "h"
    home.mkdir()
    conn = sqlite3.connect(home / "state.db")
    conn.execute("CREATE TABLE state_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute(
        "INSERT INTO state_meta VALUES ('loop:minimal', ?)",
        (json.dumps({"next_due_at": 1}),),
    )
    conn.commit()
    conn.close()
    state = collect_state(home, _cfg(home), now=int(time.time()), tmp_root=tmp_path / "s")
    row = state["loops"]["value"]["rows"][0]
    assert row["status"] is None
    assert row["max_ticks"] is None
    assert row["next_due_at"] == 1.0


def test_cron_job_schedule_detail_is_collected(home: Path, tmp_path: Path) -> None:
    """M2-M2: rules judge scheduler_firing/job_outcomes from collected schedule data."""

    state = _collect(home, tmp_path)
    root = next(row for row in state["cron"]["value"]["cron"] if row["profile"] is None)
    detail = root["jobs"]["detail"]
    assert isinstance(detail, list) and detail, "jobs.json rows must be summarised"
    job = detail[0]
    for key in (
        "id",
        "enabled",
        "state",
        "next_run_at",
        "next_run_age_s",
        "last_status",
        "failure_streak",
        "timeout_s",
    ):
        assert key in job
    assert set(root["executions"]["last_by_job"]) == {"nightly"}


def test_cron_iso_next_run_is_parsed_to_an_age(tmp_path: Path) -> None:
    """Live jobs.json stores ``next_run_at`` as ISO-8601, not epoch seconds."""

    import json

    home = tmp_path / "h"
    cron = home / "cron"
    cron.mkdir(parents=True)
    (cron / "jobs.json").write_text(
        json.dumps(
            {
                "jobs": [
                    {
                        "id": "iso-job",
                        "enabled": True,
                        "state": "scheduled",
                        "schedule": "0 3 * * *",
                        "next_run_at": "2020-01-01T00:00:00+00:00",
                        "last_run_at": "2019-12-31T00:00:00+00:00",
                        "last_status": "ok",
                        "failure_streak": 0,
                    }
                ],
                "updated_at": 1_800_000_000,
            }
        ),
        encoding="utf-8",
    )
    state = collect_state(home, _cfg(home), now=1_800_000_000, tmp_root=tmp_path / "s")
    row = state["cron"]["value"]["cron"][0]
    job = row["jobs"]["detail"][0]
    assert isinstance(job["next_run_at"], int)
    assert job["next_run_age_s"] == 1_800_000_000 - job["next_run_at"]
    assert job["next_run_age_s"] > 7200
    assert job["timeout_s"] is None
