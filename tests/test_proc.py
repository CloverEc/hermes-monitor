"""The proc seam: read-only commands, probe-only liveness, deterministic output."""

from __future__ import annotations

import os

import pytest

from hermes_fleetwatch.core import FleetwatchError
from hermes_fleetwatch.core.gateway import _local_lstart, _normalize_lstart, _ps_start_time
from hermes_fleetwatch.core.proc import (
    ALLOWED_SYSCTL_KEYS,
    PID_MAX,
    pid_alive,
    read_hw_memsize,
    run_argv,
)
from tests.fixtures import process_start_epoch, spawn_and_reap_pid


def test_run_argv_returns_stdout() -> None:
    rc, out = run_argv(["ps", "-o", "pid=", "-p", str(os.getpid())])
    assert rc == 0
    assert out.strip() == str(os.getpid())


def test_run_argv_is_locale_deterministic() -> None:
    """A localized ``ps`` broke start-time comparison (``水 12/ 9 ...`` vs ``Wed Dec``).

    ``run_argv`` forces ``LC_ALL=C`` so the probe parses the same way on every host.
    """
    observed = _ps_start_time(os.getpid(), run_argv)
    expected = _normalize_lstart(_local_lstart(process_start_epoch(os.getpid())))
    assert observed is not None
    assert observed == expected


def test_pid_alive_is_probe_only() -> None:
    assert pid_alive(os.getpid()) is True
    assert pid_alive(spawn_and_reap_pid()) is False


def test_pid_alive_rejects_out_of_range() -> None:
    for bad in (0, -1, PID_MAX + 1):
        assert pid_alive(bad) is False


def test_sysctl_allowlist_is_one_read_only_host_memory_key() -> None:
    assert ALLOWED_SYSCTL_KEYS == frozenset({"hw.memsize"})


def test_read_hw_memsize_uses_only_the_allowlisted_argv() -> None:
    seen: list[list[str]] = []

    def _run(argv, *, timeout_s: float = 5.0):
        seen.append(list(argv))
        return 0, " 34359738368\n"

    assert read_hw_memsize(run=_run) == 34359738368
    assert seen == [["sysctl", "-n", "hw.memsize"]]


@pytest.mark.parametrize(
    "argv",
    [
        ["sysctl", "hw.memsize"],
        ["sysctl", "-n", "kern.maxproc"],
        ["sysctl", "-w", "hw.memsize=1"],
        ["sysctl", "-n", "hw.memsize", "extra"],
        ["/usr/sbin/sysctl", "-n", "hw.memsize"],
    ],
)
def test_run_argv_refuses_sysctl_outside_the_read_only_shape(argv: list[str]) -> None:
    with pytest.raises(FleetwatchError):
        run_argv(argv)
