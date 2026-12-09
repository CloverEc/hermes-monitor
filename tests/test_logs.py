"""§5.1 auth anomalies derived from logs only (auth.json is never opened)."""

from __future__ import annotations

import time
from pathlib import Path

from hermes_fleetwatch.core.config import Config
from hermes_fleetwatch.core.logs import collect_logs
from tests.fixtures import _fmt_ts, write_log


def _cfg(home: Path) -> Config:
    return Config.from_mapping({"homes": [str(home)], "boards": {"include": ["*"]}})


def test_fixture_auth_anomalies_are_detected(home: Path) -> None:
    logs = collect_logs(home, _cfg(home), now=int(time.time()))
    assert logs["anomalies"]["state"] == "ok"
    counts = logs["anomalies"]["value"]["categories"]
    assert counts["auth_repeated_failure"] >= 2
    assert counts["transport_error"] >= 1
    assert counts["rate_limit"] >= 1


def test_multiline_records_attach_continuation(home: Path) -> None:
    logs = collect_logs(home, _cfg(home), now=int(time.time()))
    groups = logs["anomalies"]["value"]["groups"]
    assert any("Traceback" in group["sample"] for group in groups)
    assert all(group["fingerprint"] for group in groups)


def test_groups_track_first_and_last_seen(home: Path) -> None:
    logs = collect_logs(home, _cfg(home), now=int(time.time()))
    for group in logs["anomalies"]["value"]["groups"]:
        assert group["first_seen"] <= group["last_seen"]
        assert group["count"] == len(group["recent_ts"])
        assert group["logger"]


def test_identical_lines_dedupe_by_fingerprint(tmp_path: Path) -> None:
    home = tmp_path / "h"
    log = home / "logs" / "errors.log"
    now = int(time.time())
    # Date-relative on purpose: collect_logs drops records outside its 24h window, so a
    # hard-coded stamp silently expires the day after it is written.
    line = f"{_fmt_ts(now - 60)} ERROR [s] hermes.auth: 401 token expired"
    write_log(log, [line, line, line])
    logs = collect_logs(home, _cfg(home), now=now)
    assert logs["anomalies"]["value"]["occurrence_count"] == 3
    assert len(logs["anomalies"]["value"]["groups"]) == 1
    assert logs["anomalies"]["value"]["groups"][0]["count"] == 3


def test_logger_allowlist_filters_noise(tmp_path: Path) -> None:
    home = tmp_path / "h"
    write_log(
        home / "logs" / "errors.log",
        ["2026-12-09 00:00:00,000 ERROR [s] other.noise: 401 token expired"],
    )
    logs = collect_logs(home, _cfg(home), now=int(time.time()), logger_allowlist=("hermes",))
    assert logs["anomalies"]["value"]["occurrence_count"] == 0


def test_unclassified_lines_are_not_anomalies(tmp_path: Path) -> None:
    home = tmp_path / "h"
    write_log(
        home / "logs" / "errors.log",
        ["2026-12-09 00:00:00,000 INFO [s] hermes.cron: tick ok"],
    )
    logs = collect_logs(home, _cfg(home), now=int(time.time()))
    assert logs["anomalies"]["value"]["occurrence_count"] == 0


def test_tail_cap_bounds_bytes_read(tmp_path: Path) -> None:
    home = tmp_path / "h"
    body = "\n".join(
        f"2026-12-09 00:00:{i:02d},000 ERROR [s] hermes.auth: 401 token expired" for i in range(40)
    )
    write_log(home / "logs" / "errors.log", [body])
    logs = collect_logs(home, _cfg(home), now=int(time.time()), max_bytes=300)
    files = logs["files"]["value"]
    assert files[0]["bytes_read"] <= 300
    assert files[0]["truncated"] is True
    assert files[0]["path"].endswith("errors.log")


def test_absent_logs_are_empty_not_unreachable(tmp_path: Path) -> None:
    home = tmp_path / "h"
    home.mkdir()
    logs = collect_logs(home, _cfg(home), now=int(time.time()))
    assert logs["files"]["state"] == "empty"
    assert logs["anomalies"]["state"] == "empty"
    assert logs["anomalies"]["code"] is None


def test_gateway_log_is_scanned(home: Path) -> None:
    logs = collect_logs(home, _cfg(home), now=int(time.time()))
    paths = {row["path"] for row in logs["files"]["value"]}
    assert any(path.endswith("gateway.log") for path in paths)


def test_since_window_excludes_old_records(tmp_path: Path) -> None:
    home = tmp_path / "h"
    now = int(time.time())
    write_log(
        home / "logs" / "errors.log",
        [
            "2020-01-01 00:00:00,000 ERROR [s] hermes.auth: 401 expired",
            f"{_fmt_ts(now - 60)} ERROR [s] hermes.auth: 401 expired",
        ],
    )
    logs = collect_logs(home, _cfg(home), now=now, since_s=3600)
    assert logs["anomalies"]["value"]["occurrence_count"] == 1
