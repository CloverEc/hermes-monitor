"""The single injectable subprocess / pid-probe seam (DESIGN §5.1, §5.7, §5.8).

Core is read-only: the only external commands fleetwatch ever runs are

* ``ps`` for the pid/environment scan (§5.7 signal 3),
* ``git worktree list --porcelain`` and ``git -C <repo> rev-parse HEAD`` (§5.8).

Both go through :data:`RunFn`, a plain ``argv -> (returncode, stdout)`` callable that
tests replace with a synthetic-output stub. Process liveness is a probe-only
``os.kill(pid, 0)`` — the *only* signal call in the package; nothing here can send a
real signal, and no command mutates state.

``subprocess`` is stdlib and therefore allowed by the import guard, but it is imported
in this module only, so an audit has exactly one place to check.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable, Sequence
from typing import Final

__all__ = ["DEFAULT_TIMEOUT_S", "PID_MAX", "RunFn", "pid_alive", "run_argv"]

#: Liveness probes must never hang; every command is read-only and fast.
DEFAULT_TIMEOUT_S: Final = 5.0

#: Commands run under a C locale so their output is parseable regardless of the
#: operator's ``LANG``: ``ps -o lstart=`` prints ``Wed Dec  9 02:58:56 2026`` under
#: ``LC_ALL=C`` but month/day names (or ``12/ 9``) under other locales.
DETERMINISTIC_ENV: Final = {"LC_ALL": "C", "LANG": "C"}

#: ``pid_t`` upper bound is platform specific; reject obvious garbage early.
PID_MAX: Final = 2**31 - 1

#: The injectable seam: ``run(argv) -> (returncode, stdout)``.
RunFn = Callable[[Sequence[str]], "tuple[int, str]"]


def run_argv(argv: Sequence[str], *, timeout_s: float = DEFAULT_TIMEOUT_S) -> tuple[int, str]:
    """Run a read-only command and return ``(returncode, stdout)``.

    Never raises: a missing binary, timeout, or OS error becomes ``(127, "")`` so the
    caller can emit an envelope instead of crashing a poll.
    """
    try:
        completed = subprocess.run(
            list(argv),
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
            env={**os.environ, **DETERMINISTIC_ENV},
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return 127, ""
    return completed.returncode, completed.stdout or ""


def pid_alive(pid: int) -> bool:
    """Probe whether ``pid`` exists with ``os.kill(pid, 0)`` (signal 0 = no signal).

    ``PermissionError`` means the process exists but belongs to another user: alive.
    Non-positive / out-of-range pids are rejected without a syscall.
    """
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0 or pid > PID_MAX:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True
