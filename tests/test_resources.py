"""§5.6 resource health: CPU, memory, disk-free and bounded subtree sizes (M2b)."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_fleetwatch.core import ENVELOPE_STATES
from hermes_fleetwatch.core.config import Config, ConfigError, ResourcesCfg
from hermes_fleetwatch.core.proc import read_hw_memsize
from hermes_fleetwatch.core.resources import BUCKET_NAMES, _du_tree, collect_resources
from hermes_fleetwatch.core.snapshot import collect_local, iter_envelopes

KIB = 1024
GIB = 1024**3


# --- helpers -----------------------------------------------------------------------


def _cfg(
    home: Path, profiles: tuple[str, ...] = ("default", "maint", "chief", "p"), **resources: object
) -> Config:
    mapping: dict[str, object] = {
        "homes": [str(home)],
        "boards": {"include": ["*"]},
        "sessions": {"allow_profiles": list(profiles)},
    }
    if resources:
        mapping["resources"] = resources
    return Config.from_mapping(mapping)


def _gateway(*pids: int) -> dict:
    return {
        "gateway.topology": {
            "signal": "gateway.topology",
            "state": "ok",
            "schema_version": 1,
            "value": {"live_pids": list(pids)},
        }
    }


def _vfs(
    *,
    blocks: int = 1000,
    frsize: int = 4096,
    bavail: int = 500,
    bfree: int = 500,
    bsize: int = 4096,
) -> SimpleNamespace:
    return SimpleNamespace(
        f_bsize=bsize,
        f_frsize=frsize,
        f_blocks=blocks,
        f_bfree=bfree,
        f_bavail=bavail,
    )


class _Run:
    """Deterministic RunFn double: records argv, answers ps/sysctl."""

    def __init__(
        self,
        *,
        ps_output: str = "",
        ps_rc: int = 0,
        sysctl_output: str = "",
        sysctl_rc: int = 0,
    ) -> None:
        self.ps_output = ps_output
        self.ps_rc = ps_rc
        self.sysctl_output = sysctl_output
        self.sysctl_rc = sysctl_rc
        self.calls: list[list[str]] = []

    def __call__(self, argv, *, timeout_s: float = 5.0):
        self.calls.append([str(token) for token in argv])
        if argv[0] == "ps":
            return self.ps_rc, self.ps_output
        if argv[0] == "sysctl":
            return self.sysctl_rc, self.sysctl_output
        raise AssertionError(f"unexpected argv {argv!r}")

    @property
    def ps_calls(self) -> list[list[str]]:
        return [call for call in self.calls if call[0] == "ps"]


def _write(path: Path, size: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)


@pytest.fixture(autouse=True)
def _clear_du_cache():
    from hermes_fleetwatch.core import resources

    resources._DU_CACHE.clear()
    yield
    resources._DU_CACHE.clear()


# --- config ------------------------------------------------------------------------


def test_resources_defaults_are_documented_budgets() -> None:
    cfg = ResourcesCfg()
    assert cfg.disk_free_min_bytes == 5 * GIB
    assert cfg.min_free_percent == 5.0
    assert cfg.du_cache_ttl_s == 300
    assert cfg.du_max_entries == 200_000
    assert cfg.to_dict() == {
        "disk_free_min_bytes": 5 * GIB,
        "min_free_percent": 5.0,
        "du_cache_ttl_s": 300,
        "du_max_entries": 200_000,
    }


def test_config_accepts_resources_overrides(tmp_path: Path) -> None:
    cfg = Config.from_mapping(
        {
            "homes": [str(tmp_path)],
            "resources": {
                "disk_free_min_bytes": 123,
                "min_free_percent": 1.5,
                "du_cache_ttl_s": 0,
                "du_max_entries": 10,
            },
        }
    )
    assert cfg.resources.disk_free_min_bytes == 123
    assert cfg.resources.min_free_percent == 1.5
    assert cfg.to_dict()["resources"]["du_max_entries"] == 10


def test_config_rejects_unknown_resources_keys(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        Config.from_mapping({"homes": [str(tmp_path)], "resources": {"disk_free_min": 1}})


@pytest.mark.parametrize(
    "resources",
    [
        {"disk_free_min_bytes": -1},
        {"min_free_percent": 101},
        {"du_cache_ttl_s": -1},
        {"du_max_entries": 0},
    ],
)
def test_config_rejects_nonsense_resources_values(tmp_path: Path, resources: dict) -> None:
    with pytest.raises(ConfigError):
        Config.from_mapping({"homes": [str(tmp_path)], "resources": resources})


# --- envelope shape ----------------------------------------------------------------


def test_collect_resources_returns_four_envelopes(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, disk_free_min_bytes=0, min_free_percent=0)
    out = collect_resources(
        tmp_path,
        cfg,
        gateway=None,
        run=_Run(),
        now=1000,
        platform="linux",
        statvfs=lambda _path: _vfs(),
        meminfo_path=_meminfo(tmp_path),
    )
    assert set(out) == {
        "resources.cpu",
        "resources.memory",
        "resources.disk",
        "resources.usage",
    }
    for signal, item in out.items():
        assert item["signal"] == signal
        assert item["state"] in ENVELOPE_STATES
        assert item["schema_version"] == 1
        assert item["read_at"] == 1000
        assert isinstance(item["source"], str) and item["source"]
        assert isinstance(item["reason"], str) and item["reason"]


def _meminfo(tmp_path: Path, text: str | None = None) -> Path:
    path = tmp_path / "meminfo"
    path.write_text(
        text
        or "MemTotal:       16000000 kB\n"
        "MemFree:         1000000 kB\n"
        "MemAvailable:    8000000 kB\n",
        encoding="utf-8",
    )
    return path


# --- cpu ---------------------------------------------------------------------------


def test_cpu_reports_load_and_per_pid_stats(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(os, "getloadavg", lambda: (1.5, 2.5, 3.5))
    runner = _Run(ps_output="101 2048 12.5\n202 4096 3.0\n")
    cfg = _cfg(tmp_path, disk_free_min_bytes=0, min_free_percent=0)
    out = collect_resources(
        tmp_path,
        cfg,
        gateway=_gateway(101, 202),
        run=runner,
        now=1000,
        platform="linux",
        statvfs=lambda _path: _vfs(),
        meminfo_path=_meminfo(tmp_path),
    )
    cpu = out["resources.cpu"]
    assert cpu["state"] == "ok"
    assert cpu["value"]["loadavg"] == {"1m": 1.5, "5m": 2.5, "15m": 3.5}
    assert cpu["value"]["gateway_pids"] == [101, 202]
    assert cpu["value"]["gateway_pid_count"] == 2
    assert cpu["value"]["cpu_percent_total"] == 15.5
    assert cpu["value"]["per_pid"] == [
        {"pid": 101, "rss_bytes": 2048 * KIB, "cpu_percent": 12.5},
        {"pid": 202, "rss_bytes": 4096 * KIB, "cpu_percent": 3.0},
    ]
    assert cpu["value"]["partial"] is False
    assert runner.ps_calls == [["ps", "-o", "pid=,rss=,pcpu=", "-p", "101,202"]]


def test_cpu_without_gateway_pids_skips_ps(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(os, "getloadavg", lambda: (0.0, 0.0, 0.0))
    runner = _Run()
    out = collect_resources(
        tmp_path,
        _cfg(tmp_path, disk_free_min_bytes=0, min_free_percent=0),
        gateway=None,
        run=runner,
        now=1000,
        platform="linux",
        statvfs=lambda _path: _vfs(),
        meminfo_path=_meminfo(tmp_path),
    )
    assert out["resources.cpu"]["state"] == "ok"
    assert out["resources.cpu"]["value"]["gateway_pids"] == []
    assert runner.ps_calls == []


def test_cpu_platform_gap_is_unknown_with_code(tmp_path: Path, monkeypatch) -> None:
    def _unsupported():
        raise OSError("no loadavg")

    monkeypatch.setattr(os, "getloadavg", _unsupported)
    out = collect_resources(
        tmp_path,
        _cfg(tmp_path, disk_free_min_bytes=0, min_free_percent=0),
        gateway=_gateway(101),
        run=_Run(ps_output="101 10 1.0\n"),
        now=1000,
        platform="linux",
        statvfs=lambda _path: _vfs(),
        meminfo_path=_meminfo(tmp_path),
    )
    cpu = out["resources.cpu"]
    assert cpu["state"] == "unknown"
    assert cpu["code"] == "E_PLATFORM_UNSUPPORTED"


def test_ps_failure_is_partial_not_fatal(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(os, "getloadavg", lambda: (0.5, 0.5, 0.5))
    runner = _Run(ps_rc=1)
    out = collect_resources(
        tmp_path,
        _cfg(tmp_path, disk_free_min_bytes=0, min_free_percent=0),
        gateway=_gateway(101),
        run=runner,
        now=1000,
        platform="linux",
        statvfs=lambda _path: _vfs(),
        meminfo_path=_meminfo(tmp_path),
    )
    # Known gateway pids but unreadable counters: unknown, never a vacuous ok or 0.0.
    # FM-31f: this is a *failed readable channel*, not a missing OS channel, so the
    # code is E_PARTIAL_NODE — host aggregates skip only E_PLATFORM_UNSUPPORTED.
    assert out["resources.cpu"]["state"] == "unknown"
    assert out["resources.cpu"]["code"] == "E_PARTIAL_NODE"
    assert out["resources.cpu"]["value"]["cpu_percent_total"] is None
    assert out["resources.cpu"]["value"]["partial"] is True
    assert "ps exited 1" in out["resources.cpu"]["value"]["proc_error"]
    assert out["resources.memory"]["value"]["gateway_rss_bytes"] is None
    assert out["resources.memory"]["state"] == "ok"


def test_ps_parser_ignores_malformed_and_foreign_pids(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(os, "getloadavg", lambda: (0.0, 0.0, 0.0))
    runner = _Run(ps_output="garbage\n101 100 1.0\n999 200 2.0\n101 nope 3.0\n")
    out = collect_resources(
        tmp_path,
        _cfg(tmp_path, disk_free_min_bytes=0, min_free_percent=0),
        gateway=_gateway(101),
        run=runner,
        now=1000,
        platform="linux",
        statvfs=lambda _path: _vfs(),
        meminfo_path=_meminfo(tmp_path),
    )
    cpu = out["resources.cpu"]["value"]
    assert cpu["per_pid"] == [{"pid": 101, "rss_bytes": 100 * KIB, "cpu_percent": 1.0}]


# --- memory ------------------------------------------------------------------------


def test_memory_linux_reads_proc_meminfo(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(os, "getloadavg", lambda: (0.0, 0.0, 0.0))
    out = collect_resources(
        tmp_path,
        _cfg(tmp_path, disk_free_min_bytes=0, min_free_percent=0),
        gateway=_gateway(101, 202),
        run=_Run(ps_output="101 2048 0\n202 4096 0\n"),
        now=1000,
        platform="linux",
        statvfs=lambda _path: _vfs(),
        meminfo_path=_meminfo(tmp_path),
    )
    memory = out["resources.memory"]
    assert memory["state"] == "ok"
    assert memory["value"]["host_total_bytes"] == 16_000_000 * KIB
    assert memory["value"]["host_available_bytes"] == 8_000_000 * KIB
    assert memory["value"]["gateway_rss_bytes"] == 6144 * KIB
    assert memory["value"]["host_state"] == "ok"
    assert memory["value"]["partial"] is False


def test_memory_meminfo_falls_back_to_memfree(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(os, "getloadavg", lambda: (0.0, 0.0, 0.0))
    path = _meminfo(tmp_path, "MemTotal: 1000 kB\nMemFree: 250 kB\n")
    out = collect_resources(
        tmp_path,
        _cfg(tmp_path, disk_free_min_bytes=0, min_free_percent=0),
        gateway=None,
        run=_Run(),
        now=1000,
        platform="linux",
        statvfs=lambda _path: _vfs(),
        meminfo_path=path,
    )
    assert out["resources.memory"]["value"]["host_available_bytes"] == 250 * KIB


def test_memory_linux_unreadable_is_host_unknown_but_ok(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(os, "getloadavg", lambda: (0.0, 0.0, 0.0))
    out = collect_resources(
        tmp_path,
        _cfg(tmp_path, disk_free_min_bytes=0, min_free_percent=0),
        gateway=None,
        run=_Run(),
        now=1000,
        platform="linux",
        statvfs=lambda _path: _vfs(),
        meminfo_path=tmp_path / "absent-meminfo",
    )
    memory = out["resources.memory"]
    assert memory["state"] == "ok"
    assert memory["value"]["host_state"] == "unknown"
    assert memory["value"]["host_total_bytes"] is None
    assert memory["value"]["partial"] is True


def test_memory_darwin_uses_host_total_probe(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(os, "getloadavg", lambda: (0.0, 0.0, 0.0))
    runner = _Run(sysctl_output="17179869184\n")
    out = collect_resources(
        tmp_path,
        _cfg(tmp_path, disk_free_min_bytes=0, min_free_percent=0),
        gateway=_gateway(101),
        run=runner,
        now=1000,
        platform="darwin",
        statvfs=lambda _path: _vfs(),
    )
    memory = out["resources.memory"]
    assert memory["value"]["host_total_bytes"] == 17179869184
    assert memory["value"]["host_source"] == "hw.memsize"
    assert any(call[:2] == ["sysctl", "-n"] for call in runner.calls)


def test_memory_darwin_absent_probe_degrades_not_fails(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(os, "getloadavg", lambda: (0.0, 0.0, 0.0))
    out = collect_resources(
        tmp_path,
        _cfg(tmp_path, disk_free_min_bytes=0, min_free_percent=0),
        gateway=_gateway(101),
        run=_Run(ps_output="101 500 0\n", sysctl_rc=127),
        now=1000,
        platform="darwin",
        statvfs=lambda _path: _vfs(),
    )
    memory = out["resources.memory"]
    assert memory["state"] == "ok"
    assert memory["value"]["host_state"] == "unknown"
    assert memory["value"]["gateway_rss_bytes"] == 500 * KIB
    assert "host total unavailable" in memory["reason"]


def test_memory_both_channels_down_is_unknown(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(os, "getloadavg", lambda: (0.0, 0.0, 0.0))
    out = collect_resources(
        tmp_path,
        _cfg(tmp_path, disk_free_min_bytes=0, min_free_percent=0),
        gateway=_gateway(101),
        run=_Run(ps_rc=1, sysctl_rc=1),
        now=1000,
        platform="darwin",
        statvfs=lambda _path: _vfs(),
    )
    memory = out["resources.memory"]
    assert memory["state"] == "unknown"
    assert memory["code"] == "E_PARSE"


def test_read_hw_memsize_parses_and_degrades() -> None:
    assert read_hw_memsize(run=_Run(sysctl_output=" 12345\n")) == 12345
    assert read_hw_memsize(run=_Run(sysctl_output="not-a-number\n")) is None
    assert read_hw_memsize(run=_Run(sysctl_rc=127)) is None
    assert read_hw_memsize(run=_Run(sysctl_output="0\n")) is None


# --- disk --------------------------------------------------------------------------


def test_disk_reports_bytes_and_percent(tmp_path: Path) -> None:
    vfs = _vfs(blocks=1000, frsize=4096, bavail=250, bfree=250)
    out = collect_resources(
        tmp_path,
        _cfg(tmp_path, disk_free_min_bytes=0, min_free_percent=0),
        gateway=None,
        run=_Run(),
        now=1000,
        platform="linux",
        statvfs=lambda _path: vfs,
        meminfo_path=_meminfo(tmp_path),
    )
    disk = out["resources.disk"]
    assert disk["state"] == "ok"
    assert disk["value"]["volume_total_bytes"] == 1000 * 4096
    assert disk["value"]["free_bytes"] == 250 * 4096
    assert disk["value"]["used_bytes"] == 750 * 4096
    assert disk["value"]["free_percent"] == 25.0
    assert disk["value"]["below_minimum"] is False


def test_disk_below_minimum_bytes_marks_value_not_state(tmp_path: Path) -> None:
    out = collect_resources(
        tmp_path,
        _cfg(tmp_path, disk_free_min_bytes=1 * GIB, min_free_percent=0),
        gateway=None,
        run=_Run(),
        now=1000,
        platform="linux",
        statvfs=lambda _path: _vfs(blocks=1000, frsize=4096, bavail=500),
        meminfo_path=_meminfo(tmp_path),
    )
    disk = out["resources.disk"]
    assert disk["state"] == "ok"
    assert disk["value"]["below_minimum"] is True
    assert disk["reason"].startswith("below configured minimum")


def test_disk_below_minimum_percent_marks_value(tmp_path: Path) -> None:
    out = collect_resources(
        tmp_path,
        _cfg(tmp_path, disk_free_min_bytes=0, min_free_percent=10.0),
        gateway=None,
        run=_Run(),
        now=1000,
        platform="linux",
        statvfs=lambda _path: _vfs(blocks=1000, bavail=50),
        meminfo_path=_meminfo(tmp_path),
    )
    assert out["resources.disk"]["value"]["below_minimum"] is True


def test_disk_missing_home_is_unreachable(tmp_path: Path) -> None:
    missing = tmp_path / "no-such-home"
    out = collect_resources(
        missing,
        _cfg(tmp_path, disk_free_min_bytes=0, min_free_percent=0),
        gateway=None,
        run=_Run(),
        now=1000,
        platform="linux",
        statvfs=lambda _path: (_ for _ in ()).throw(FileNotFoundError(_path)),
        meminfo_path=_meminfo(tmp_path),
    )
    assert out["resources.disk"]["state"] == "unreachable"
    assert out["resources.disk"]["code"] == "E_NOT_FOUND"
    assert out["resources.usage"]["state"] == "unreachable"
    assert out["resources.usage"]["code"] == "E_NOT_FOUND"


def test_disk_statvfs_error_is_unknown(tmp_path: Path) -> None:
    def _boom(_path):
        raise OSError("statvfs broke")

    out = collect_resources(
        tmp_path,
        _cfg(tmp_path, disk_free_min_bytes=0, min_free_percent=0),
        gateway=None,
        run=_Run(),
        now=1000,
        platform="linux",
        statvfs=_boom,
        meminfo_path=_meminfo(tmp_path),
    )
    assert out["resources.disk"]["state"] == "unknown"
    assert out["resources.disk"]["code"] == "E_PARSE"


# --- usage: du walk ----------------------------------------------------------------


def _tree(tmp_path: Path) -> Path:
    home = tmp_path / "hermes"
    _write(home / "profiles" / "a" / "logs" / "gateway.log", 100)
    _write(home / "profiles" / "a" / "state.db", 200)
    _write(home / "profiles" / "b" / "logs" / "gateway.log", 50)
    _write(home / "logs" / "fleet.log", 30)
    _write(home / "cache" / "blob.bin", 7)
    _write(home / "state.db", 11)
    _write(home / "state.db-wal", 5)
    _write(home / "skills" / ".usage.json", 0)
    (home / "skills" / ".usage.json").write_text('{"abcde": 1}\n', encoding="utf-8")
    _write(home / "other.txt", 3)
    return home


def test_usage_buckets_and_state_db_sizes(tmp_path: Path) -> None:
    home = _tree(tmp_path)
    out = collect_resources(
        home,
        _cfg(home, ("default", "a", "b"), disk_free_min_bytes=0, min_free_percent=0),
        gateway=None,
        run=_Run(),
        now=1000,
        platform="linux",
        statvfs=lambda _path: _vfs(),
        meminfo_path=_meminfo(tmp_path),
    )
    usage = out["resources.usage"]
    assert usage["state"] == "ok"
    assert usage["value"]["buckets"] == {
        "profiles": 350,
        "logs": 30,
        "cache": 7,
    }
    assert usage["value"]["other_bytes"] == 3 + 11 + 5 + 13
    assert usage["value"]["total_bytes"] == 350 + 30 + 7 + 3 + 11 + 5 + 13
    assert usage["value"]["state_db_bytes"] == 11
    assert usage["value"]["state_db_wal_bytes"] == 5
    assert usage["value"]["profile_logs"] == {"a": 100, "b": 50}
    assert usage["value"]["skills_usage"]["present"] is True
    assert usage["value"]["skills_usage"]["parsed"] is True
    assert usage["value"]["skills_usage"]["entries"] == 1
    assert usage["value"]["partial"] is False


def test_root_state_db_size_is_hidden_unless_default_is_allowlisted(tmp_path: Path) -> None:
    """QA-001 F2: ``<home>/state.db`` is the default profile's data.

    Its size is reported only when ``sessions.allow_profiles`` lists ``"default"``.  Denied,
    the field is ``None`` — the same value a home without a ``state.db`` produces — while
    the host disk totals (which are not per-profile) keep counting the file.
    """
    home = _tree(tmp_path)
    out = collect_resources(
        home,
        _cfg(home, ("a", "b"), disk_free_min_bytes=0, min_free_percent=0),
        gateway=None,
        run=_Run(),
        now=1000,
        platform="linux",
        statvfs=lambda _path: _vfs(),
        meminfo_path=_meminfo(tmp_path),
    )
    usage = out["resources.usage"]
    assert usage["state"] == "ok"
    assert usage["value"]["state_db_bytes"] is None
    assert usage["value"]["state_db_wal_bytes"] is None
    assert usage["value"]["profile_logs"] == {"a": 100, "b": 50}
    assert usage["value"]["total_bytes"] == 350 + 30 + 7 + 3 + 11 + 5 + 13

    absent_home = _tree(tmp_path / "absent")
    (absent_home / "state.db").unlink()
    (absent_home / "state.db-wal").unlink()
    absent_out = collect_resources(
        absent_home,
        _cfg(absent_home, ("a", "b"), disk_free_min_bytes=0, min_free_percent=0),
        gateway=None,
        run=_Run(),
        now=1000,
        platform="linux",
        statvfs=lambda _path: _vfs(),
        meminfo_path=_meminfo(tmp_path),
    )
    absent = absent_out["resources.usage"]["value"]
    assert absent["state_db_bytes"] is None
    assert absent["state_db_wal_bytes"] is None
    # A home with no root database and a home whose root database is hidden produce the
    # same two fields: denial is indistinguishable from absence.
    assert absent["state_db_bytes"] == usage["value"]["state_db_bytes"]
    assert absent["state_db_wal_bytes"] == usage["value"]["state_db_wal_bytes"]


def test_denied_and_tombstoned_profile_subtrees_are_absent_from_bucket_totals(
    tmp_path: Path,
) -> None:
    """QA-001 N2: a hidden profile's bytes are absent, not merely unnamed.

    ``allow=()`` must not bill any on-disk profile — not a live one, not a ``.deleted``
    tombstone — and the buckets/totals must equal a home where those directories simply
    do not exist.  Allowing ``live`` must yield exactly the live subtree, so deleting the
    hidden siblings from a second fixture changes nothing observable.
    """

    def measure(home: Path, allow: tuple[str, ...]) -> dict:
        out = collect_resources(
            home,
            _cfg(home, allow, disk_free_min_bytes=0, min_free_percent=0),
            gateway=None,
            run=_Run(),
            now=1000,
            platform="linux",
            statvfs=lambda _path: _vfs(),
            meminfo_path=_meminfo(tmp_path),
        )
        usage = out["resources.usage"]["value"]
        return {
            key: usage[key]
            for key in (
                "buckets",
                "other_bytes",
                "total_bytes",
                "entries",
                "profile_logs",
                "state_db_bytes",
                "state_db_wal_bytes",
            )
        }

    home = tmp_path / "hermes"
    _write(home / "profiles" / "live" / "state.db", 400)
    _write(home / "profiles" / "live" / "logs" / "gateway.log", 100)
    _write(home / "profiles" / "secret" / "state.db", 9_000)
    _write(home / "profiles" / "secret" / "logs" / "gateway.log", 800)
    _write(home / "profiles" / "gone.deleted" / "state.db", 7_000)
    _write(home / "logs" / "fleet.log", 30)
    _write(home / "other.txt", 3)

    hidden = measure(home, ())
    assert hidden["buckets"]["profiles"] == 0
    assert hidden["profile_logs"] == {}
    bare = tmp_path / "bare"
    _write(bare / "logs" / "fleet.log", 30)
    _write(bare / "other.txt", 3)
    assert hidden == measure(bare, ())

    scoped = measure(home, ("live",))
    assert scoped["buckets"]["profiles"] == 500
    assert scoped["profile_logs"] == {"live": 100}
    live_only = tmp_path / "live-only"
    _write(live_only / "profiles" / "live" / "state.db", 400)
    _write(live_only / "profiles" / "live" / "logs" / "gateway.log", 100)
    _write(live_only / "logs" / "fleet.log", 30)
    _write(live_only / "other.txt", 3)
    assert scoped == measure(live_only, ("live",))


def test_usage_json_summary_is_parsed_and_secret_free(tmp_path: Path) -> None:
    home = tmp_path / "hermes"
    _write(home / "skills" / ".usage.json", 0)
    (home / "skills" / ".usage.json").write_text(
        json.dumps({"sessions": 3, "total": 9}), encoding="utf-8"
    )
    out = collect_resources(
        home,
        _cfg(home, disk_free_min_bytes=0, min_free_percent=0),
        gateway=None,
        run=_Run(),
        now=1000,
        platform="linux",
        statvfs=lambda _path: _vfs(),
        meminfo_path=_meminfo(tmp_path),
    )
    summary = out["resources.usage"]["value"]["skills_usage"]
    assert summary["entries"] == 2
    assert "sessions" not in json.dumps(summary)


def test_usage_entry_budget_marks_partial_and_stays_ok(tmp_path: Path) -> None:
    home = tmp_path / "hermes"
    for index in range(12):
        _write(home / "profiles" / "p" / f"f{index}", 1)
    out = collect_resources(
        home,
        _cfg(home, disk_free_min_bytes=0, min_free_percent=0, du_max_entries=5),
        gateway=None,
        run=_Run(),
        now=1000,
        platform="linux",
        statvfs=lambda _path: _vfs(),
        meminfo_path=_meminfo(tmp_path),
    )
    usage = out["resources.usage"]
    assert usage["state"] == "ok"
    assert usage["value"]["partial"] is True
    assert usage["value"]["entries"] == 1
    assert "entry budget reached for profiles/ (1)" in usage["value"]["reason"]
    assert usage["value"]["total_bytes"] == 1


def test_du_walk_does_not_follow_symlink_loops(tmp_path: Path) -> None:
    home = tmp_path / "hermes"
    _write(home / "profiles" / "a" / "f", 10)
    (home / "profiles" / "loop").symlink_to(home, target_is_directory=True)
    result = _du_tree(home, max_entries=1000)
    assert result["buckets"]["profiles"] == 10
    assert result["total_bytes"] == 10
    assert result["partial"] is False


def test_du_walk_skips_fifos_without_opening(tmp_path: Path) -> None:
    home = tmp_path / "hermes"
    _write(home / "cache" / "real", 4)
    os.mkfifo(home / "cache" / "pipe")
    result = _du_tree(home, max_entries=1000)
    assert result["buckets"]["cache"] == 4
    assert result["entries"] == 2  # fifo counted as an entry, never opened
    assert result["partial"] is False


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_du_walk_unreadable_dir_is_partial_not_crash(tmp_path: Path) -> None:
    home = tmp_path / "hermes"
    _write(home / "cache" / "ok", 4)
    locked = home / "profiles" / "locked"
    locked.mkdir(parents=True)
    _write(locked / "hidden", 100)
    os.chmod(locked, 0)
    try:
        result = _du_tree(home, max_entries=1000)
    finally:
        os.chmod(locked, stat.S_IRWXU)
    assert result["partial"] is True
    assert "unreadable path" in result["reason"]
    assert result["buckets"]["cache"] == 4


def test_du_cache_is_in_memory_and_ttl_scoped(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(os, "getloadavg", lambda: (0.0, 0.0, 0.0))
    home = _tree(tmp_path)
    cfg = _cfg(home, disk_free_min_bytes=0, min_free_percent=0, du_cache_ttl_s=300)
    kwargs: dict[str, object] = dict(
        gateway=None,
        run=_Run(),
        platform="linux",
        statvfs=lambda _path: _vfs(),
        meminfo_path=_meminfo(tmp_path),
    )
    first = collect_resources(home, cfg, now=1000, **kwargs)
    assert first["resources.usage"]["value"]["cached"] is False
    second = collect_resources(home, cfg, now=1001, **kwargs)
    assert second["resources.usage"]["value"]["cached"] is True
    assert (
        second["resources.usage"]["value"]["total_bytes"]
        == first["resources.usage"]["value"]["total_bytes"]
    )


def test_du_cache_ttl_zero_never_caches(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(os, "getloadavg", lambda: (0.0, 0.0, 0.0))
    home = _tree(tmp_path)
    cfg = _cfg(home, disk_free_min_bytes=0, min_free_percent=0, du_cache_ttl_s=0)
    kwargs: dict[str, object] = dict(
        gateway=None,
        run=_Run(),
        platform="linux",
        statvfs=lambda _path: _vfs(),
        meminfo_path=_meminfo(tmp_path),
    )
    first = collect_resources(home, cfg, now=1000, **kwargs)
    second = collect_resources(home, cfg, now=1001, **kwargs)
    assert first["resources.usage"]["value"]["cached"] is False
    assert second["resources.usage"]["value"]["cached"] is False


# --- wiring ------------------------------------------------------------------------


def test_snapshot_exposes_resource_envelopes(home: Path, cfg: Config) -> None:
    snapshot = collect_local(cfg, now=1_700_000_000)
    document = snapshot.to_dict()
    assert set(document["resources"]) == {
        "resources.cpu",
        "resources.memory",
        "resources.disk",
        "resources.usage",
    }
    assert snapshot.resources["resources.disk"]["state"] == "ok"
    signals = {item["signal"] for item in iter_envelopes(snapshot)}
    assert {
        "resources.cpu",
        "resources.memory",
        "resources.disk",
        "resources.usage",
    } <= signals
    for item in snapshot.resources.values():
        assert item["state"] in ENVELOPE_STATES


def test_snapshot_config_echo_lists_resource_budgets(home: Path) -> None:
    cfg = Config.from_mapping({"homes": [str(home)], "resources": {"du_max_entries": 12}})
    document = collect_local(cfg, now=1_700_000_000).to_dict()
    assert document["config_echo"]["resources"]["du_max_entries"] == 12


def test_bucket_names_are_the_specced_ones() -> None:
    assert BUCKET_NAMES == ("profiles", "logs", "cache")
